"""cocotb tests for byte_tap_msg: one record per message once all of its fields have arrived.

The harness (byte_tap_msg_itchlike.sv) has the offset sets of test_byte_tap. Frames arrive as
blocks with gaps and carry up to three messages; each message's reference comes at a random time
once its frame has begun, with a random set, a length that may cut fields off, and a tag. The tap
model (tb/lib/taps.py) gives each field's cycle: the record comes in the cycle of the last one
(no sooner than 2 cycles after the reference), carries the fields that fit with their values,
and says if one was missed. A reference or a flush before that drops the message.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from tb.lib.taps import outcome
from tb.runner import run

WIDTHS = (1, 4, 8, 2)
OFFS = ((0, 1, 5, -1), (0, -1, 1, 9), (0, 3, -1, 13))


@dataclass(frozen=True)
class Record:
    cycle: int
    tag: int
    present: int
    values: tuple[int | None, ...]  # per present field; None where missed
    missed: bool


async def watch(dut: Any, got: list[Record], drops: list[int]) -> None:
    n = 0
    while True:
        await RisingEdge(dut.clk)
        n += 1
        if int(dut.dropped.value):  # before the edge: it depends on that cycle's inputs
            drops.append(n)
        await Timer(1, unit="ns")
        if int(dut.m_valid.value):
            present, value = int(dut.m_present.value), int(dut.m_value.value)
            values = tuple(value >> (64 * f) & (2**64 - 1) for f in range(4) if present >> f & 1)
            missed = bool(int(dut.m_missed.value))
            got.append(Record(n, int(dut.m_tag.value), present, values, missed))


def expect(
    blocks: list[tuple[int, int]],
    frame: bytes,
    pos: int,
    length: int,
    sel: int,
    when: int,
    tag: int,
) -> Record:
    present, cycle, missed = 0, when + 2, False
    values: list[int | None] = []
    for f in range(4):
        off = OFFS[sel][f] if sel < 3 else -1
        if off < 0 or off + WIDTHS[f] > length:
            continue
        kind, at = outcome(blocks, pos + off, WIDTHS[f], when)
        present |= 1 << f
        cycle = max(cycle, at)
        missed |= kind == "missed"
        raw = frame[pos + off : pos + off + WIDTHS[f]]
        values.append(int.from_bytes(raw, "big") if kind == "valid" else None)
    return Record(cycle, tag, present, tuple(values), missed)


def same(got: Record, want: Record) -> bool:
    values = all(w is None or g == w for g, w in zip(got.values, want.values, strict=True))
    return (got.cycle, got.tag, got.present, got.missed) == (
        want.cycle,
        want.tag,
        want.present,
        want.missed,
    ) and values


@cocotb.test()
async def one_record_per_message_when_its_last_field_arrives(dut: Any) -> None:
    rng = random.Random(39)
    Clock(dut.clk, 6206, unit="ps").start()
    dut.rst.value = 1
    dut.blk_valid.value = dut.ref_valid.value = dut.flush.value = 0
    dut.blk_idx.value = dut.ref_pos.value = dut.ref_len.value = dut.sel.value = 0
    dut.ref_tag.value = 0
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    got: list[Record] = []
    drops: list[int] = []
    cocotb.start_soon(watch(dut, got, drops))
    cycle = 0
    history: list[tuple[int, int]] = []
    want: list[Record] = []
    want_drops: list[int] = []
    pending: Record | None = None  # the message waiting, across frames
    for _ in range(300):
        frame = rng.randbytes(rng.randrange(30, 150))
        blocks = [(frame[k : k + 8].ljust(8, b"\0"), k) for k in range(0, len(frame), 8)]
        schedule: list[tuple[bytes, int] | None] = []
        for blk in blocks:
            schedule += [None] * rng.choice([0, 0, 0, 1, 2])
            schedule.append(blk)
        schedule += [None] * 6
        start = cycle
        arrivals = [start + i for i, s in enumerate(schedule) if s is not None]
        everything = history + list(zip(arrivals, (b[1] for b in blocks), strict=True))
        events: dict[int, tuple[int, int, int, int] | None] = {}  # cycle -> ref, or None: flush
        for pos in sorted(rng.sample(range(0, len(frame) - 8), rng.randrange(1, 4))):
            first = next(a for a, (_, i) in zip(arrivals, blocks, strict=True) if i + 8 > pos)
            when = max(arrivals[0], first + rng.choice([-1, 0, 0, 0, 1, 3]))
            while when in events:
                when += 1
            length = min(rng.choice([rng.randrange(1, 30), 30, 40]), len(frame) - pos)
            events[when] = (pos, length, rng.randrange(4), rng.randrange(256))
        if rng.random() < 0.2:
            when = rng.randrange(start, start + len(schedule))
            events.setdefault(when, None)
        for when in sorted(events):
            ev = events[when]
            if pending is not None:
                if pending.cycle <= when:
                    want.append(pending)
                else:
                    want_drops.append(when + 1)
                pending = None
            if ev is not None:
                pos, length, sel, tag = ev
                pending = expect(everything, frame, pos, length, sel, when, tag)
        history = everything
        for i, item in enumerate(schedule):
            dut.blk_valid.value = int(item is not None)
            if item is not None:
                dut.blk.value = int.from_bytes(item[0], "little")
                dut.blk_idx.value = item[1]
            here = start + i in events
            ev = events.get(start + i)
            dut.ref_valid.value = int(ev is not None)
            dut.flush.value = int(here and ev is None)
            if ev is not None:
                dut.ref_pos.value, dut.ref_len.value, dut.sel.value, dut.ref_tag.value = ev
            await FallingEdge(dut.clk)
            cycle += 1
        dut.blk_valid.value = dut.ref_valid.value = dut.flush.value = 0
    if pending is not None:
        want.append(pending)
    for _ in range(4):
        await FallingEdge(dut.clk)
    bad = next((i for i, (g, w) in enumerate(zip(got, want, strict=False)) if not same(g, w)), None)
    assert bad is None and len(got) == len(want), (
        bad,
        got[bad : bad + 2] if bad is not None else len(got),
        want[bad : bad + 2] if bad is not None else len(want),
    )
    assert drops == want_drops, (drops[:5], want_drops[:5])
    assert len(want) > 400 and want_drops and any(w.missed for w in want)
    assert any(w.present == 0 for w in want)


def test_byte_tap_msg() -> None:
    harness = Path(__file__).with_name("byte_tap_msg_itchlike.sv")
    run("byte_tap_msg_itchlike", __file__, extra_sources=[harness])
