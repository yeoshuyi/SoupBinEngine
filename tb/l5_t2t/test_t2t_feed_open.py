"""cocotb tests for t2t_feed_open: a frame is open from block 6 of the early view until 4 cycles
after the aligned stream's last beat, and back-to-back frames still leave a free cycle."""

from __future__ import annotations

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly

from tb.runner import run

OPEN_BLK, CLOSE_AFTER = 6, 4


async def start(dut: Any) -> None:
    Clock(dut.clk, 6, unit="ns").start()
    dut.early_valid.value = dut.early_blk.value = dut.rx_tvalid.value = dut.rx_tlast.value = 0
    dut.rst.value = 1
    for _ in range(3):
        await FallingEdge(dut.clk)
    dut.rst.value = 0


async def play(dut: Any, cycles: list[tuple[int | None, bool]]) -> list[bool]:
    """Each cycle's early block number (None for none) and whether the aligned stream ends; the
    value of open in each cycle."""
    seen = []
    for blk, last in cycles:
        await FallingEdge(dut.clk)
        dut.early_valid.value = int(blk is not None)
        dut.early_blk.value = blk or 0
        dut.rx_tvalid.value = dut.rx_tlast.value = int(last)
        await ReadOnly()
        seen.append(bool(int(dut.open.value)))
    return seen


def frame(blocks: int, tlast_after: int = 1) -> list[tuple[int | None, bool]]:
    """A frame of `blocks` early blocks whose aligned last beat comes tlast_after cycles after."""
    out: list[tuple[int | None, bool]] = [(b, False) for b in range(blocks)]
    out += [(None, False)] * tlast_after
    out[blocks - 1 + tlast_after] = (None, True)
    return out


IDLE: list[tuple[int | None, bool]] = [(None, False)] * 10


@cocotb.test()
async def open_from_block_6_until_4_cycles_after_the_last_beat(dut: Any) -> None:
    await start(dut)
    for tlast_after in (1, 2):
        cycles = frame(12, tlast_after)
        tlast = len(cycles) - 1
        seen = await play(dut, cycles + IDLE)
        want = [OPEN_BLK <= i < tlast + CLOSE_AFTER for i in range(len(seen))]
        assert seen == want


@cocotb.test()
async def a_frame_too_short_to_use_a_table_never_opens(dut: Any) -> None:
    await start(dut)
    assert not any(await play(dut, frame(OPEN_BLK) + IDLE))


@cocotb.test()
async def back_to_back_frames_leave_a_free_cycle(dut: Any) -> None:
    """The closest the MAC gives them: the next block 0 in the cycle after the terminate block's,
    the last beat up to 2 cycles after it."""
    await start(dut)
    for tlast_after in (1, 2):
        cycles: list[tuple[int | None, bool]] = []
        for _ in range(3):
            cycles += [(b, False) for b in range(9)]
        # the last beat of each frame falls in the next one's first cycles
        for i in (9, 18, 27):
            at = i - 1 + tlast_after
            cycles += [(None, False)] * (at + 1 - len(cycles))
            cycles[at] = (cycles[at][0], True)
        seen = await play(dut, cycles + IDLE)
        for boundary in (9, 18):
            assert False in seen[boundary : boundary + OPEN_BLK + 1], (tlast_after, seen)


def test_t2t_feed_open() -> None:
    run("t2t_feed_open", __file__)
