"""cocotb tests for mold_seq_check: every packet header gets the event the Python model gives,
two cycles later, and a session entry changes only by its frame's good verdict."""

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge

from tb.lib.mold_rx import (
    END_OF_SESSION,
    EV_DUP,
    EV_END,
    EV_GAP,
    EV_LATE,
    EV_NEW,
    EV_OVERLAP,
    EV_UNKNOWN,
    Event,
    Tracker,
)
from tb.runner import run

NAMES = [f"SESS{i:06d}".encode() for i in range(6)]


async def setup(dut: Any) -> None:
    Clock(dut.clk, 6206, unit="ps").start()
    for name in ("hdr_valid", "busy", "end_valid", "end_ok", "h_wr", "h_idx", "h_rd_idx"):
        getattr(dut, name).value = 0
    for name in ("session", "seq_num", "count", "h_name", "h_expected", "h_valid", "h_learn"):
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0


async def write(dut: Any, model: Tracker, idx: int, name: bytes, exp: int, valid: bool,
                learn: bool) -> None:  # fmt: skip
    dut.h_wr.value, dut.h_idx.value = 1, idx
    dut.h_name.value = int.from_bytes(name, "big")
    dut.h_expected.value, dut.h_valid.value, dut.h_learn.value = exp, valid, learn
    await FallingEdge(dut.clk)
    dut.h_wr.value = 0
    model.write(idx, name, exp, valid, learn)


def event(dut: Any) -> Event:
    ev = int(dut.ev.value)
    gap = ev == EV_GAP
    return Event(
        ev,
        0 if ev == EV_UNKNOWN else int(dut.ev_sess.value),
        int(dut.ev_seq.value),
        int(dut.ev_count.value),
        int(dut.ev_skip.value),
        int(dut.ev_gap_first.value) if gap else 0,
        int(dut.ev_gap_count.value) if gap else 0,
    )


def pick(rng: random.Random, model: Tracker, name: bytes) -> tuple[int, int]:
    """A (sequence, count) that exercises every rule against the session's state."""
    entry = next((e for e in model.entries if e.valid and e.name == name), None)
    exp = entry.expected if entry else rng.randrange(1, 1000)
    count = rng.choice([0, 1, 1, 2, 3, 5, 40])
    roll = rng.random()
    if roll < 0.03:
        return rng.randrange(1, 1 << 64), END_OF_SESSION
    if roll < 0.45:
        return exp, count  # in order
    if roll < 0.6:
        return exp + rng.randrange(1, 6), count  # a gap
    if roll < 0.75 and entry is not None and entry.gap is not None:
        first, end = entry.gap
        return rng.randrange(first, end), rng.randrange(1, 4)  # the hole, late
    if roll < 0.87:
        return max(1, exp - rng.randrange(1, 8)), count  # a duplicate or an overlap
    return max(1, exp - rng.randrange(1, 3)), rng.randrange(3, 9)  # an overlap


@cocotb.test()
async def events_match_the_model(dut: Any) -> None:
    rng = random.Random(54)
    size = int(dut.S.value)
    model = Tracker(size)
    await setup(dut)
    for i in range(size):
        await write(dut, model, i, NAMES[i], rng.randrange(1, 100), True, rng.random() < 0.5)
    seen: dict[int, int] = {}
    for n in range(3000):
        name = rng.choice(NAMES[: size + 1])  # one name no entry holds
        seq, count = pick(rng, model, name)
        dut.hdr_valid.value = 1
        dut.session.value, dut.seq_num.value, dut.count.value = (
            int.from_bytes(name, "big"),
            seq,
            count,
        )
        want = model.header(name, seq, count)
        await FallingEdge(dut.clk)
        dut.hdr_valid.value = 0
        verdict_at = rng.choice([0, 0, 1, 2, 3])  # cycles after the header, while in flight
        ok = rng.random() < 0.9
        for c in range(4):
            if c == verdict_at:
                dut.end_valid.value, dut.end_ok.value = 1, ok
            if c == 1:
                assert int(dut.ev_valid.value) == 1, n
                assert event(dut) == want, (n, name, seq, count)
            else:
                assert int(dut.ev_valid.value) == 0, (n, c)
            await FallingEdge(dut.clk)
            dut.end_valid.value = 0
        await FallingEdge(dut.clk)  # the verdict applies before the next frame's header
        model.verdict(ok)
        seen[want.ev] = seen.get(want.ev, 0) + 1
        if rng.random() < 0.02:  # the host resets an entry between frames
            i = rng.randrange(size)
            await write(dut, model, i, NAMES[i], rng.randrange(1, 100), True, rng.random() < 0.5)
        if n % 50 == 0:
            for i in range(size):
                dut.h_rd_idx.value = i
                await FallingEdge(dut.clk)
                assert int(dut.h_rd_expected.value) == model.entries[i].expected, (n, i)
                assert int(dut.h_rd_learn.value) == model.entries[i].learn, (n, i)
    for ev in (EV_NEW, EV_GAP, EV_DUP, EV_OVERLAP, EV_LATE, EV_UNKNOWN):
        assert seen.get(ev, 0) >= 30, seen
    assert seen.get(EV_END, 0) >= 20, seen


@cocotb.test()
async def a_verdict_waits_while_a_header_is_in_flight(dut: Any) -> None:
    """A good verdict that comes before its header's event, while busy, still moves the entry."""
    model = Tracker(int(dut.S.value))
    await setup(dut)
    await write(dut, model, 0, NAMES[0], 10, True, False)
    dut.busy.value = 1
    dut.end_valid.value, dut.end_ok.value = 1, 1  # the frame ended inside the header's read
    await FallingEdge(dut.clk)
    dut.end_valid.value = 0
    await ClockCycles(dut.clk, 3, rising=False)
    dut.busy.value = 0
    dut.hdr_valid.value = 1
    dut.session.value, dut.seq_num.value, dut.count.value = int.from_bytes(NAMES[0], "big"), 10, 4
    await FallingEdge(dut.clk)
    dut.hdr_valid.value = 0
    await ClockCycles(dut.clk, 4, rising=False)
    dut.h_rd_idx.value = 0
    await FallingEdge(dut.clk)
    assert int(dut.h_rd_expected.value) == 14


@cocotb.test()
async def a_host_write_always_wins_over_a_header_in_flight(dut: Any) -> None:
    """Whatever cycle the host writes an entry in, around a header for it and its good verdict,
    the entry reads back as written: the header's change is dropped, and a header compared with
    the entry's old name never moves it."""
    for rename in (False, True):
        for offset in range(-1, 6):  # cycles from hdr_valid
            model = Tracker(int(dut.S.value))
            await setup(dut)
            await write(dut, model, 0, NAMES[0], 10, True, False)
            for c in range(-1, 8):
                if c == offset:
                    dut.h_wr.value, dut.h_idx.value, dut.h_valid.value = 1, 0, 1
                    dut.h_name.value = int.from_bytes(NAMES[1 if rename else 0], "big")
                    dut.h_expected.value = 100
                if c == 0:
                    dut.hdr_valid.value = 1
                    dut.session.value = int.from_bytes(NAMES[0], "big")
                    dut.seq_num.value, dut.count.value = 10, 4
                if c == 2:
                    dut.end_valid.value, dut.end_ok.value = 1, 1
                await FallingEdge(dut.clk)
                dut.h_wr.value = dut.hdr_valid.value = dut.end_valid.value = 0
            dut.h_rd_idx.value = 0
            await FallingEdge(dut.clk)
            assert int(dut.h_rd_expected.value) == 100, (rename, offset)


@pytest.mark.parametrize("s", [4, 1])
def test_mold_seq_check(s: int) -> None:
    run("mold_seq_check", __file__, {"S": s}, tag=f"s{s}")
