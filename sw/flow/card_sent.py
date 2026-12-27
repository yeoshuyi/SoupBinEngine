"""What the card sent on a connection it owns, kept until the peer acknowledges it.

The card runs no TCP, so the host resends for it, from the card's retransmit ring
(docs/flow.md). `CardSent` follows one flow's frames in the ring and says which of them to send
again: after a retransmission timeout everything outstanding (go-back-N, as the peer may take
data in order only), and after three duplicate ACKs the oldest, then one per partial ACK
(NewReno). It does no I/O: the caller reads the ring, and sends what it is given.

A frame the ring no longer held when the host got to it leaves a hole in the stream. Nobody has
its bytes, so unless the peer acknowledges them the connection cannot go on.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from sw.flow.packet import SEQ_MOD, TcpError, parse_segment, seq_lt
from sw.hal.flows import RetxFrame
from sw.pktio.udp import FrameError

DUP_ACKS = 3


@dataclass
class _Sent:
    end: int
    frame: bytes  # as the card sent it
    sent_at: float  # first read or last resent: never before the real send


@dataclass
class _Hole:
    start: int
    end: int
    seen_at: float


@dataclass
class CardSent:
    flow: int
    since: int  # the ring's frames already looked at
    end: int  # SEQ after the newest frame known to be sent
    acked: int = field(init=False)
    _unacked: list[_Sent] = field(default_factory=list)
    _holes: list[_Hole] = field(default_factory=list)
    _dups: int = 0
    _recover: int | None = None  # in recovery until the peer acknowledges this far
    _fast: bool = False  # the recovery began with duplicate ACKs: partial ACKs resend

    def __post_init__(self) -> None:
        self.acked = self.end

    def on_ring(self, head: int, frames: Sequence[RetxFrame], now: float) -> bool:
        """Take the ring's frames since `since`, of which `head` have been written. True if
        some were overwritten before they were read: they may have been this flow's."""
        overran = head - self.since > len(frames)
        self.since = head
        for f in frames:
            if f.flow == self.flow:
                self._add(f.data, now)
        return overran

    def reach(self, seq: int, now: float) -> None:
        """The card has sent up to `seq`: what the ring did not show of it is a hole."""
        if seq_lt(self.end, seq):
            self._holes.append(_Hole(self.end, seq, now))
            self.end = seq

    def on_ack(self, ack: int, pure: bool, now: float) -> list[bytes]:
        """The peer acknowledged up to `ack`, in a segment with nothing else and the window as it
        was if `pure`; returns the frames to send again."""
        if seq_lt(self.acked, ack):
            self.acked, self._dups = ack, 0
            self._unacked = [u for u in self._unacked if seq_lt(ack, u.end)]
            if self._recover is not None and not seq_lt(ack, self._recover):
                self._recover = None
            partial = self._recover is not None and self._fast
            return self._resend(self._unacked[:1], now) if partial else []
        if not (pure and ack == self.acked and self._unacked):
            return []
        self._dups += 1
        if self._dups != DUP_ACKS or self._recover is not None:
            return []
        self._recover, self._fast = self.end, True
        return self._resend(self._unacked[:1], now)

    def due(self, now: float, rto: float) -> list[bytes]:
        """Everything outstanding, once the oldest has waited `rto` for its ACK."""
        if not self._unacked or now - self._unacked[0].sent_at < rto:
            return []
        # The peer's duplicate ACKs for these copies must not start a fast retransmit.
        self._recover, self._fast = self.end, False
        return self._resend(self._unacked, now)

    def check_holes(self, snd_una: int, now: float, rto: float) -> None:
        """Forget the holes the peer has acknowledged; TcpError for one it has not after `rto`."""
        self._holes = [h for h in self._holes if seq_lt(snd_una, h.end)]
        for h in self._holes:
            if now - h.seen_at >= rto:
                raise TcpError(
                    f"card frames [{h.start}, {h.end}) are no longer in the retransmit ring"
                )

    def _add(self, frame: bytes, now: float) -> None:
        try:
            s = parse_segment(frame)
        except FrameError as e:
            raise TcpError(f"a frame in the retransmit ring is damaged: {e}") from e
        self.reach(s.seq, now)
        self.end = (s.seq + s.length) % SEQ_MOD
        if seq_lt(self.acked, self.end):  # the peer can be ahead of what the host has read
            self._unacked.append(_Sent(self.end, frame, now))

    def _resend(self, segments: Sequence[_Sent], now: float) -> list[bytes]:
        for u in segments:
            u.sent_at = now
        return [u.frame for u in segments]
