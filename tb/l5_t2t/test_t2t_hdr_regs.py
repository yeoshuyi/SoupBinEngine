"""cocotb tests for t2t_hdr_regs: random host writes, reads and swaps against two banks in
Python, and the live outputs from the active one."""

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from sw.hal.t2t import HEADER_BYTES, ROW_WORDS, Table, header_words
from tb.runner import run

WORDS = ROW_WORDS[Table.HEADERS]
Bank = list[list[int]]


async def setup(dut: Any) -> int:
    Clock(dut.clk, 6.2, unit="ns").start()
    for name in ("h_wr", "h_row", "h_word", "h_wdata", "h_rd", "h_rd_live", "swap", "sel"):
        getattr(dut, name).value = 0
    dut.head_shadow.value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    return int(dut.F.value)


async def check_live(dut: Any, bank: Bank, sel: int) -> None:
    await FallingEdge(dut.clk)
    dut.sel.value = sel
    await ReadOnly()
    lens, ok, head = (int(s.value) for s in (dut.len, dut.header_ok, dut.head))
    for f, row in enumerate(bank):
        assert lens >> 32 * f & 0xFFFFFFFF == row[12], f"len of flow {f}"
        assert ok >> f & 1 == (row[12] > HEADER_BYTES), f"header_ok of flow {f}"
    want = sum(w << 32 * i for i, w in enumerate(bank[sel][:12]))
    assert head == want, f"head of flow {sel}"


def value(word: int, rng: random.Random) -> int:
    if word == 12:  # lengths around the header's own, and any word
        return rng.choice((0, HEADER_BYTES, HEADER_BYTES + 1, 240, rng.getrandbits(32)))
    return rng.getrandbits(32)


@cocotb.test()
async def random_writes_reads_and_swaps_match_two_banks(dut: Any) -> None:
    flows = await setup(dut)
    rng = random.Random(1)
    banks: list[Bank] = [[[0] * WORDS for _ in range(flows)] for _ in range(2)]
    active = 0
    for _ in range(3000):
        row, word = rng.randrange(flows), rng.randrange(WORDS)
        await FallingEdge(dut.clk)
        op = rng.choices(("write", "read", "swap"), (10, 5, 1))[0]
        dut.h_row.value, dut.h_word.value = row, word
        if op == "write":
            v = value(word, rng)
            dut.h_wr.value, dut.h_wdata.value = 1, v
            banks[active ^ 1][row][word] = v
        elif op == "read":
            live = rng.random() < 0.5
            dut.h_rd.value, dut.h_rd_live.value = 1, live
        else:
            dut.swap.value = 1
            active ^= 1
        await FallingEdge(dut.clk)
        dut.h_wr.value = dut.h_rd.value = dut.swap.value = 0
        if op == "read":  # 1 cycle after h_rd
            assert int(dut.h_rdata.value) == banks[active if live else active ^ 1][row][word]
        assert int(dut.live.value) == active
        await check_live(dut, banks[active], rng.randrange(flows))


@cocotb.test()
async def a_drivers_header_row_reads_as_frame_bytes(dut: Any) -> None:
    flows = await setup(dut)
    frame = bytes(range(HEADER_BYTES))
    row = flows - 1
    for word, v in enumerate(header_words(frame, 100)):
        await FallingEdge(dut.clk)
        dut.h_wr.value, dut.h_row.value, dut.h_word.value, dut.h_wdata.value = 1, row, word, v
    await FallingEdge(dut.clk)
    dut.h_wr.value, dut.swap.value = 0, 1
    await FallingEdge(dut.clk)
    dut.swap.value, dut.sel.value = 0, row
    await ReadOnly()
    assert int(dut.head.value).to_bytes(HEADER_BYTES, "little") == frame
    assert int(dut.len.value) >> 32 * row == 100 and int(dut.header_ok.value) >> row & 1


@pytest.mark.parametrize("flows", [2, 16])
def test_t2t_hdr_regs(flows: int) -> None:
    run("t2t_hdr_regs", __file__, parameters={"F": flows})
