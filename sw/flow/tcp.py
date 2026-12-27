"""A userspace TCP client on one NIC port that hands its connection to the card and takes it back.

The host does the slow path: ARP, the handshake, sending with retransmission, and teardown. Once
the connection is quiet (everything sent is acknowledged), `give_to_fpga` writes its state into a
card flow and hands the flow over. From then on the card owns SEQ, the IP ID and the app counter
(the Order Token):
- the host sends orders with `send_order`: the card stamps them (docs/flow.md);
- the host still receives. It keeps the card's ACK current, and sends its pure ACKs through the
  card's stamp, since only the card knows SEQ.
While the card owns the connection the host also resends what the card sent and the peer has not
acknowledged, from the card's retransmit ring, and sends again a frame of its own that was cut
short on the line (sw.flow.card_sent). `take_back` resumes from the card's state and goes on
resending what is still unacknowledged.

One connection per port: `poll` takes every frame the port receives, answers ARP for the local
address, and keeps the frames that aren't this connection's in `other`. Time comes from `now`, so
tests can drive it.
"""

from __future__ import annotations

import contextlib
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Protocol

from sw.flow.card_sent import SETTLE_S, CardSent, HostFrame
from sw.flow.packet import (
    ACK,
    ARP_REPLY,
    ARP_REQUEST,
    FIN,
    HEADERS_LEN,
    PSH,
    RST,
    SEQ_MOD,
    SYN,
    Arp,
    Segment,
    TcpError,
    build_arp,
    build_segment,
    parse_arp,
    parse_segment,
    seq_lt,
)
from sw.hal.flows import (
    RETX_MAX,
    CtrFormat,
    Field,
    Flow,
    FlowError,
    Flows,
    FlowTag,
    RetxFrame,
    ctr_cfg,
)
from sw.hal.nic import NicError, RxFrame
from sw.pktio.udp import FrameError

__all__ = ["MSS", "Counter", "Endpoint", "PortIo", "State", "TcpClient", "TcpError", "seq_lt"]

MSS = 1400
TX_DRAIN_S = 1.0  # for the card to take the queued frames before a take-back


class PortIo(Protocol):
    """What the client needs of a NIC port: a `Nic`, or a share of one that several clients use."""

    def send(
        self, port: int, frames: Sequence[bytes], *, tags: Sequence[FlowTag | None] | None = None
    ) -> int: ...

    def receive(self, port: int) -> list[RxFrame]: ...

    def tx_mark(self, port: int) -> int: ...

    def tx_done(self, port: int, mark: int) -> bool: ...

    def retx_head(self) -> int: ...

    def retx_frames(self, since: int = 0) -> tuple[int, list[RetxFrame]]: ...


class State(Enum):
    CLOSED = "closed"
    SYN_SENT = "syn-sent"
    ESTABLISHED = "established"
    FIN_WAIT = "fin-wait"  # our FIN is out
    DONE = "done"  # both FINs are acknowledged
    LOST = "lost"  # where the card left the stream is unknown: nothing more is sent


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

    def read(self, digits: bytes) -> int:
        """The value of the counter's bytes in a payload; -1 if they are not one."""
        base = {CtrFormat.DEC: 10, CtrFormat.HEX: 16}.get(self.fmt)
        if base is None:
            return int.from_bytes(digits, "big")
        try:
            return int(digits, base)
        except ValueError:
            return -1


def _zero_token(payload: bytes, counter: Counter) -> bytes:
    end = counter.offset + counter.width
    if end > len(payload):
        raise TcpError("the payload is too short for the token")
    return payload[: counter.offset] + bytes(counter.width) + payload[end:]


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
    card_retransmits: int = 0  # frames resent from the card's ring
    cut_resends: int = 0  # host frames sent again because they were cut
    card_end: int | None = None  # the card's next token at the last take-back, if it had one
    _unacked: list[_Unacked] = field(default_factory=list)
    _peer_fin: bool = False
    _peer_window: int = 0  # as the peer's last segment advertised it
    _flows: Flows | None = None
    _flow: int = -1
    _counter: Counter | None = None
    _card: CardSent | None = None
    _card_ack: int = 0  # the ACK number the card's flow holds
    _tx_mark: int = 0  # the port's transmit count after the last frame queued here
    _resent: list[bytes] = field(default_factory=list)  # cut payloads sent again
    _abandoned: list[bytes] = field(default_factory=list)  # cut payloads given up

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
        try:
            since = self.nic.retx_head()  # before the card can send: nothing is missed
        except NicError as e:
            raise TcpError(f"the card could not resend its frames: {e}") from e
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
        token_at = slice(counter.offset, counter.offset + counter.width)
        self._card = CardSent(
            flow,
            since,
            self.snd_nxt,
            token_at,
            token,
            lambda payload: counter.read(payload[token_at]),
            lambda: counter.decode(flows.read(flow, Field.CTR)),
        )
        self._card_ack = self.rcv_nxt

    def send_order(self, payload: bytes, with_token: bool = True) -> None:
        """An order (or any message) for the card to stamp: its token bytes are left zero."""
        if self._flows is None or self._counter is None or self._card is None:
            raise TcpError("the card doesn't own this connection")
        self._card.check_open()
        if with_token:
            payload = _zero_token(payload, self._counter)
        if HEADERS_LEN + len(payload) > RETX_MAX:  # the ring would not keep a copy to resend
            raise TcpError(f"a payload of {len(payload)} bytes makes a frame over {RETX_MAX}")
        self._send_host(self._card, payload, with_token)

    def take_cut_resends(self) -> list[bytes]:
        """The payloads of cut frames sent again since the last call. Each now follows the frames
        that were sent after it, which may matter to the caller's protocol."""
        out, self._resent = self._resent, []
        return out

    def take_abandoned(self) -> list[bytes]:
        """The payloads given up since the last call: cut every time, they never reached the
        peer."""
        out, self._abandoned = self._abandoned, []
        return out

    def stamped_frame(self, payload: bytes, counter: Counter) -> bytes:
        """The frame the card would send for `payload` on this connection, before stamping:
        SEQ, ACK, IP ID, checksums and the token zero. The card's order templates are these."""
        if self.remote_mac is None:
            raise TcpError("the peer's MAC is not known yet")
        payload = _zero_token(payload, counter)
        return build_segment(self._segment(PSH | ACK, payload, 0, stamped=True))

    def take_back(self) -> int:
        """Take the connection back from the card; returns the next Order Token.

        What the card sent and the peer has not acknowledged is resent by the host from here
        on, and a host frame that was cut goes out again from the host."""
        if self._flows is None or self._counter is None or self._card is None:
            raise TcpError("the card doesn't own this connection")
        flows, flow, counter, card = self._flows, self._flow, self._counter, self._card
        self._drain_tx()  # a frame still on its way to the stamper would pass unstamped
        try:
            owned = flows.state(flow).fpga
            back = flows.take_back(flow)
        except FlowError as e:
            raise TcpError(f"the card's flow table failed: {e}") from e
        self.card_end = counter.decode(back.ctr) if owned else None
        try:
            if not owned:
                raise TcpError("the card was reset, the connection is lost")
            self._read_ring(card, back.seq)  # nothing more is committed: what it lacks was cut
        except TcpError:
            self._card, self.state = None, State.LOST
            self._unacked.clear()
            raise
        finally:
            self._flows, self._flow, self._counter = None, -1, None
        self.snd_nxt, self.ip_id = back.seq, back.ip_id
        for frame, sent_at in card.take_unacked():
            s = parse_segment(frame)
            self._unacked.append(_Unacked(s.seq, s, sent_at))
        self._abandoned += card.abandoned
        card.abandoned.clear()
        self._send_cut_from_host(card.take_unshown())
        return counter.decode(back.ctr)

    def _send_cut_from_host(self, frames: Sequence[HostFrame]) -> None:
        """The frames found cut at a take-back, as new data of the host's."""
        out = []
        for f in frames:
            if f.with_token:  # only the card can write its token
                self._abandoned.append(f.payload)
            else:
                out.append(build_segment(self._queue(PSH | ACK, f.payload)))
                self._count_resend(f.payload)
        # All are queued before any is sent: what a full ring refuses now, go-back-N sends.
        with contextlib.suppress(TcpError):
            self._send_frames(out)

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
        received = self.nic.receive(self.port)
        read_at = 0.0
        if self._card is not None and self.owned:
            read_at = self.now()
            self._read_ring(self._card)  # after receiving: it holds all these ACKs can cover
            self._check_owned()
        for rx in received:
            if not rx.bad:
                self._receive(rx.data)
        if self._card is not None:
            self._card.check_holes(self.snd_una, self.now(), self.rto)
            if self.owned:
                self._resend_cut(self._card, read_at)
                self._resend_card(self._card.due(self.now(), self.rto))
        if self._unacked and self.now() - self._unacked[0].sent_at >= self.rto:
            for u in self._unacked:  # go back N: everything from the oldest
                self._send_frames([build_segment(replace(u.segment, ack=self.rcv_nxt))])
                u.sent_at = self.now()
                self.retransmits += 1

    def _read_ring(self, card: CardSent, sent_to: int | None = None) -> None:
        """Give `card` the ring's new frames; `sent_to` is the flow's SEQ, if it is final."""
        try:
            head, frames = self.nic.retx_frames(card.since)
            if head - card.since > len(frames):  # some were overwritten unread
                if sent_to is None:  # read the SEQ first, then the ring up to it
                    assert self._flows is not None
                    sent_to = self._flows.read(self._flow, Field.SEQ)
                head, newer = self.nic.retx_frames(head)
                frames = frames + newer
            card.on_ring(head, frames, self.now(), sent_to)
        except NicError as e:
            raise TcpError(f"the card was reset, the connection is lost: {e}") from e
        except FlowError as e:
            raise TcpError(f"the card's flow table failed: {e}") from e

    def _check_owned(self) -> None:
        """A reset card can have written past every ring count the host has seen: then only the
        flow, which it no longer owns, tells."""
        assert self._flows is not None
        try:
            owned = self._flows.state(self._flow).fpga
        except FlowError as e:
            raise TcpError(f"the card's flow table failed: {e}") from e
        if not owned:
            raise TcpError("the card was reset, the connection is lost: it no longer owns the flow")

    def _resend_card(self, frames: Sequence[bytes]) -> None:
        """Send the card's frames again, as they went out but with the current ACK (a peer drops
        one that is too old). Untagged, so the stamper passes them and the card's SEQ stays."""
        for frame in frames:
            s = replace(parse_segment(frame), ack=self.rcv_nxt)
            self._send_frames([build_segment(s)])
            self.card_retransmits += 1

    def _resend_cut(self, card: CardSent, read_at: float) -> None:
        """Through the stamp again: the cut frame took no SEQ, so this is new data."""
        done = lambda mark: self.nic.tx_done(self.port, mark)  # noqa: E731
        cut = card.settle(read_at, self.now, done)
        self._abandoned += card.abandoned
        card.abandoned.clear()
        sent = 0
        try:
            for f in cut:
                self._send_host(card, f.payload, f.with_token, f.tries + 1)
                self._count_resend(f.payload)
                sent += 1
        finally:
            card.put_back(cut[sent:])  # a full transmit ring: the next poll tries again

    def _count_resend(self, payload: bytes) -> None:
        self.cut_resends += 1
        self._resent.append(payload)

    def _drain_tx(self) -> None:
        """Wait until the card has taken every frame queued here, and SETTLE_S more for the
        last of them to pass the stamper. Nothing is sent meanwhile."""
        deadline = self.now() + TX_DRAIN_S
        while not self.nic.tx_done(self.port, self._tx_mark):
            if self.now() >= deadline:
                raise TcpError("the card did not take the queued frames")
        settled = self.now() + SETTLE_S
        while self.now() < settled:
            pass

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
        if self.state is State.LOST:
            return
        same_window, self._peer_window = s.window == self._peer_window, s.window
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
            if self._card is not None and self.owned:
                pure = s.flags == ACK and not s.payload and same_window  # RFC 5681
                self._resend_card(self._card.on_ack(s.ack, pure, self.now()))
        if s.length == 0:
            return
        # A resent segment may start with bytes already taken (a peer can merge segments);
        # one that starts past rcv_nxt wraps to a huge skip and is left alone.
        skip = (self.rcv_nxt - s.seq) % SEQ_MOD
        if skip < s.length:
            self.received += s.payload[skip:]
            self.rcv_nxt = (self.rcv_nxt + s.length - skip) % SEQ_MOD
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
            if self._card_ack != self.rcv_nxt:  # a flow command: not for every duplicate
                self._flows.write(self._flow, Field.ACK, self.rcv_nxt)
                self._card_ack = self.rcv_nxt
            self._send_stamped(ACK, b"", False)
        else:
            self._send_frames([build_segment(self._segment(ACK, b"", self.snd_nxt))])

    def _transmit(self, flags: int, payload: bytes) -> None:
        self._send_frames([build_segment(self._queue(flags, payload))])

    def _queue(self, flags: int, payload: bytes) -> Segment:
        """The next segment of the stream, kept to be resent until it is acknowledged."""
        s = self._segment(flags, payload, self.snd_nxt)
        self._unacked.append(_Unacked(self.snd_nxt, s, self.now()))
        self.snd_nxt = (self.snd_nxt + s.length) % SEQ_MOD
        return s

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

    def _send_host(self, card: CardSent, payload: bytes, with_token: bool, tries: int = 0) -> None:
        self._send_stamped(PSH | ACK, payload, with_token)
        if payload:  # it takes sequence space, so the ring will show it
            card.sent_host(payload, with_token, self._tx_mark, tries)

    def _send_stamped(self, flags: int, payload: bytes, with_token: bool) -> None:
        frame = build_segment(self._segment(flags, payload, 0, stamped=True))
        self._send_frames([frame], FlowTag(self._flow, with_token))

    def _send_frames(self, frames: list[bytes], tag: FlowTag | None = None) -> None:
        frames = [f.ljust(60, b"\0") if len(f) < 60 else f for f in frames]
        tags = [tag] * len(frames) if tag is not None else None
        deadline = self.now() + 1.0
        while frames:
            n = self.nic.send(self.port, frames, tags=tags)
            self._tx_mark = self.nic.tx_mark(self.port)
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
