"""cocotb tests for ram_sdp: one clock, reads back what was written, at the stated latency."""

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from tb.runner import run

DEPTH = 64
W = 40


def latency_of(dut: Any) -> int:
    return 1 + int(dut.OUT_REG.value)


@cocotb.test()
async def reads_what_was_written_at_its_latency(dut: Any) -> None:
    rng = random.Random(1)
    Clock(dut.clk, 6, unit="ns").start()
    dut.wr_en.value = dut.rd_en.value = 0
    model: dict[int, int] = {}
    for _ in range(300):
        await FallingEdge(dut.clk)
        addr, value = rng.randrange(DEPTH), rng.getrandbits(W)
        dut.wr_en.value, dut.wr_addr.value, dut.wr_data.value = 1, addr, value
        model[addr] = value
    await FallingEdge(dut.clk)
    dut.wr_en.value = 0
    for addr, value in model.items():
        dut.rd_en.value, dut.rd_addr.value = 1, addr
        await FallingEdge(dut.clk)
        dut.rd_en.value = 0
        await ClockCycles(dut.clk, latency_of(dut) - 1, rising=False)
        assert int(dut.rd_data.value) == value, (
            f"address {addr}, {latency_of(dut)} cycles after rd_en"
        )


@cocotb.test()
async def a_read_every_cycle_streams_one_word_per_cycle(dut: Any) -> None:
    """Back-to-back reads: the word for address n comes out `latency` cycles after it is asked."""
    Clock(dut.clk, 6, unit="ns").start()
    await FallingEdge(dut.clk)
    for a in range(DEPTH):
        dut.wr_en.value, dut.wr_addr.value, dut.wr_data.value = 1, a, a * 3 + 1
        await FallingEdge(dut.clk)
    dut.wr_en.value = 0
    seen: list[int] = []
    for a in range(DEPTH + latency_of(dut)):
        dut.rd_en.value, dut.rd_addr.value = int(a < DEPTH), a % DEPTH
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
        if a >= latency_of(dut) - 1:
            seen.append(int(dut.rd_data.value))
    assert seen[:DEPTH] == [a * 3 + 1 for a in range(DEPTH)]


@cocotb.test()
async def a_read_in_the_cycle_of_its_write_gives_the_old_word(dut: Any) -> None:
    Clock(dut.clk, 6, unit="ns").start()
    await FallingEdge(dut.clk)
    dut.wr_en.value, dut.wr_addr.value, dut.wr_data.value = 1, 5, 111
    await FallingEdge(dut.clk)
    dut.wr_data.value = 222
    dut.rd_en.value, dut.rd_addr.value = 1, 5
    await FallingEdge(dut.clk)
    dut.wr_en.value = dut.rd_en.value = 0
    await ClockCycles(dut.clk, latency_of(dut) - 1, rising=False)
    assert int(dut.rd_data.value) == 111


@pytest.mark.parametrize("out_reg", [0, 1])
@pytest.mark.parametrize("style", ["block", "ultra", "distributed"])
def test_ram_sdp(style: str, out_reg: int) -> None:
    params = {"W": W, "DEPTH": DEPTH, "STYLE": f'"{style}"', "OUT_REG": out_reg}
    run("ram_sdp", __file__, params, tag=f"{style}{out_reg}")
