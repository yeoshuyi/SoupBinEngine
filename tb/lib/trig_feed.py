"""Feed frames for the trigger front end's testbenches, and what the card model does with them
(sw/hal/mock_t2t.py): its own MoldUDP64 rules, message list and tapped fields."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from sw.hal.mock_t2t import MockT2t, tap_fields
from sw.hal.t2t import TAPS, Reason
from sw.pktio import udp

ORDER_BOOK_STATE = ord("O")
KINDS = b"AECDPO"  # cam_kind's bits, in order
# A type's usual length, and the fewest bytes that hold its fields.
LENGTHS = {"A": 45, "E": 52, "C": 58, "D": 18, "P": 50, "O": 29, "T": 5}
NEED = {"A": 34, "E": 26, "C": 56, "D": 18, "P": 34, "O": 9, "T": 5}


def message(rng: random.Random) -> bytes:
    """A message of random bytes: usually whole, sometimes around the fewest its fields need."""
    kind = rng.choice("AAEECCDDDPPOOT")
    size = LENGTHS[kind]
    roll = rng.random()
    if roll < 0.2:
        size = max(4, NEED[kind] - rng.choice((0, 1)))
    elif roll < 0.25:
        size = rng.randrange(4, LENGTHS[kind] + 1)
    elif roll < 0.3:
        size += rng.randrange(1, 8)
    return kind.encode() + rng.randbytes(size - 1)


def payload(seq: int, count: int, messages: list[bytes]) -> bytes:
    blocks = b"".join(len(m).to_bytes(2, "big") + m for m in messages)
    return b"SESSION001" + seq.to_bytes(8, "big") + count.to_bytes(2, "big") + blocks


def frame(data: bytes) -> bytes:
    """A UDP frame around `data`, without the FCS."""
    return udp.build(
        udp.Datagram(
            src_mac=bytes(range(6)),
            dst_mac=bytes(range(6, 12)),
            src_ip="10.0.0.1",
            dst_ip="239.1.1.1",
            src_port=4000,
            dst_port=5000,
            payload=data,
        )
    )


@dataclass(frozen=True)
class Taken:
    """A message the card acts on: its place in the frame and the fields it gives."""

    index: int
    at: int  # frame offset of its type byte
    type: int
    obid: int
    side: int
    quantity: int | None
    price: int | None

    @property
    def state(self) -> bool:
        return self.type == ORDER_BOOK_STATE

    @property
    def kind(self) -> int:
        return 1 << KINDS.index(self.type)

    @property
    def id_end(self) -> int:
        """Frame offset of the Order Book ID's last byte."""
        return self.at + (5 if self.state else TAPS[self.type].order_book_id) + 3

    @property
    def last(self) -> int:
        """Frame offset of the last side, quantity or price byte."""
        tap = TAPS[self.type]
        ends = [self.at + tap.side]
        ends += [self.at + o + n - 1 for o, n in ((tap.quantity, 8), (tap.price, 4)) if o]
        return max(ends)


class Model:
    """MockT2t's handling of a feed frame, up to the triggers: its disarm events, the messages
    it goes on to look at and its mold_next."""

    def __init__(self) -> None:
        self.t2t = MockT2t(1, lambda f: True, lambda *a: (False, 0), lambda: 0, lambda: [True] * 2)
        self.events: list[tuple[bool, int]] = []  # (duplicate, sequence)
        self.taken: list[Taken] = []
        self._base = 0
        self.t2t._catch_up = lambda *a, **k: None  # type: ignore[method-assign]
        self.t2t._disarm = self._disarm  # type: ignore[method-assign]
        self.t2t._message = self._message  # type: ignore[method-assign]

    def _disarm(self, reason: Reason, at: int, *args: Any, sequence: int = 0, **kw: Any) -> None:
        self.events.append((reason is Reason.MOLD_DUPLICATE, sequence))

    def _message(
        self, frame: bytes, at: int, seq: int, sof: int, verdict: int, bad_fcs: bool
    ) -> None:
        kind = frame[at]
        if kind == ORDER_BOOK_STATE and at + 9 <= len(frame):
            obid = int.from_bytes(frame[at + 5 : at + 9], "big")
            self.taken.append(Taken(seq - self._base, at, kind, obid, 0, None, None))
            return
        fields = tap_fields(frame, at)
        if fields is not None:
            self.taken.append(Taken(seq - self._base, at, kind, *fields))

    def on_frame(self, data: bytes) -> tuple[list[tuple[bool, int]], list[Taken]]:
        self.events, self.taken = [], []
        self._base = int.from_bytes(data[52:60], "big")
        self.t2t.on_frame(data, 0, False)
        return self.events, self.taken

    @property
    def mold_next(self) -> int:
        return self.t2t.mold_next


def next_header(rng: random.Random, expected: int, n: int) -> tuple[int, int]:
    """(sequence, count) for a packet of n messages: mostly in order, sometimes behind, ahead,
    a heartbeat, or with a count below the messages it holds."""
    seq = expected
    roll = rng.random()
    if roll < 0.15:
        seq = max(1, expected - rng.randrange(1, n + 3))
    elif roll < 0.25:
        seq = expected + rng.randrange(1, 100)
    count = n
    roll = rng.random()
    if roll < 0.06:
        count = 0
    elif roll < 0.16:
        count = rng.randrange(1, n + 1)
    return seq, count
