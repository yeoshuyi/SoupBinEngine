"""What the card sent on a connection it owns, kept until the peer acknowledges it.

The card runs no TCP, so the host resends for it, from the card's retransmit ring
(docs/flow.md). `CardSent` follows one flow's frames in the ring and says which of them to send
again: after a retransmission timeout everything outstanding (go-back-N, as the peer may take
data in order only), and after three duplicate ACKs the oldest, then one per partial ACK
(NewReno). It does no I/O: the caller reads the ring, and sends what it is given.

A frame the ring no longer held when the host got to it leaves a hole in the stream. Nobody has
its bytes, so unless the peer acknowledges them the connection cannot go on.

It also keeps the frames the host sent for the card to stamp until the ring shows them. A hot
frame can cut such a frame short on the line, or the stamper can poison it: it then takes no SEQ
and is not in the ring, so only this record can bring it back. It was cut if a later host frame
of the flow shows first (they pass the stamper in the order they were queued), or if the card
took it from the transmit ring SETTLE_S ago and the ring still does not show it.

A hole may also hide host frames that did go out, which must not be sent twice. A cut frame takes
no SEQ, so a hole is committed frames only: the host frames older than the next one shown all went
out if their lengths fill it exactly and the card sent nothing of its own in it (each of the card's
frames takes a token, so the tokens tell). Otherwise nobody knows which went out, and the
connection is given up: a new login's replay shows what the peer got.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import accumulate
from typing import NoReturn

from sw.flow.packet import SEQ_MOD, Segment, TcpError, parse_segment, seq_lt
from sw.hal.flows import RetxFrame
from sw.pktio.udp import FrameError

DUP_ACKS = 3
CUT_TRIES = 3  # resends of one cut host frame before it is given up: it may never get through
SETTLE_S = 0.01  # far longer than a frame spends between the transmit ring and the ring copy
UNTOLD = "frames were overwritten in the retransmit ring: which host frames went out is unknown"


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
class HostFrame:
    """A frame the host sent for the card to stamp."""

    payload: bytes  # the token zeroed when with_token
    with_token: bool
    mark: int  # the port's transmit count once it was queued
    tries: int = 0  # resends so far
    taken_at: float | None = None  # when the card was seen to have taken it


@dataclass
class CardSent:
    flow: int
    since: int  # the ring's frames already looked at
    end: int  # SEQ after the newest frame known to be sent
    token: slice = slice(0, 0)  # where the card writes the token in a payload
    next_token: int = 0  # the card's, after the newest frame shown that took one
    token_of: Callable[[bytes], int] = lambda payload: -1  # the token a payload carries
    card_counter: Callable[[], int] = lambda: -1  # the card's next token, read from the flow
    abandoned: list[bytes] = field(default_factory=list)  # host payloads cut too often
    acked: int = field(init=False)
    _unacked: list[_Sent] = field(default_factory=list)
    _holes: list[_Hole] = field(default_factory=list)
    _pending: list[HostFrame] = field(default_factory=list)  # oldest first
    _cut: list[HostFrame] = field(default_factory=list)  # proven cut, not yet handed out
    _missing: int = 0  # bytes of holes not yet set against the host frames
    _card_in_hole: bool = False  # a token skipped: the card's own frames are in those bytes
    _broken: str = ""  # why no frame may be resent any more
    _dups: int = 0
    _recover: int | None = None  # in recovery until the peer acknowledges this far
    _fast: bool = False  # the recovery began with duplicate ACKs: partial ACKs resend

    def __post_init__(self) -> None:
        self.acked = self.end

    def on_ring(
        self, head: int, frames: Sequence[RetxFrame], now: float, sent_to: int | None = None
    ) -> None:
        """Take the ring's frames since `since`, of which `head` have been written. `sent_to` is
        the flow's SEQ, read before the last of them, for when some were overwritten unread: the
        newest of this flow's may be among those, with none after it to show the gap. TcpError if
        which host frames went out can no longer be told, or a frame is damaged: then for good."""
        if self._broken:
            raise TcpError(self._broken)
        self.since = head
        mine = [(f, self._parse(f.data)) for f in frames if f.flow == self.flow]
        for k, (f, segment) in enumerate(mine):
            self._add(segment, f.data, now)
            if f.hot:
                self._count_token(segment.payload)
            else:
                self._match(segment.payload, mine[k + 1 :])
        if sent_to is not None:
            self.reach(sent_to, now)
        self._fill_to_the_end()

    def reach(self, seq: int, now: float) -> None:
        """The card has sent up to `seq`: what the ring did not show of it is a hole."""
        if seq_lt(self.end, seq):
            self._holes.append(_Hole(self.end, seq, now))
            self._missing += (seq - self.end) % SEQ_MOD
            self.end = seq

    def sent_host(self, payload: bytes, with_token: bool, mark: int, tries: int = 0) -> None:
        """A frame was queued for the card to stamp, the port's transmit count then `mark`."""
        self._pending.append(HostFrame(payload, with_token, mark, tries))

    def settle(
        self, read_at: float, now: Callable[[], float], taken: Callable[[int], bool]
    ) -> list[HostFrame]:
        """The host frames to send again, once the ring has been read, starting at `read_at`.
        `taken(mark)` says whether the card has taken the frames up to `mark`. Those already
        resent CUT_TRIES times go to `abandoned`."""
        while (
            self._pending
            and (at := self._pending[0].taken_at) is not None
            and read_at - at >= SETTLE_S
        ):
            self._cut.append(self._pending.pop(0))
        for p in self._pending:
            if p.taken_at is None:
                if not taken(p.mark):
                    break
                p.taken_at = now()  # after the look: never before the card had it
        cut, self._cut = self._cut, []
        self.abandoned += [p.payload for p in cut if p.tries >= CUT_TRIES]
        return [p for p in cut if p.tries < CUT_TRIES]

    def put_back(self, frames: Sequence[HostFrame]) -> None:
        """Frames `settle` gave out that could not be sent: it gives them out again."""
        self._cut[:0] = frames

    def take_unshown(self) -> list[HostFrame]:
        """Every host frame the ring has not shown, oldest first. Once the flow is the host's
        again and the ring has been read a last time, these were all cut."""
        out, self._cut, self._pending = self._cut + self._pending, [], []
        return out

    def take_unacked(self) -> list[tuple[bytes, float]]:
        """The outstanding frames as the card sent them, each with the time it was last sent,
        for a caller that resends them itself from now on."""
        out, self._unacked = [(u.frame, u.sent_at) for u in self._unacked], []
        return out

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

    def _count_token(self, payload: bytes) -> None:
        token = self.token_of(payload)
        self._card_in_hole |= bool(self._missing) and token != self.next_token
        self.next_token = token + 1

    def _card_frames_unseen(self, later: Sequence[tuple[RetxFrame, Segment]]) -> bool:
        """Whether the holes so far may hold frames the card sent itself: the token of the next
        one shown says, or else the flow's counter."""
        if self._card_in_hole:
            return True
        token = next((self.token_of(s.payload) for f, s in later if f.hot), None)
        return (self.card_counter() if token is None else token) != self.next_token

    def _reads_as(self, pending: HostFrame, payload: bytes) -> bool:
        if not pending.with_token:
            return pending.payload == payload
        blank = bytes(len(payload[self.token]))
        return pending.payload == payload[: self.token.start] + blank + payload[self.token.stop :]

    def _match(self, payload: bytes, later: Sequence[tuple[RetxFrame, Segment]]) -> None:
        """The ring shows a host frame: it is the oldest pending one that reads the same, and
        those before it were cut. Frames that read the same are interchangeable. Behind a hole,
        those before it were cut or are in the hole."""
        matches = [i for i, p in enumerate(self._pending) if self._reads_as(p, payload)]
        if self._missing and self._pending and matches != [0]:
            del self._pending[: self._filling(matches, later)]  # they went out
            matches = [0]
        self._missing, self._card_in_hole = 0, False
        if not matches:
            return
        frame = self._pending[matches[0]]
        self._cut += self._pending[: matches[0]]
        del self._pending[: matches[0] + 1]
        if frame.with_token:
            self._count_token(payload)

    def _filling(self, matches: list[int], later: Sequence[tuple[RetxFrame, Segment]]) -> int:
        """How many of the oldest pending frames are the hole, the one shown being one of
        `matches`. It has to be the only one that leaves enough before it to fill the hole."""
        sizes = list(accumulate((len(p.payload) for p in self._pending), initial=0))
        enough = [i for i in matches if sizes[i] >= self._missing]
        if len(enough) != 1 or sizes[enough[0]] != self._missing or self._card_frames_unseen(later):
            self._give_up(UNTOLD)
        return enough[0]

    def _fill_to_the_end(self) -> None:
        """A hole with no host frame after it holds every pending one, or nobody can tell."""
        if self._missing and self._pending:
            filled = sum(len(p.payload) for p in self._pending) == self._missing
            if not filled or self._card_frames_unseen([]):
                self._give_up(UNTOLD)
            self._pending.clear()
        self._missing, self._card_in_hole = 0, False

    def check_open(self) -> None:
        """Raises once resending has been given up: a frame sent now could be cut unseen."""
        if self._broken:
            raise TcpError(self._broken)

    def _give_up(self, why: str) -> NoReturn:
        self._broken = why
        self._pending.clear()  # none of them may be sent again
        self._cut.clear()
        raise TcpError(self._broken)

    def _parse(self, frame: bytes) -> Segment:
        try:
            return parse_segment(frame)
        except FrameError as e:
            # The batch is left half read, so a frame of it that did go out would seem cut.
            self._give_up(f"a frame in the retransmit ring is damaged: {e}")

    def _add(self, s: Segment, frame: bytes, now: float) -> None:
        self.reach(s.seq, now)
        self.end = (s.seq + s.length) % SEQ_MOD
        if seq_lt(self.acked, self.end):  # the peer can be ahead of what the host has read
            self._unacked.append(_Sent(self.end, frame, now))

    def _resend(self, segments: Sequence[_Sent], now: float) -> list[bytes]:
        for u in segments:
            u.sent_at = now
        return [u.frame for u in segments]
