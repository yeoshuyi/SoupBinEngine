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
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from sw.pktio import pcap
from sw.proto import itch, ouch, soupbintcp
from sw.proto.codec import Decoded, UnknownMessage
from sw.proto.moldudp64 import Packet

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


LOGIN = ord("L")
PASSWORD = slice(9, 19)  # a login request's password, from the start of its packet
MAX_STREAMS = 256  # connections followed at once; the oldest is dropped past it
MAX_PARTS = 64  # segments kept per unfinished packet
SECRETS = 8  # password ranges kept per stream, to blank them in resent segments too


@dataclass
class _Part:
    """One segment's payload: where it sits in the stream, and in which row's frame."""

    pos: int  # stream position of its first byte
    length: int
    row: int
    offset: int  # of its first byte, in the row's frame


@dataclass
class _Stream:
    """One direction of a TCP connection, put back in order and framed as SoupBinTCP.

    Positions count bytes from `base`, the sequence number of the first byte followed.
    """

    base: int
    next_pos: int = 0  # the next byte expected
    held: bytearray = field(default_factory=bytearray)  # an unfinished packet
    held_pos: int = 0  # where `held` starts
    parts: list[_Part] = field(default_factory=list)  # segments with bytes in `held`
    secrets: deque[tuple[int, int]] = field(default_factory=lambda: deque(maxlen=SECRETS))

    def note(self, part: _Part) -> None:
        """Keep a segment's place until its bytes are framed; a packet resent over and over
        without progress keeps only its first MAX_PARTS."""
        if len(self.parts) < MAX_PARTS:
            self.parts.append(part)

    def position(self, seq: int) -> int:
        """`seq` as a position, taking the nearer way round the 32-bit sequence space."""
        expected = (self.base + self.next_pos) % 2**32
        return self.next_pos + ((seq - expected + 2**31) % 2**32 - 2**31)


@dataclass
class _Frame:
    """The frame being decoded: its row number, and the copy the row keeps, with secrets blanked."""

    index: int
    data: bytearray
    patches: list[tuple[int, int, int]]  # (row, offset, length) to blank in rows already kept


class Decoder:
    """Frames to rows. It keeps the TCP streams, so feed it every frame of a source in order.

    A login's password is blanked in the bytes a row keeps, by its place in the stream, so it
    never reaches the hex view or a pcap file: in a resent segment too, and if it began in an
    earlier frame, `decode` returns the earlier rows' parts to blank.
    """

    def __init__(self, feed_port: int) -> None:
        self.feed_port = feed_port  # UDP destination port of the MoldUDP64 feed
        self._streams: dict[tuple[str, int, str, int], _Stream] = {}

    def decode(
        self, index: int, time_ns: int, source: str, direction: str, frame: bytes,
        bad: bool = False,
    ) -> tuple[Row, list[tuple[int, int, int]]]:  # fmt: skip
        """The row, and the parts of earlier rows' frames to blank."""
        out = _Frame(index, bytearray(frame), [])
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
                protocol, flow = self._ipv4(frame, out, bad, layers, messages)
        named = {m.number("order_book_id") for _, m in messages if _has(m, "order_book_id")}
        summary = _summary(protocol, flow, layers, messages)
        row = Row(
            index, time_ns, source, direction, protocol, flow, summary, tuple(sorted(named)),
            tuple(layers), bytes(out.data), bad,
        )  # fmt: skip
        return row, out.patches

    def _ipv4(
        self, frame: bytes, out: _Frame, bad: bool, layers: list[Layer],
        messages: list[tuple[str, Decoded]],
    ) -> tuple[str, str]:  # fmt: skip
        ip = frame[14:]
        version, ihl = ip[0] >> 4, (ip[0] & 0xF) * 4
        total = int.from_bytes(ip[2:4], "big")
        proto = ip[9]
        src, dst = str(ipaddress.IPv4Address(ip[12:16])), str(ipaddress.IPv4Address(ip[16:20]))
        fragment = int.from_bytes(ip[6:8], "big") & 0x3FFF  # more fragments, or an offset
        layers.append(
            Layer("IPv4", (("src", src), ("dst", dst), ("protocol", str(proto)),
                           ("length", str(total)), ("id", str(int.from_bytes(ip[4:6], "big"))),
                           ("ttl", str(ip[8]))))
        )  # fmt: skip
        if version != 4 or ihl < 20 or len(ip) < ihl:
            layers.append(Layer("IPv4", (("error", f"version {version}, header {ihl} bytes"),)))
            return "other", ""
        if fragment:
            layers.append(Layer("IPv4", (("note", "a fragment: not decoded further"),)))
            return "other", ""
        end = total if ihl <= total <= len(ip) else len(ip)
        body = ip[ihl:end]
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
            names = "".join(c for i, c in enumerate(TCP_FLAGS) if flags >> i & 1)
            flow = f"{src}:{sport} > {dst}:{dport}"
            if offset < 20 or offset > len(body):
                layers.append(Layer("TCP", (("error", f"data offset {offset}"),)))
                return "tcp", flow
            payload = body[offset:]
            layers.append(
                Layer("TCP", (("src port", str(sport)), ("dst port", str(dport)), ("seq", str(seq)),
                              ("ack", str(ack)), ("flags", names), ("payload", str(len(payload)))))
            )  # fmt: skip
            start = 14 + ihl + offset  # of the payload, in the frame
            key = (src, sport, dst, dport)
            if bad:  # the far end drops it: decoded alone, it never joins the stream
                layers.append(Layer("TCP", (("note", "bad FCS: not part of the stream"),)))
                alone = _Stream(base=seq)
                known = self._streams.get(key)
                if known is not None:
                    at = known.position(seq)
                    alone.secrets.extend(_moved(known.secrets, at))
                    if at + len(payload) > known.held_pos:  # a login may yet cover it
                        known.note(_Part(at, len(payload), out.index, start))
                return self._segment(alone, seq, payload, start, out, layers, messages), flow
            return self._tcp(key, seq, flags, payload, start, out, layers, messages), flow
        return "other", ""

    def _mold(self, data: bytes, layers: list[Layer], messages: list[tuple[str, Decoded]]) -> str:
        try:
            packet = Packet.decode(data)
        except ValueError as e:  # MoldError, or a session that is not ASCII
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
        self, key: tuple[str, int, str, int], seq: int, flags: int, payload: bytes, start: int,
        out: _Frame, layers: list[Layer], messages: list[tuple[str, Decoded]],
    ) -> str:  # fmt: skip
        syn, fin, rst = flags & 0x02, flags & 0x01, flags & 0x04
        if syn or rst:  # a new connection, or the end of this one
            self._streams.pop(key, None)
            if syn:
                self._follow(key, _Stream(base=(seq + 1) % 2**32))
            return "tcp"
        stream = self._streams.get(key)
        if stream is None:  # joined mid-stream: assume this segment starts a packet
            stream = self._follow(key, _Stream(base=seq))
        found = self._segment(stream, seq, payload, start, out, layers, messages)
        if fin:
            self._streams.pop(key, None)
        return found

    def _follow(self, key: tuple[str, int, str, int], stream: _Stream) -> _Stream:
        if len(self._streams) >= MAX_STREAMS:
            del self._streams[next(iter(self._streams))]
        self._streams[key] = stream
        return stream

    def _segment(
        self, stream: _Stream, seq: int, payload: bytes, start: int, out: _Frame,
        layers: list[Layer], messages: list[tuple[str, Decoded]],
    ) -> str:  # fmt: skip
        """One segment's payload: blank known secrets in it, then frame any new bytes."""
        if not payload:
            return "tcp"
        pos, end = stream.position(seq), stream.position(seq) + len(payload)
        for lo, hi in stream.secrets:  # a password already seen, sent again
            a, b = max(lo, pos), min(hi, end)
            if a < b:
                out.data[start + a - pos : start + b - pos] = b"*" * (b - a)
        if pos > stream.next_pos:  # a gap: bytes are missing, so start again from this segment
            stream.held.clear()
            stream.parts.clear()
            stream.held_pos = stream.next_pos = pos
            layers.append(Layer("TCP", (("note", "gap: stream restarted"),)))
        if end > stream.held_pos:  # some of it is held, or new: a login may yet cover it
            stream.note(_Part(pos, len(payload), out.index, start))
        if end <= stream.next_pos:
            layers.append(Layer("TCP", (("note", "retransmission"),)))
            return "tcp"
        stream.held += payload[stream.next_pos - pos :]
        stream.next_pos = end
        return self._packets(stream, out, layers, messages)

    def _packets(
        self, stream: _Stream, out: _Frame, layers: list[Layer],
        messages: list[tuple[str, Decoded]],
    ) -> str:  # fmt: skip
        """Frame the held bytes into SoupBinTCP packets and decode each one."""
        found = "tcp"
        while len(stream.held) >= 2:
            end = 2 + int.from_bytes(stream.held[:2], "big")
            if len(stream.held) < end:
                break
            packet = bytes(stream.held[:end])
            if end > PASSWORD.stop and packet[2] == LOGIN:
                secret = (stream.held_pos + PASSWORD.start, stream.held_pos + PASSWORD.stop)
                stream.secrets.append(secret)
                self._blank(stream, *secret, out)
            del stream.held[:end]
            stream.held_pos += end
            stream.parts = [q for q in stream.parts if q.pos + q.length > stream.held_pos]
            try:
                p = soupbintcp.decode(packet)
            except ValueError as e:
                layers.append(Layer("SoupBinTCP", (("error", str(e)),)))
                continue
            layers.append(Layer("SoupBinTCP", (("packet", p.name), *_fields(p))))
            found = "soupbintcp" if found == "tcp" else found
            if p.name in ("sequenced_data", "unsequenced_data") and p.payload:
                if _message(ouch.decode, p.payload, "OUCH", layers, messages):
                    found = "ouch"
            else:
                messages.append(("SoupBinTCP", p))
        return found

    def _blank(self, stream: _Stream, lo: int, hi: int, out: _Frame) -> None:
        """Blank stream positions [lo, hi) in every row whose frame carried them."""
        for q in stream.parts:
            a, b = max(lo, q.pos), min(hi, q.pos + q.length)
            if a >= b:
                continue
            at = q.offset + a - q.pos
            if q.row == out.index:
                out.data[at : at + b - a] = b"*" * (b - a)
            else:
                out.patches.append((q.row, at, b - a))


def _moved(secrets: Iterable[tuple[int, int]], to: int) -> list[tuple[int, int]]:
    """Secret ranges counted from position `to` instead."""
    return [(lo - to, hi - to) for lo, hi in secrets]


class Capture:
    """The latest `size` rows, for readers in other threads."""

    def __init__(self, feed_port: int, size: int = 5000) -> None:
        self._lock = threading.Lock()
        self._rows: deque[Row] = deque(maxlen=size)
        self._decoders: dict[str, Decoder] = {}
        self._feed_port = feed_port
        self.total = 0  # every row added, the ones that fell out of the ring too
        self._followed = False
        self._renumbered = (0, 0)

    def follow(self, total: int) -> None:
        """Number the rows on from `total`, the ones already here too: a restart's capture
        carries on from the last one's, so a reader's cursor stays good."""
        with self._lock:
            if self._followed:
                raise ValueError("a capture follows only once")
            self._followed = True
            self._rows = deque((replace(r, index=r.index + total) for r in self._rows),
                               maxlen=self._rows.maxlen)  # fmt: skip
            self._renumbered = (self.total, total)  # rows up to the first were moved by the second
            self.total += total

    def add(
        self, time_ns: int, source: str, direction: str, frame: bytes, bad: bool = False
    ) -> Row:
        decoder = self._decoders.setdefault(source, Decoder(self._feed_port))
        with self._lock:
            index = self.total + 1
        try:
            row, patches = decoder.decode(index, time_ns, source, direction, frame, bad)
        except Exception as e:  # a frame off the wire must never stop the loop
            error = Layer("Decoder", (("error", f"{type(e).__name__}: {e}"),))
            row = Row(index, time_ns, source, direction, "other", "", "not decoded", (),
                      (error,), b"", bad)  # fmt: skip
            patches = []
        with self._lock:
            for at, offset, length in patches:
                self._blank(at, offset, length)
            self._rows.append(row)
            self.total = index
        return row

    def _blank(self, at: int, offset: int, length: int) -> None:
        """Blank bytes of a kept row's frame; a row already out of the ring needs nothing."""
        upto, by = self._renumbered
        if at <= upto:  # a row numbered before `follow`, as the decoder still knows it
            at += by
        first = self._rows[0].index if self._rows else at + 1
        if at < first:
            return
        i = at - first
        old = self._rows[i]
        data = bytearray(old.frame)
        data[offset : offset + length] = b"*" * length
        self._rows[i] = replace(old, frame=bytes(data))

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


SECRET = frozenset({"password"})  # blanked in the decoded fields (and by place in the bytes)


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
    tcp = next(
        (dict(la.fields) for la in layers if la.name == "TCP" and la.fields[0][0] != "note"), {}
    )
    if protocol == "tcp" and "flags" in tcp:
        return f"TCP [{tcp['flags']}] seq {tcp['seq']} ack {tcp['ack']} len {tcp['payload']}"
    errors = [v for la in layers for k, v in la.fields if k == "error"]
    if errors:
        return f"{protocol.upper()} {flow} error: {errors[0]}".replace("  ", " ")
    return f"{protocol.upper()} {flow}".strip()
