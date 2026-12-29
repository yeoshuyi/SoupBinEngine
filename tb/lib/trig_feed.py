"""Feed frames for the trigger front end's testbenches, and what the card model does with them
(sw/hal/mock_t2t.py): its own MoldUDP64 rules, message list and tapped fields."""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from sw.flow.packet import ACK, FIN, PSH, RST, Segment, build_segment
from sw.hal.mock_t2t import (
    CONFIRMED_DELAY,
    FCS,
    FIRE_DELAY,
    GO_DELAY,
    VERDICT_DELAY,
    MockT2t,
    beat,
    busy_end,
    poison_at,
    tap_fields,
)
from sw.hal.t2t import (
    HEADER_BYTES,
    TAPS,
    CamEntry,
    LogRecord,
    Reason,
    Rule,
    T2t,
    Table,
    header_words,
    pack_bytes,
    word,
)
from sw.pktio import udp
from sw.pktio.profile import Profile
from sw.proto import soupbintcp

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


def trigger_message(
    kind: str, book: int, price: int = 500, length: int = 0, *, side: str = "B"
) -> bytes:
    """A feed message of its type's usual length (or `length`), for `book`."""
    out = bytearray(length or LENGTHS[kind])
    out[0] = ord(kind)

    def put(at: int, value: int, size: int) -> None:
        if at + size <= len(out):
            out[at : at + size] = value.to_bytes(size, "big")

    if kind == "O":
        put(5, book, 4)
        return bytes(out)
    tap = TAPS[ord(kind)]
    put(tap.order_book_id, book, 4)
    out[tap.side] = ord(side)
    if tap.quantity is not None:
        put(tap.quantity, 10, 8)
    if tap.price is not None:
        put(tap.price, price, 4)
    return bytes(out)


def deciding_byte(kind: int, at: int, confirmed: bool) -> int:
    """Frame offset of the last field needed to decide a tapped message."""
    tap = TAPS[kind]
    if not confirmed:
        return at + tap.order_book_id + 3
    last = at + tap.side
    for offset, size in ((tap.quantity, 8), (tap.price, 4)):
        if offset is not None:
            last = max(last, at + offset + size - 1)
    return last


def lane4_delay(at: int, last: int, *, pauses: Callable[[int], int] | None = None) -> int:
    """Extra cycles on lane 4, optionally counting RX gaps up to each block."""
    # Bytes 4..7 move to the next block. The first head comes from the early window.
    # Later heads register one cycle after the aligned type beat, itself two cycles behind
    # the early view (test_itch_trig_rx). Both the head and the field must be ready.
    field = beat(last + 4)
    aligned = beat(at) + 1
    # The head registers keep advancing even if the next block is delayed.
    head = 0 if at == 64 else aligned + 2 + (pauses(aligned) if pauses else 0)
    return max(field + (pauses(field) if pauses else 0), head) - beat(last)


@dataclass(frozen=True)
class Slice:
    confirmed: bool
    lane: int

    @property
    def mode(self) -> str:
        return "conf" if self.confirmed else "spec"

    def fire(self, kind: str, at: int) -> int:
        last = deciding_byte(ord(kind), at, self.confirmed)
        delay = lane4_delay(at, last) if self.lane == 4 else 0
        return beat(last) + (CONFIRMED_DELAY if self.confirmed else FIRE_DELAY) + delay


SLICES = tuple(Slice(mode, lane) for mode in (False, True) for lane in (0, 4))
# Four built flows. Entry i maps book 100+i to flow i. Buy side only, all types
# except on entry 2 (A only). Entry 3 has no credit, flow 4 isn't built.
ORDER_LENGTHS = (171, 0, 240, 171)
TYPE_MASKS = {100: 31, 101: 31, 102: 1, 103: 31, 104: 31}
MARGIN = 2


@dataclass(frozen=True)
class Case:
    """One quiet-line trial. The host fire strobe is relative to feed sof.
    For a gate trial, apply the gate to both requests. Restore credits after disarms.
    An order-port frame or a link fall is a separate trial with no feed.
    """

    data: bytes = b""
    bad: bool = False
    host_at: int | None = None
    entry: int = 2
    gate: Reason | None = None
    order_rx: bytes = b""
    link_down: bool = False


class DirectedImage:
    """Program the same tables and gates for the model and the RTL runs."""

    def __init__(self, t: T2t, part: Slice, order_frame: Callable[[int, int], bytes]) -> None:
        self.t = t
        for i, length in enumerate(ORDER_LENGTHS):
            if length:
                data = order_frame(i, length)
                t.write_row(Table.HEADERS, i, header_words(data[:HEADER_BYTES], length))
                t.write_row(Table.TEMPLATES, i, pack_bytes(data[HEADER_BYTES:], 48))
        for i, (book, mask) in enumerate(TYPE_MASKS.items()):
            t.write_row(Table.CAM, i, CamEntry(book, i, i).words())
            t.write_row(Table.RULES, i, Rule(type_mask=mask, side_mask=1).words())
            t.regs.write("flow_mode", int(part.confirmed), index=i)
        t.swap()
        self.arm()
        self.gate(None)

    def arm(self) -> None:
        for i in (0, 1, 2, 4):
            self.t.set_credit(i, 200)

    def gate(self, gate: Reason | None) -> None:
        t = self.t
        if gate == Reason.KILL:
            t.kill()
        else:
            t.unkill()
        t.regs.write(
            "ctrl", word("ctrl", arm_all=int(gate != Reason.DISARMED), deadline_margin=MARGIN)
        )
        # The previous commits are still outstanding. A zero burst has no tokens.
        t.regs.write(
            "limits",
            word("limits", max_outstanding=int(gate == Reason.OUTSTANDING), disarm_ports=1),
        )
        t.regs.write("bucket_period", 100_000 if gate == Reason.BUCKET else 0)
        t.regs.write("poison_period", 100_000 if gate == Reason.POISON_RATE else 0)
        # Allow the AXI kick to land before the first expiry.
        t.regs.write("hb_timeout", 16 if gate == Reason.WATCHDOG else 0)
        t.kick()

    def restore(self, case: Case, records: list[LogRecord]) -> None:
        if case.gate:
            self.gate(None)
        if any(
            r.reason
            in (
                Reason.MOLD_GAP,
                Reason.MOLD_DUPLICATE,
                Reason.DISARM_STATE,
                Reason.DISARM_LINK,
                Reason.DISARM_SESSION,
                Reason.WATCHDOG,
            )
            for r in records
        ):
            self.arm()


def _packed(msg: bytes, positions: list[int | None]) -> list[bytes]:
    """None means first. Untapped messages put each later type at its requested lane."""
    messages: list[bytes] = []
    at = 64
    for pos in positions:
        if pos is not None:
            # Keep the spacer at least five bytes long, even across a beat boundary.
            size = 5 + (pos - at - 7) % 8
            messages.append(b"T".ljust(size, b"\0"))
            at += size + 2
        messages.append(msg)
        at += len(msg) + 2
    return messages


def directed(part: Slice) -> Iterator[Case]:
    """In-order feed except for the explicit MoldUDP64 events. Start at sequence 1."""
    seq = 1

    def packet(messages: list[bytes], pad: int = 0, step: int = 0) -> bytes:
        nonlocal seq
        start = seq + step
        seq = max(seq, start + len(messages))
        return frame(payload(start, len(messages), messages) + bytes(pad))

    positions: list[int | None] = [None, *range(8)]
    for kind in "AECDP":
        good = trigger_message(kind, 100)
        miss = trigger_message(kind, 100, side="S")
        for pos in positions:
            yield Case(packet(_packed(good, [pos])))
            yield Case(packet(_packed(good, [pos])), bad=True)
            if not part.confirmed:
                yield Case(packet(_packed(miss, [pos])))
        if part.confirmed:
            yield Case(packet(_packed(miss, positions)))
        yield Case(packet(_packed(trigger_message(kind, 103), positions)))
        # Even the last trigger has to wait for the FCS on this packet.
        yield Case(packet(_packed(good, positions), pad=256))
        # A 240-byte host order already in flight covers first-message BUSY too.
        # Longer messages or later deciding fields leave room for only two.
        n = 2 if kind in "CP" or (kind == "E" and part.confirmed) else 3
        for i in range(0, len(positions), n):
            yield Case(packet(_packed(good, positions[i : i + n])), host_at=-1)

    # Choose the ingress length at each side of the FCS boundary. P also
    # exercises the lane-4 shift on the first speculative decision.
    for pos in (None, 0):
        messages = _packed(trigger_message("P", 100), [pos])
        fire = part.fire("P", 64 if pos is None else 72)
        limit = poison_at(fire, ORDER_LENGTHS[0]) - MARGIN - VERDICT_DELAY
        base = 62 + sum(len(m) + 2 for m in messages) + FCS
        for slack in range(-2, 3):
            yield Case(packet(messages, pad=8 * (limit + 1 - slack) - base))

    add = trigger_message("A", 100)
    decision = part.fire("A", 64) - GO_DELAY
    for slack in range(-1, 3):
        start = decision - busy_end(0, ORDER_LENGTHS[2], host=True) - slack
        yield Case(packet([add]), host_at=start)
    for after in (0, GO_DELAY, GO_DELAY + 3):
        yield Case(packet([add]), host_at=decision + after)

    for gate in (
        Reason.KILL,
        Reason.WATCHDOG,
        Reason.DISARMED,
        Reason.NOT_OWNED,
        Reason.BAD_TEMPLATE,
        Reason.OUTSTANDING,
        Reason.BUCKET,
        Reason.POISON_RATE,
    ):
        entry = {Reason.NOT_OWNED: 4, Reason.BAD_TEMPLATE: 1}.get(gate, 0)
        data = packet([trigger_message("A", 100 + entry)])
        yield Case(data, host_at=-8, entry=entry, gate=gate)

    untapped = b"T" + bytes(4)
    yield Case(packet([untapped]))
    yield Case(packet([trigger_message("A", 999)]))
    yield Case(packet([trigger_message("E", 102)]))
    yield Case(packet([untapped], step=2))
    yield Case(packet([untapped], step=-1))
    yield Case(packet([], step=2))
    for length in (9, 29):
        yield Case(packet([trigger_message("O", 100, length=length)]))
    yield Case(link_down=True)
    profile = Profile()
    for flags, body in (
        (RST, b""),
        (FIN | ACK, b""),
        (PSH | ACK, soupbintcp.encode("end_of_session")),
    ):
        segment = Segment(
            bytes(6),
            profile.card_mac,
            profile.exchange_ip,
            profile.card_ip,
            50000,
            40000,
            5000,
            0,
            flags,
            body,
        )
        yield Case(order_rx=build_segment(segment))
