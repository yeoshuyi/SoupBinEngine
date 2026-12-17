"""Live capture for the console: frames decoded down to their ITCH and OUCH messages, in a ring.

Each frame becomes a `Row`: a one-line summary, the layers for a detail view (Ethernet, ARP,
IPv4, UDP or TCP, MoldUDP64 or SoupBinTCP, and the messages), and its bytes. Order session
streams are put back together per direction, so a SoupBinTCP packet split over segments (or two
in one) is decoded whole. The ring keeps the latest rows; readers ask for rows after a cursor,
with filters, or for a pcap file of them.

The runtime's owner thread adds frames; HTTP threads read. The ring has its own lock.
"""

from __future__ import annotations

import ipaddress
import struct
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from sw.pktio import pcap
from sw.proto import itch, ouch, soupbintcp
from sw.proto.codec import Decoded, UnknownMessage
from sw.proto.moldudp64 import MoldError, Packet

ETH_IPV4, ETH_ARP = 0x0800, 0x0806
IP_TCP, IP_UDP = 6, 17
TCP_FLAGS = "FSRPAU"  # FIN SYN RST PSH ACK URG, bit 0 up
SHOWN = ("order_book_id", "side", "quantity", "price", "order_token", "order_id", "state")

Fields = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Layer:
    name: str
    fields: Fields


@dataclass(frozen=True)
class Row:
    index: int  # the ring's cursor: rows are numbered from 1, never reused
    time_ns: int
    source: str  # "cable" (both directions on the wire) or "host" (what the host received)
    direction: str  # "to_card", "from_card" or "to_host"
    protocol: str  # the innermost: itch, ouch, soupbintcp, mold, tcp, udp, arp or other
    flow: str  # "10.0.0.2:40000 > 10.0.0.1:4000", or "" without ports
    summary: str
    books: tuple[int, ...]  # the Order Book IDs its messages name
    layers: tuple[Layer, ...]
    frame: bytes
    bad: bool = False  # the frame check sequence was wrong

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index, "time_ns": self.time_ns, "source": self.source,
            "direction": self.direction, "protocol": self.protocol, "flow": self.flow,
            "summary": self.summary, "books": list(self.books), "length": len(self.frame),
            "bad": self.bad,
            "layers": [
                {"name": la.name, "fields": [list(f) for f in la.fields]} for la in self.layers
            ],
            "hex": self.frame.hex(),
        }  # fmt: skip


@dataclass(frozen=True)
class Filter:
    protocol: str = ""  # "" for any
    direction: str = ""
    source: str = ""
    flow: str = ""  # a substring of the row's flow, e.g. a port
    book: int | None = None

    def __call__(self, row: Row) -> bool:
        return (
            (not self.protocol or row.protocol == self.protocol)
            and (not self.direction or row.direction == self.direction)
            and (not self.source or row.source == self.source)
            and (not self.flow or self.flow in row.flow)
            and (self.book is None or self.book in row.books)
        )


@dataclass
class _Stream:
    """One direction of a TCP connection, put back in order for SoupBinTCP."""

    next_seq: int | None = None
    reader: soupbintcp.PacketReader = field(default_factory=soupbintcp.PacketReader)


class Decoder:
    """Frames to rows. It keeps the TCP streams, so feed it every frame of a source in order."""

    def __init__(self, feed_port: int) -> None:
        self.feed_port = feed_port  # UDP destination port of the MoldUDP64 feed
        self._streams: dict[tuple[str, int, str, int], _Stream] = {}

    def decode(self, index: int, time_ns: int, source: str, direction: str, frame: bytes) -> Row:
        layers: list[Layer] = []
        messages: list[tuple[str, Decoded]] = []
        protocol, flow = "other", ""
        if len(frame) >= 14:
            ethertype = int.from_bytes(frame[12:14], "big")
            layers.append(
                Layer("Ethernet", (("dst", _mac(frame[0:6])), ("src", _mac(frame[6:12])),
                                   ("type", f"0x{ethertype:04x}")))
            )  # fmt: skip
            if ethertype == ETH_ARP and len(frame) >= 42:
                protocol = "arp"
                layers.append(_arp(frame[14:42]))
            elif ethertype == ETH_IPV4 and len(frame) >= 34:
                protocol, flow = self._ipv4(frame[14:], layers, messages)
        named = {m.number("order_book_id") for _, m in messages if _has(m, "order_book_id")}
        books = tuple(sorted(named))
        summary = _summary(protocol, flow, layers, messages)
        return Row(
            index, time_ns, source, direction, protocol, flow, summary, books, tuple(layers), frame
        )

    def _ipv4(
        self, ip: bytes, layers: list[Layer], messages: list[tuple[str, Decoded]]
    ) -> tuple[str, str]:
        ihl = (ip[0] & 0xF) * 4
        total = int.from_bytes(ip[2:4], "big")
        proto = ip[9]
        src, dst = str(ipaddress.IPv4Address(ip[12:16])), str(ipaddress.IPv4Address(ip[16:20]))
        layers.append(
            Layer("IPv4", (("src", src), ("dst", dst), ("protocol", str(proto)),
                           ("length", str(total)), ("id", str(int.from_bytes(ip[4:6], "big"))),
                           ("ttl", str(ip[8]))))
        )  # fmt: skip
        body = ip[ihl:total] if ihl <= total <= len(ip) else ip[ihl:]
        if proto == IP_UDP and len(body) >= 8:
            sport, dport = struct.unpack("!HH", body[:4])
            layers.append(Layer("UDP", (("src port", str(sport)), ("dst port", str(dport)),
                                        ("length", str(len(body) - 8)))))  # fmt: skip
            flow = f"{src}:{sport} > {dst}:{dport}"
            if dport == self.feed_port:
                return self._mold(body[8:], layers, messages), flow
            return "udp", flow
        if proto == IP_TCP and len(body) >= 20:
            sport, dport, seq, ack = struct.unpack("!HHII", body[:12])
            offset = (body[12] >> 4) * 4
            flags = body[13]
            payload = body[offset:]
            names = "".join(c for i, c in enumerate(TCP_FLAGS) if flags >> i & 1)
            layers.append(
                Layer("TCP", (("src port", str(sport)), ("dst port", str(dport)), ("seq", str(seq)),
                              ("ack", str(ack)), ("flags", names), ("payload", str(len(payload)))))
            )  # fmt: skip
            flow = f"{src}:{sport} > {dst}:{dport}"
            return self._tcp((src, sport, dst, dport), seq, flags, payload, layers, messages), flow
        return "other", ""

    def _mold(self, data: bytes, layers: list[Layer], messages: list[tuple[str, Decoded]]) -> str:
        try:
            packet = Packet.decode(data)
        except MoldError as e:
            layers.append(Layer("MoldUDP64", (("error", str(e)),)))
            return "udp"
        count = "end of session" if packet.end_of_session else str(len(packet.messages))
        head = (
            ("session", packet.session),
            ("sequence", str(packet.sequence)),
            ("messages", count),
        )
        layers.append(Layer("MoldUDP64", head))
        for raw in packet.messages:
            _message(itch.decode, raw, "ITCH", layers, messages)
        return "itch" if packet.messages else "mold"

    def _tcp(
        self, key: tuple[str, int, str, int], seq: int, flags: int, payload: bytes,
        layers: list[Layer], messages: list[tuple[str, Decoded]],
    ) -> str:  # fmt: skip
        stream = self._streams.setdefault(key, _Stream())
        syn, rst = flags & 0x02, flags & 0x04
        if syn or rst:  # a new connection, or the end of this one
            self._streams[key] = stream = _Stream(next_seq=(seq + 1) % 2**32 if syn else None)
            return "tcp"
        if not payload:
            return "tcp"
        if stream.next_seq is None:  # joined mid-stream: assume this segment starts a packet
            stream.next_seq = seq
        skip = (stream.next_seq - seq) % 2**32
        if skip >= len(payload) and skip < 2**31:
            layers.append(Layer("TCP", (("note", "retransmission"),)))
            return "tcp"
        if skip >= 2**31:  # a gap: bytes are missing, so start again from this segment
            stream.reader = soupbintcp.PacketReader()
            layers.append(Layer("TCP", (("note", "gap: stream restarted"),)))
            skip = 0
        stream.next_seq = (seq + len(payload)) % 2**32
        try:
            packets = stream.reader.feed(payload[skip:])
        except ValueError as e:
            stream.reader = soupbintcp.PacketReader()
            layers.append(Layer("SoupBinTCP", (("error", str(e)),)))
            return "tcp"
        found = "tcp"
        for p in packets:
            layers.append(Layer("SoupBinTCP", (("packet", p.name), *_fields(p))))
            found = "soupbintcp" if found == "tcp" else found
            if p.name in ("sequenced_data", "unsequenced_data") and p.payload:
                if _message(ouch.decode, p.payload, "OUCH", layers, messages):
                    found = "ouch"
            else:
                messages.append(("SoupBinTCP", p))
        return found


class Capture:
    """The latest `size` rows, for readers in other threads."""

    def __init__(self, feed_port: int, size: int = 5000) -> None:
        self._lock = threading.Lock()
        self._rows: deque[Row] = deque(maxlen=size)
        self._decoders: dict[str, Decoder] = {}
        self._feed_port = feed_port
        self.total = 0  # every row added, the ones that fell out of the ring too
        self._followed = False

    def follow(self, total: int) -> None:
        """Number the rows on from `total`, the ones already here too: a restart's capture
        carries on from the last one's, so a reader's cursor stays good."""
        with self._lock:
            if self._followed:
                raise ValueError("a capture follows only once")
            self._followed = True
            self._rows = deque((replace(r, index=r.index + total) for r in self._rows),
                               maxlen=self._rows.maxlen)  # fmt: skip
            self.total += total

    def add(
        self, time_ns: int, source: str, direction: str, frame: bytes, bad: bool = False
    ) -> Row:
        decoder = self._decoders.setdefault(source, Decoder(self._feed_port))
        with self._lock:
            index = self.total + 1
        row = replace(decoder.decode(index, time_ns, source, direction, frame), bad=bad)
        with self._lock:
            self._rows.append(row)
            self.total = index
        return row

    def rows(self, after: int = 0, limit: int = 200, match: Filter | None = None) -> list[Row]:
        """Up to `limit` rows past the cursor `after`, oldest first, that pass the filter."""
        with self._lock:
            rows = list(self._rows)
        picked = [r for r in rows if r.index > after and (match is None or match(r))]
        return picked[:limit]

    def last(self, limit: int, match: Filter | None = None) -> list[Row]:
        """The latest `limit` rows that pass the filter, oldest first."""
        with self._lock:
            rows = list(self._rows)
        picked = [r for r in rows if match is None or match(r)]
        return picked[-limit:] if limit else []

    def pcap(self, match: Filter | None = None) -> bytes:
        """The rows in the ring that pass the filter, as a pcap file."""
        return pcap.dumps(pcap.Record(r.time_ns, r.frame) for r in self.rows(0, 10**9, match))


# ---------------------------------------------------------------------------- helpers


def _mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def _arp(a: bytes) -> Layer:
    op = int.from_bytes(a[6:8], "big")
    return Layer(
        "ARP",
        (("op", {1: "request", 2: "reply"}.get(op, str(op))), ("sender", _mac(a[8:14])),
         ("sender ip", str(ipaddress.IPv4Address(a[14:18]))), ("target", _mac(a[18:24])),
         ("target ip", str(ipaddress.IPv4Address(a[24:28])))),
    )  # fmt: skip


SECRET = frozenset({"password"})  # a login's password never reaches the page


def _fields(m: Decoded) -> Fields:
    return tuple(
        (k, "*****" if k in SECRET else str(v).strip() if isinstance(v, str) else str(v))
        for k, v in m.values.items()
    )


def _has(m: Decoded, key: str) -> bool:
    return isinstance(m.values.get(key), int)


def _message(
    decode: Callable[[bytes], Decoded], raw: bytes, protocol: str, layers: list[Layer],
    messages: list[tuple[str, Decoded]],
) -> bool:  # fmt: skip
    try:
        m = decode(raw)
    except (UnknownMessage, ValueError) as e:
        layers.append(Layer(protocol, (("error", str(e)), ("bytes", raw.hex()))))
        return False
    layers.append(Layer(f"{protocol} {m.name}", _fields(m)))
    messages.append((protocol, m))
    return True


def _summary(
    protocol: str, flow: str, layers: list[Layer], messages: list[tuple[str, Decoded]]
) -> str:
    if messages:
        parts = []
        for _, m in messages[:3]:
            shown = [f"{k}={v}" for k, v in _fields(m) if k in SHOWN]
            parts.append(" ".join([m.name, *shown]))
        more = f" (+{len(messages) - 3} more)" if len(messages) > 3 else ""
        return "; ".join(parts) + more
    if protocol == "arp":
        f = dict(layers[-1].fields)
        if f["op"] == "request":
            return f"ARP who has {f['target ip']}, tell {f['sender ip']}"
        return f"ARP {f['sender ip']} is at {f['sender']}"
    if protocol == "tcp":
        tcp = next(dict(la.fields) for la in layers if la.name == "TCP")
        return f"TCP [{tcp['flags']}] seq {tcp['seq']} ack {tcp['ack']} len {tcp['payload']}"
    return f"{protocol.upper()} {flow}".strip()
