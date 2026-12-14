"""cocotb tests for cdc_cmd: commands one at a time across unrelated clocks, results back.

The source sends random commands at random times, some while busy (those must be dropped and
counted). The destination answers each with a function of it, at once or a few cycles later.
Every accepted command must arrive once, in order, and src_result must hold its own answer once
src_busy falls. Both clock ratios are tried: source slower and source faster.
"""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer

from tb.runner import run

W = 20


def answer(cmd: int) -> int:
    return (cmd * 2654435761 + 7) & ((1 << 16) - 1)


async def _run(dut: Any, src_ps: int, dst_ps: int, seed: int) -> None:
    rng = random.Random(seed)
    Clock(dut.src_clk, src_ps, unit="ps").start()
    Clock(dut.dst_clk, dst_ps, unit="ps").start()
    dut.src_go.value = 0
    dut.src_cmd.value = 0
    dut.dst_result.value = 0
    dut.dst_done.value = 0
    dut.src_rst.value = dut.dst_rst.value = 1
    await ClockCycles(dut.src_clk, 4)
    await ClockCycles(dut.dst_clk, 4)
    dut.src_rst.value = dut.dst_rst.value = 0
    arrived: list[int] = []

    async def destination() -> None:
        while True:
            await FallingEdge(dut.dst_clk)
            dut.dst_done.value = 0
            dut.dst_result.value = rng.getrandbits(16)  # only the answer with dst_done counts
            if int(dut.dst_valid.value):
                cmd = int(dut.dst_cmd.value)
                arrived.append(cmd)
                for _ in range(rng.choice([0, 0, 1, 3])):
                    await FallingEdge(dut.dst_clk)
                    assert int(dut.dst_cmd.value) == cmd, "dst_cmd holds"
                dut.dst_done.value = 1
                dut.dst_result.value = answer(cmd)

    cocotb.start_soon(destination())
    sent: list[int] = []
    lost = 0
    for _ in range(300):
        await FallingEdge(dut.src_clk)
        cmd = rng.getrandbits(W)
        dut.src_cmd.value = cmd
        dut.src_go.value = 1
        await Timer(1, unit="ps")
        busy = int(dut.src_busy.value)
        await FallingEdge(dut.src_clk)
        dut.src_go.value = 0
        if busy:
            lost += 1
            continue
        sent.append(cmd)
        # Sometimes go again at once, while busy (the bus still held): dropped and counted.
        while rng.random() < 0.3:
            dut.src_go.value = 1
            await FallingEdge(dut.src_clk)
            dut.src_go.value = 0
            lost += 1
        for _ in range(100):
            if not int(dut.src_busy.value):
                break
            await RisingEdge(dut.src_clk)
            await Timer(1, unit="ps")
        else:
            raise AssertionError("busy never fell")
        assert int(dut.src_result.value) == answer(cmd), "the command's own answer"
        await ClockCycles(dut.src_clk, rng.choice([0, 0, 1, 3]))
    await ClockCycles(dut.dst_clk, 10)
    assert arrived == sent, "each accepted command once, in order"
    assert int(dut.src_lost.value) == lost


@cocotb.test()
async def slow_source(dut: Any) -> None:
    await _run(dut, 10000, 6206, 1)


@cocotb.test()
async def fast_source(dut: Any) -> None:
    await _run(dut, 4000, 6206, 2)


def test_cdc_cmd() -> None:
    run("cdc_cmd", __file__, {"W": W, "RW": 16})
