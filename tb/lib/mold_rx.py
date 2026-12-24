"""Model of the MoldUDP64 sequence check (rtl/l4_proto/mold_seq_check.sv): one event per packet
header, and the change to its session entry that a good frame verdict makes."""

from __future__ import annotations

from dataclasses import dataclass, field

EV_NEW, EV_GAP, EV_DUP, EV_OVERLAP, EV_LATE, EV_END, EV_UNKNOWN = range(7)
END_OF_SESSION = 0xFFFF
MASK = (1 << 64) - 1


@dataclass
class Entry:
    name: bytes = b"\0" * 10
    expected: int = 0
    valid: bool = False
    learn: bool = False
    gap: tuple[int, int] | None = None  # [first, end) of the last gap


@dataclass(frozen=True)
class Event:
    ev: int
    sess: int  # 0 for an unknown session
    seq: int
    count: int
    skip: int = 0
    gap_first: int = 0
    gap_count: int = 0


@dataclass
class Tracker:
    size: int
    entries: list[Entry] = field(default_factory=list)
    pending: tuple[int, int, int, int, int] | None = None  # ev, sess, next, seq, expected

    def __post_init__(self) -> None:
        self.entries = [Entry() for _ in range(self.size)]

    def write(self, idx: int, name: bytes, expected: int, valid: bool, learn: bool) -> None:
        self.entries[idx] = Entry(name, expected, valid, learn)
        if self.pending is not None and self.pending[1] == idx:
            self.pending = None

    def header(self, session: bytes, seq: int, count: int) -> Event:
        hits = [i for i, e in enumerate(self.entries) if e.valid and e.name == session]
        nxt = (seq + (0 if count == END_OF_SESSION else count)) & MASK
        self.pending = None
        if not hits:
            return Event(EV_UNKNOWN, 0, seq, count)
        i = hits[0]
        e = self.entries[i]
        late = e.gap is not None and count != 0 and seq < e.gap[1] and nxt > e.gap[0]
        if count == END_OF_SESSION:
            return Event(EV_END, i, seq, count)
        if e.learn or seq == e.expected:
            ev = Event(EV_NEW, i, seq, count)
        elif seq > e.expected:
            ev = Event(EV_GAP, i, seq, count, 0, e.expected, seq - e.expected)
        elif late:
            return Event(EV_LATE, i, seq, count)
        elif nxt <= e.expected:
            return Event(EV_DUP, i, seq, count)
        else:
            ev = Event(EV_OVERLAP, i, seq, count, e.expected - seq)
        self.pending = (ev.ev, i, nxt, seq, e.expected)
        return ev

    def verdict(self, ok: bool) -> None:
        if self.pending is not None and ok:
            ev, i, nxt, seq, expected = self.pending
            e = self.entries[i]
            e.expected, e.learn = nxt, False
            if ev == EV_GAP:
                e.gap = (expected, seq)
        self.pending = None
