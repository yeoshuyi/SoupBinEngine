"""A userspace TCP client on one NIC port that hands its connection to the card and takes it back.

The host does the slow path: ARP, the handshake, sending with retransmission, and teardown. Once
the connection is quiet (everything sent is acknowledged), `give_to_fpga` writes its state into a
card flow and hands the flow over. From then on the card owns SEQ, the IP ID and the app counter
(the Order Token):
- the host sends orders with `send_order`: the card stamps them (docs/flow.md);
- the host still receives. It keeps the card's ACK current, and sends its pure ACKs through the
  card's stamp, since only the card knows SEQ.
`take_back` resumes from the card's state. The card keeps no copy of what it sent, so the host
can't resend that; the card's retransmit ring is for that.

One connection per port: `poll` takes every frame the port receives, answers ARP for the local
address, and keeps the frames that aren't this connection's in `other`. Time comes from `now`, so
tests can drive it.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Protocol

from sw.flow.packet import (
    ACK,
    ARP_REPLY,
    ARP_REQUEST,
    FIN,
    PSH,
    RST,
    SYN,
    Arp,
    Segment,
    build_arp,
    build_segment,
    parse_arp,
    parse_segment,
)
from sw.hal.flows import CtrFormat, Field, Flow, Flows, FlowTag, ctr_cfg
from sw.hal.nic import RxFrame
from sw.pktio.udp import FrameError

MSS = 1400
SEQ_MOD = 1 << 32


class TcpError(RuntimeError):
    pass


class PortIo(Protocol):
    """What the client needs of a NIC port: a `Nic`, or a share of one that several clients use."""

    def send(
        self, port: int, frames: Sequence[bytes], *, tags: Sequence[FlowTag | None] | None = None
    ) -> int: ...

    def receive(self, port: int) -> list[RxFrame]: ...


class State(Enum):
    CLOSED = "closed"
    SYN_SENT = "syn-sent"
    ESTABLISHED = "established"
    FIN_WAIT = "fin-wait"  # our FIN is out
    DONE = "done"  # both FINs are acknowledged


@dataclass(frozen=True)
class Endpoint:
    mac: bytes
    ip: str
    port: int


@dataclass(frozen=True)
class Counter:
    """The app counter the card stamps: `width` digits (or bytes) at payload `offset`, in
    messages whose payload byte `type_off` is `type_val` (any, with type_off None)."""

    fmt: CtrFormat
    width: int
    offset: int
    type_off: int | None = None
    type_val: int = 0

    def cfg(self) -> int:
        return ctr_cfg(self.fmt, self.width, self.offset, self.type_off, self.type_val)

    def encode(self, value: int) -> int:
        """`value` as the flow's counter field holds it."""
        base = {CtrFormat.DEC: 10, CtrFormat.HEX: 16}.get(self.fmt, 256)
        if not 0 <= value < min(base**self.width, 1 << 64):
            raise ValueError(f"token {value} does not fit {self.width} {self.fmt.name} places")
        return int(str(value), 16) if self.fmt == CtrFormat.DEC else value

    def decode(self, field_value: int) -> int:
        return int(f"{field_value:x}") if self.fmt == CtrFormat.DEC else field_value


def _zero_token(payload: bytes, counter: Counter) -> bytes:
    end = counter.offset + counter.width
    if end > len(payload):
        raise TcpError("the payload is too short for the token")
    return payload[: counter.offset] + bytes(counter.width) + payload[end:]


def seq_lt(a: int, b: int) -> bool:
    return 0 < (b - a) % SEQ_MOD < SEQ_MOD // 2


@dataclass
class _Unacked:
    seq: int
    segment: Segment
    sent_at: float


@dataclass
class TcpClient:
    nic: PortIo
    port: int
    local: Endpoint
    remote_ip: str
    remote_port: int
    now: Callable[[], float] = time.monotonic
    rto: float = 0.2
    isn: int = field(default_factory=lambda: random.getrandbits(32))
    state: State = State.CLOSED
    remote_mac: bytes | None = None
    snd_una: int = 0
    snd_nxt: int = 0
    rcv_nxt: int = 0
    ip_id: int = 0
    received: bytearray = field(default_factory=bytearray)
    other: list[bytes] = field(default_factory=list)
    retransmits: int = 0
    _unacked: list[_Unacked] = field(default_factory=list)
    _peer_fin: bool = False
    _flows: Flows | None = None
    _flow: int = -1
    _counter: Counter | None = None

    # ------------------------------------------------------------------ the slow path

    def resolve(self, timeout: float = 2.0) -> bytes:
        """The remote MAC, by ARP."""
        request = Arp(ARP_REQUEST, self.local.mac, self.local.ip, b"\0" * 6, self.remote_ip)
        deadline = self.now() + timeout
        while self.remote_mac is None:
            self._send_frames([build_arp(request)])
            retry = self.now() + self.rto
            while self.remote_mac is None and self.now() < min(retry, deadline):
                self.poll()
            if self.now() >= deadline and self.remote_mac is None:
                raise TcpError(f"no ARP reply from {self.remote_ip}")
        return self.remote_mac

    def connect(self, timeout: float = 5.0) -> None:
        if self.state is not State.CLOSED:
            raise TcpError(f"connect in state {self.state.value}")
        self.resolve()
        self.snd_una = self.snd_nxt = self.isn
        self.state = State.SYN_SENT
        self._transmit(SYN, b"")
        self._wait(lambda: self.state is State.ESTABLISHED, timeout, "no SYN-ACK")

    def send(self, data: bytes) -> None:
        """Queue `data` in segments of at most MSS bytes; poll() resends what isn't acknowledged."""
        self._need(State.ESTABLISHED, owned=False)
        for i in range(0, len(data), MSS):
            self._transmit(PSH | ACK, data[i : i + MSS])

    def flush(self, timeout: float = 5.0) -> None:
        """Wait until everything sent is acknowledged."""
        if self.owned:
            raise TcpError("the card owns this connection: it knows what was sent")
        self._wait(lambda: self.snd_una == self.snd_nxt, timeout, "data not acknowledged")

    def close(self, timeout: float = 5.0) -> None:
        self._need(State.ESTABLISHED, owned=False)
        self._transmit(FIN | ACK, b"")
        self.state = State.FIN_WAIT
        self._wait(
            lambda: self.snd_una == self.snd_nxt and self._peer_fin, timeout, "close not answered"
        )
        self.state = State.DONE

    def take(self) -> bytes:
        """The bytes received in order so far, once each."""
        out = bytes(self.received)
        self.received.clear()
        return out

    # ------------------------------------------------------------------ the hand-off

    def give_to_fpga(self, flows: Flows, flow: int, counter: Counter, token: int) -> None:
        """Hand the connection to card flow `flow`, its next Order Token `token`."""
        self._need(State.ESTABLISHED, owned=False)
        if self.snd_una != self.snd_nxt:
            raise TcpError("hand over a quiet connection: data is still unacknowledged")
        flows.set_up(
            flow,
            Flow(
                local_ip=_ip_int(self.local.ip),
                remote_ip=_ip_int(self.remote_ip),
                local_port=self.local.port,
                remote_port=self.remote_port,
                seq=self.snd_nxt,
                ack=self.rcv_nxt,
                ip_id=self.ip_id,
                ctr=counter.encode(token),
                cfg=counter.cfg(),
            ),
        )
        flows.give(flow)
        self._flows, self._flow, self._counter = flows, flow, counter

    def send_order(self, payload: bytes, with_token: bool = True) -> None:
        """An order (or any message) for the card to stamp: its token bytes are left zero."""
        if self._flows is None or self._counter is None:
            raise TcpError("the card doesn't own this connection")
        if with_token:
            payload = _zero_token(payload, self._counter)
        self._send_stamped(PSH | ACK, payload, with_token)

    def stamped_frame(self, payload: bytes, counter: Counter) -> bytes:
        """The frame the card would send for `payload` on this connection, before stamping:
        SEQ, ACK, IP ID, checksums and the token zero. The card's order templates are these."""
        if self.remote_mac is None:
            raise TcpError("the peer's MAC is not known yet")
        payload = _zero_token(payload, counter)
        return build_segment(self._segment(PSH | ACK, payload, 0, stamped=True))

    def take_back(self) -> int:
        """Take the connection back from the card; returns the next Order Token."""
        if self._flows is None or self._counter is None:
            raise TcpError("the card doesn't own this connection")
        back = self._flows.take_back(self._flow)
        self.snd_nxt, self.ip_id = back.seq, back.ip_id
        token = self._counter.decode(back.ctr)
        self._flows, self._flow, self._counter = None, -1, None
        return token

    def card_token(self) -> int:
        """The next Order Token the card will stamp on this connection, from its counter."""
        if self._flows is None or self._counter is None:
            raise TcpError("the card doesn't own this connection")
        return self._counter.decode(self._flows.read(self._flow, Field.CTR))

    @property
    def owned(self) -> bool:
        return self._flows is not None

    # ------------------------------------------------------------------ receiving

    def poll(self) -> None:
        """Take what the port received, and resend what has waited too long for an ACK."""
        for rx in self.nic.receive(self.port):
            if not rx.bad:
                self._receive(rx.data)
        if self._unacked and self.now() - self._unacked[0].sent_at >= self.rto:
            for u in self._unacked:  # go back N: everything from the oldest
                self._send_frames([build_segment(replace(u.segment, ack=self.rcv_nxt))])
                u.sent_at = self.now()
                self.retransmits += 1

    def _receive(self, frame: bytes) -> None:
        arp = parse_arp(frame)
        if arp is not None:
            if arp.op == ARP_REQUEST and arp.target_ip == self.local.ip:
                self._send_frames(
                    [
                        build_arp(
                            Arp(
                                ARP_REPLY,
                                self.local.mac,
                                self.local.ip,
                                arp.sender_mac,
                                arp.sender_ip,
                            )
                        )
                    ]
                )
            elif arp.op == ARP_REPLY and arp.sender_ip == self.remote_ip:
                self.remote_mac = arp.sender_mac
            return
        try:
            s = parse_segment(frame)
        except FrameError:
            self.other.append(frame)
            return
        if (s.src_ip, s.src_port, s.dst_ip, s.dst_port) != (
            self.remote_ip, self.remote_port, self.local.ip, self.local.port
        ):  # fmt: skip
            self.other.append(frame)
            return
        if s.flags & RST:
            self.state = State.CLOSED
            raise TcpError("connection reset by the peer")
        if self.state is State.SYN_SENT:
            if s.flags & SYN and s.flags & ACK and s.ack == (self.isn + 1) % SEQ_MOD:
                self.rcv_nxt = (s.seq + 1) % SEQ_MOD
                self._acked(s.ack)
                self.state = State.ESTABLISHED
                self._send_ack()
            return
        if s.flags & ACK:
            self._acked(s.ack)
        if s.length == 0:
            return
        if s.seq == self.rcv_nxt:
            self.received += s.payload
            self.rcv_nxt = (self.rcv_nxt + s.length) % SEQ_MOD
            if s.flags & FIN:
                self._peer_fin = True
        self._send_ack()  # in order or not: say where we are

    def _acked(self, ack: int) -> None:
        if self.owned:
            # The card sent past snd_nxt; whatever the peer acknowledges is the card's. Only
            # forward: an older ACK arriving late says nothing new.
            if seq_lt(self.snd_una, ack):
                self.snd_una = ack
            return
        if seq_lt(self.snd_una, ack) and not seq_lt(self.snd_nxt, ack):
            self.snd_una = ack
            self._unacked = [u for u in self._unacked if seq_lt(ack, _end(u.seq, u.segment))]

    # ------------------------------------------------------------------ sending

    def _send_ack(self) -> None:
        if self.owned:
            assert self._flows is not None
            self._flows.write(self._flow, Field.ACK, self.rcv_nxt)
            self._send_stamped(ACK, b"", False)
        else:
            self._send_frames([build_segment(self._segment(ACK, b"", self.snd_nxt))])

    def _transmit(self, flags: int, payload: bytes) -> None:
        s = self._segment(flags, payload, self.snd_nxt)
        self._unacked.append(_Unacked(self.snd_nxt, s, self.now()))
        self.snd_nxt = (self.snd_nxt + s.length) % SEQ_MOD
        self._send_frames([build_segment(s)])

    def _segment(self, flags: int, payload: bytes, seq: int, stamped: bool = False) -> Segment:
        if self.remote_mac is None:
            raise TcpError("the remote MAC is not resolved")
        ip_id = 0 if stamped else self.ip_id
        if not stamped:
            self.ip_id = (self.ip_id + 1) & 0xFFFF
        return Segment(
            self.local.mac, self.remote_mac, self.local.ip, self.remote_ip, self.local.port,
            self.remote_port, seq, 0 if stamped else self.rcv_nxt, flags, payload, ip_id,
        )  # fmt: skip

    def _send_stamped(self, flags: int, payload: bytes, with_token: bool) -> None:
        frame = build_segment(self._segment(flags, payload, 0, stamped=True))
        self._send_frames([frame], FlowTag(self._flow, with_token))

    def _send_frames(self, frames: list[bytes], tag: FlowTag | None = None) -> None:
        frames = [f.ljust(60, b"\0") if len(f) < 60 else f for f in frames]
        tags = [tag] * len(frames) if tag is not None else None
        deadline = self.now() + 1.0
        while frames:
            n = self.nic.send(self.port, frames, tags=tags)
            frames = frames[n:]
            tags = tags[n:] if tags is not None else None
            if frames and self.now() >= deadline:
                raise TcpError("the transmit ring stayed full")

    # ------------------------------------------------------------------ helpers

    def _need(self, state: State, owned: bool) -> None:
        if self.state is not state:
            raise TcpError(f"needs state {state.value}, not {self.state.value}")
        if self.owned != owned:
            raise TcpError("the card owns this connection" if self.owned else "the host owns it")

    def _wait(self, done: Callable[[], bool], timeout: float, what: str) -> None:
        deadline = self.now() + timeout
        while not done():
            if self.now() >= deadline:
                raise TcpError(what)
            self.poll()


def _ip_int(ip: str) -> int:
    return int.from_bytes(bytes(int(p) for p in ip.split(".")), "big")


def _end(seq: int, s: Segment) -> int:
    return (seq + s.length) % SEQ_MOD
