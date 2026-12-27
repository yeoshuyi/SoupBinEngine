"""cocotb tests for t2t_rule_tbl: random host writes, reads and swaps against a two-bank Python
model, with the hit's row and every entry's masks checked, and the row read with no clock edge."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, Timer
from cocotb.utils import get_sim_time

from tb.runner import run

ROWS, WORDS = 64, 8


class Model:
    def __init__(self) -> None:
        self.banks = [[[0] * WORDS for _ in range(ROWS)] for _ in range(2)]
        self.live = 0

    def row(self, index: int) -> int:
        return sum(w << 32 * i for i, w in enumerate(self.banks[self.live][index]))

    def masks(self) -> int:
        """Every live entry's side mask over its type mask, 7 bits each."""
        return sum(
            (w[0] & 0x1F | (w[0] >> 8 & 3) << 5) << 7 * i
            for i, w in enumerate(self.banks[self.live])
        )


def check_hot(dut: Any, model: Model, index: int) -> None:
    assert int(dut.live.value) == model.live
    assert int(dut.rule_row.value) == model.row(index), f"row {index}, bank {model.live}"
    assert int(dut.masks.value) == model.masks(), f"masks, bank {model.live}"


async def reset(dut: Any) -> None:
    await FallingEdge(dut.clk)
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0


async def start(dut: Any) -> None:
    Clock(dut.clk, 6.2, unit="ns").start()
    for name in ("h_wr", "h_row", "h_word", "h_wdata", "h_rd", "h_rd_live", "swap", "hit_idx"):
        getattr(dut, name).value = 0
    await reset(dut)


async def fill(dut: Any, model: Model, rng: random.Random) -> None:
    """Write every word of both banks, ending on the bank that was live."""
    for _ in range(2):
        for row in range(ROWS):
            for at in range(WORDS):
                value = rng.getrandbits(32)
                dut.h_wr.value, dut.h_row.value, dut.h_word.value = 1, row, at
                dut.h_wdata.value = value
                model.banks[1 - model.live][row][at] = value
                await FallingEdge(dut.clk)
        dut.h_wr.value, dut.swap.value = 0, 1
        await FallingEdge(dut.clk)
        dut.swap.value = 0
        model.live ^= 1


@cocotb.test()
async def random_traffic_matches_the_model(dut: Any) -> None:
    await start(dut)
    model, rng = Model(), random.Random(1)
    await fill(dut, model, rng)
    read: int | None = None  # what h_rdata holds
    for cycle in range(6000):
        if cycle % 2000 == 1999:  # rst keeps the banks and returns to bank 0
            dut.h_wr.value = dut.h_rd.value = dut.swap.value = 0
            await reset(dut)
            model.live = 0
        write, fetch = rng.random() < 0.5, rng.random() < 0.4
        swap, from_live = rng.random() < 0.05, rng.randrange(2)
        # few enough rows that a write, a read and the hit often meet
        row, hit = (rng.choice((0, 1, 62, 63, rng.randrange(ROWS))) for _ in range(2))
        at, value = rng.choice((0, 0, rng.randrange(WORDS))), rng.getrandbits(32)
        dut.h_wr.value, dut.h_rd.value, dut.h_rd_live.value = write, fetch, from_live
        dut.h_row.value, dut.h_word.value, dut.h_wdata.value = row, at, value
        dut.swap.value, dut.hit_idx.value = swap, hit
        await ReadOnly()
        check_hot(dut, model, hit)
        if fetch:
            read = model.banks[model.live if from_live else 1 - model.live][row][at]
        if write:
            model.banks[1 - model.live][row][at] = value
        if swap:
            model.live ^= 1
        await FallingEdge(dut.clk)
        if read is not None:
            assert int(dut.h_rdata.value) == read


@cocotb.test()
async def the_row_is_read_in_the_hit_cycle(dut: Any) -> None:
    await start(dut)
    model, rng = Model(), random.Random(2)
    await fill(dut, model, rng)
    for _ in range(2):
        for first in range(0, ROWS, 4):
            await FallingEdge(dut.clk)
            began = get_sim_time("ps")
            for index in range(first, first + 4):
                dut.hit_idx.value = index
                await Timer(500, unit="ps")
                check_hot(dut, model, index)
            assert get_sim_time("ps") - began < 3100, "a clock edge passed"
        await FallingEdge(dut.clk)
        dut.swap.value = 1
        await FallingEdge(dut.clk)
        dut.swap.value = 0
        model.live ^= 1


def test_t2t_rule_tbl() -> None:
    run("t2t_rule_tbl", __file__)
