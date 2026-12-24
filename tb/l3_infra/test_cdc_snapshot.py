"""cocotb tests for cdc_snapshot: q only ever shows whole values d had, in order, and keeps up."""

from __future__ import annotations

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer, ValueChange
from cocotb.utils import get_sim_time

from tb.runner import run

W = 40
STAGES = 2


async def hold_is_still_when_taken(dut: Any, dst_period: int, taken: list[int]) -> None:
    """Every capture of hold into snap comes at least STAGES - 1 destination periods after hold
    last changed: what lets the bits arrive with skew and still be taken together."""
    changed = 0.0

    async def watch_hold() -> None:
        nonlocal changed
        while True:
            await ValueChange(dut.hold)
            changed = get_sim_time("ns")

    cocotb.start_soon(watch_hold())
    while True:
        await ValueChange(dut.snap)
        quiet = get_sim_time("ns") - changed
        assert quiet >= (STAGES - 1) * dst_period, f"hold changed {quiet} ns before it was taken"
        taken.append(int(dut.snap.value))


async def count(dut: Any, step: int, seen: list[int], cycles: int) -> None:
    """d counts up by `step` a cycle (a byte counter at line rate), every value it takes kept."""
    value = 0
    for _ in range(cycles):
        await RisingEdge(dut.src_clk)
        value = (value + step) % (1 << W)
        dut.d.value = value
        seen.append(value)


async def check(dut: Any, src_period: int, dst_period: int) -> None:
    Clock(dut.src_clk, src_period, unit="ns").start()
    await Timer(1.7, unit="ns")  # unrelated phases
    Clock(dut.dst_clk, dst_period, unit="ns").start()
    dut.d.value = 0
    taken: list[int] = []
    cocotb.start_soon(hold_is_still_when_taken(dut, dst_period, taken))
    await ClockCycles(dut.src_clk, 3)
    # a step that changes most bits at once, so a torn sample would show
    seen: list[int] = [0]
    counter = cocotb.start_soon(count(dut, 0x0F0F0F0F1, seen, 2000))
    shown: list[int] = []
    slow = max(src_period, dst_period)
    lag = 0
    for _ in range(int(2000 * src_period / dst_period) - 20):
        await FallingEdge(dut.dst_clk)
        q = int(dut.q.value)
        if not shown or q != shown[-1]:
            assert q in seen, f"{q:#x} is not a value d had"
            if shown:
                assert seen.index(q) > seen.index(shown[-1]), "snapshots come in order"
            shown.append(q)
        lag = max(lag, (len(seen) - 1 - seen.index(q)) * src_period)
    await counter
    assert len(shown) > 50, "it keeps taking snapshots"
    assert lag <= (2 * 2 + 4) * slow + 2 * src_period, f"lag {lag} ns"
    await ClockCycles(dut.dst_clk, 20)
    assert int(dut.q.value) == seen[-1], "and settles on the last value"
    assert len(taken) >= len(shown) - 1
    dut.d.value = 0  # a cleared counter: the next snapshot carries it
    await ClockCycles(dut.dst_clk, 20)
    assert int(dut.q.value) == 0


@cocotb.test()
async def a_fast_source_into_a_slow_destination(dut: Any) -> None:
    await check(dut, src_period=6, dst_period=10)  # 161 MHz line into the 100 MHz host clock


@cocotb.test()
async def a_slow_source_into_a_fast_destination(dut: Any) -> None:
    await check(dut, src_period=6, dst_period=4)  # into the 250 MHz PCIe clock


def test_cdc_snapshot() -> None:
    run("cdc_snapshot", __file__, {"W": W, "STAGES": STAGES})
