"""The lab exchange's own small network stack, for running it on frames instead of sockets.

`NetStack` is one IPv4 host on an Ethernet link, with no I/O of its own:
- `receive(frame)` takes a frame from the link, and `take_frames()` returns the frames to send;
- `poll()` resends what has waited too long for an acknowledgement.

It answers ARP for its address, sends UDP (the market feed, to a multicast group), and runs TCP
servers on the ports given to `listen`:
- **Receiving:** segments are taken in order only; one out of order is dropped and answered with
  the current ACK. The peer's FIN is acknowledged, and `close()` sends ours.
- **Sending:** go-back-N. When the oldest unacknowledged segment has waited `rto_ns`, everything
  from it on is sent again.
- **Checks:** a frame with a bad IPv4 or TCP checksum, or with options, is dropped and counted, as
  the kernel would. A segment for no connection is answered with a reset.

Peer MAC addresses are learnt from the frames that arrive, so a reply needs no ARP of its own.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from sw.flow.packet import (
    ACK,
    ARP_REPLY,
    ARP_REQUEST,
    FIN,
    RST,
    SYN,
    Arp,
    Segment,
    build_arp,
    build_segment,
    parse_arp,
    parse_segment,
)
from sw.flow.tcp import seq_lt
from sw.pktio import udp

SEQ_MOD = 1 << 32
MSS = 1400


@dataclass
class NetStats:
    frames_in: int = 0
    arp_answered: int = 0
    bad_frames: int = 0  # checksums, options, not IPv4/TCP/ARP
    udp_in: int = 0  # the exchange takes no UDP; counted and dropped
    segments_in: int = 0
    out_of_order: int = 0
    retransmits: int = 0
    resets_sent: int = 0


class TcpState(Enum):
    SYN_RCVD = "syn-rcvd"
    ESTABLISHED = "established"
    CLOSING = "closing"  # our FIN sent, waiting for it to be acknowledged or for theirs
    CLOSED = "closed"


@dataclass
class _Sent:
    seq: int
    flags: int
    payload: bytes
    sent_at: int

    @property
    def end(self) -> int:
        return (self.seq + len(self.payload) + bool(self.flags & (SYN | FIN))) % SEQ_MOD


@dataclass
class Connection:
    stack: NetStack
    remote_mac: bytes
    remote_ip: str
    remote_port: int
    local_port: int
    isn: int
    rcv_nxt: int
    state: TcpState = TcpState.SYN_RCVD
    snd_una: int = 0
    snd_nxt: int = 0
    peer_fin: bool = False
    our_fin: bool = False
    received: bytearray = field(default_factory=bytearray)
    _unacked: list[_Sent] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, int, int]:
        return self.remote_ip, self.remote_port, self.local_port

    def send(self, data: bytes) -> None:
        if self.state is not TcpState.ESTABLISHED or self.our_fin:
            raise ConnectionError(f"send in state {self.state.value}")
        for i in range(0, len(data), MSS):
            self._transmit(ACK, data[i : i + MSS])

    def take(self) -> bytes:
        """The bytes received in order so far, once each."""
        out = bytes(self.received)
        self.received.clear()
        return out

    def close(self) -> None:
        if self.our_fin or self.state is TcpState.CLOSED:
            return
        self.our_fin = True
        self._transmit(FIN | ACK, b"")
        self.state = TcpState.CLOSING

    def _transmit(self, flags: int, payload: bytes) -> None:
        sent = _Sent(self.snd_nxt, flags, payload, self.stack.now_ns())
        self._unacked.append(sent)
        self.snd_nxt = sent.end
        self._emit(sent.seq, flags, payload)

    def _emit(self, seq: int, flags: int, payload: bytes = b"") -> None:
        self.stack.emit_segment(self, seq, self.rcv_nxt, flags, payload)

    def _on_segment(self, s: Segment) -> None:
        if s.flags & RST:
            self.state = TcpState.CLOSED
            return
        if s.flags & SYN:  # the peer did not hear our SYN-ACK: say it again
            if self.state is TcpState.SYN_RCVD:
                self._emit(self.isn, SYN | ACK)
            return  # a SYN with a new ISN never gets here: NetStack replaces the connection
        if s.flags & ACK:
            self._acked(s.ack)
        if s.length or s.seq != self.rcv_nxt:  # data, or a segment outside the window
            if s.length and s.seq == self.rcv_nxt:
                self.received += s.payload
                self.rcv_nxt = (self.rcv_nxt + s.length) % SEQ_MOD
                if s.flags & FIN:
                    self.peer_fin = True
            elif s.length:
                self.stack.stats.out_of_order += 1
            self._emit(self.snd_nxt, ACK)  # unacceptable or not: say where we are, as RFC 793 asks
        if self.peer_fin and self.our_fin and self.snd_una == self.snd_nxt:
            self.state = TcpState.CLOSED

    def _acked(self, ack: int) -> None:
        if not (seq_lt(self.snd_una, ack) and not seq_lt(self.snd_nxt, ack)):
            return  # nothing new, or past what was sent
        self.snd_una = ack
        self._unacked = [u for u in self._unacked if seq_lt(ack, u.end)]
        if self.state is TcpState.SYN_RCVD:
            self.state = TcpState.ESTABLISHED
            self.stack._accepted.append(self)

    def _poll(self, now_ns: int) -> None:
        if self._unacked and now_ns - self._unacked[0].sent_at >= self.stack.rto_ns:
            for u in self._unacked:
                self._emit(u.seq, u.flags, u.payload)
                u.sent_at = now_ns
                self.stack.stats.retransmits += 1


class NetStack:
    def __init__(
        self,
        mac: bytes,
        ip: str,
        now_ns: Callable[[], int],
        rto_ns: int = 200_000_000,
        rng: random.Random | None = None,
    ) -> None:
        self.mac, self.ip = mac, ip
        self.now_ns = now_ns
        self.rto_ns = rto_ns
        self.rng = rng or random.Random(0)
        self.stats = NetStats()
        self.listening: set[int] = set()
        self.connections: dict[tuple[str, int, int], Connection] = {}
        self._accepted: list[Connection] = []
        self._out: list[bytes] = []
        self._ip_id = 0

    def listen(self, port: int) -> None:
        self.listening.add(port)

    def accept(self) -> list[Connection]:
        """Connections established since the last call."""
        out, self._accepted = self._accepted, []
        return out

    def take_frames(self) -> list[bytes]:
        out, self._out = self._out, []
        return out

    def _next_ip_id(self) -> int:
        self._ip_id = (self._ip_id + 1) & 0xFFFF
        return self._ip_id

    def send_udp(
        self, dst_ip: str, dst_port: int, src_port: int, payload: bytes, dst_mac: bytes
    ) -> None:
        self._out.append(
            udp.build(
                udp.Datagram(
                    src_mac=self.mac, dst_mac=dst_mac, src_ip=self.ip, dst_ip=dst_ip,
                    src_port=src_port, dst_port=dst_port, payload=payload, ip_id=self._next_ip_id(),
                )
            )
        )  # fmt: skip

    def send_multicast(self, group: str, dst_port: int, src_port: int, payload: bytes) -> None:
        self.send_udp(group, dst_port, src_port, payload, udp.multicast_mac(group))

    def emit_segment(self, c: Connection, seq: int, ack: int, flags: int, payload: bytes) -> None:
        self._out.append(
            build_segment(
                Segment(
                    self.mac, c.remote_mac, self.ip, c.remote_ip, c.local_port, c.remote_port,
                    seq, ack, flags, payload, self._next_ip_id(),
                )
            )
        )  # fmt: skip

    def poll(self) -> None:
        now = self.now_ns()
        for c in list(self.connections.values()):
            c._poll(now)
            if c.state is TcpState.CLOSED:
                del self.connections[c.key]

    def receive(self, frame: bytes) -> None:
        self.stats.frames_in += 1
        arp = parse_arp(frame)
        if arp is not None:
            if arp.op == ARP_REQUEST and arp.target_ip == self.ip:
                self.stats.arp_answered += 1
                reply = Arp(ARP_REPLY, self.mac, self.ip, arp.sender_mac, arp.sender_ip)
                self._out.append(build_arp(reply))
            return
        if frame[0] & 1 or frame[:6] != self.mac:
            return  # multicast, broadcast or another host's: not for this host's TCP
        try:
            s = parse_segment(frame)
        except udp.FrameError:
            try:
                udp.parse(frame)
                self.stats.udp_in += 1
            except udp.FrameError:
                self.stats.bad_frames += 1
            return
        if s.dst_ip != self.ip:
            return
        self.stats.segments_in += 1
        c = self.connections.get((s.src_ip, s.src_port, s.dst_port))
        if (
            c is not None
            and s.flags & SYN
            and not s.flags & ACK
            and s.seq != (c.rcv_nxt - 1) % SEQ_MOD
        ):
            # A new ISN from the same port: the peer restarted. The old connection is gone, so
            # forget it (its owner sees it CLOSED) and take the SYN as a new connection.
            c.state = TcpState.CLOSED
            del self.connections[c.key]
            c = None
        if c is not None:
            c._on_segment(s)
            if c.state is TcpState.CLOSED:
                del self.connections[c.key]
            return
        if s.flags & SYN and not s.flags & ACK and s.dst_port in self.listening:
            isn = self.rng.getrandbits(32)
            c = Connection(
                self, s.src_mac, s.src_ip, s.src_port, s.dst_port, isn,
                rcv_nxt=(s.seq + 1) % SEQ_MOD, snd_una=isn, snd_nxt=isn,
            )  # fmt: skip
            self.connections[c.key] = c
            c._transmit(SYN | ACK, b"")
            return
        if not s.flags & RST:  # nobody here: reset, as RFC 793 says
            self.stats.resets_sent += 1
            seq = s.ack if s.flags & ACK else 0
            self._out.append(
                build_segment(
                    Segment(
                        self.mac, s.src_mac, self.ip, s.src_ip, s.dst_port, s.src_port, seq,
                        (s.seq + s.length) % SEQ_MOD, RST | ACK, b"", self._next_ip_id(),
                    )
                )
            )  # fmt: skip
