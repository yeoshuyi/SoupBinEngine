"""cocotb tests for lut_banked: the host fills the shadow bank in its clock, the hot path reads the
live bank in the datapath clock, and a swap lands only between frames."""

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge
from cocotb.utils import get_sim_time

from tb.runner import run

DEPTH = 32
W = 36
CLK_NS = 6.2
WRITE, READ_SHADOW, READ_LIVE, SWAP = range(4)
BUSY_LIMIT = (
    12  # host cycles any write may take at the test clocks; the exact bound is tested below
)


def latency_of(dut: Any) -> int:
    return 1 + int(dut.OUT_REG.value)


async def start(dut: Any, host_ns: float = 10) -> None:
    Clock(dut.clk, CLK_NS, unit="ns").start()
    Clock(dut.h_clk, host_ns, unit="ns").start()
    dut.rd_shadow.value = 0
    dut.rd_en.value = dut.rd_addr.value = dut.swap_ok.value = 0
    dut.h_go.value = dut.h_op.value = dut.h_addr.value = dut.h_wdata.value = 0
    dut.rst.value = dut.h_rst.value = 1
    await ClockCycles(dut.h_clk, 4)
    dut.rst.value = dut.h_rst.value = 0
    await ClockCycles(dut.h_clk, 2)


async def host(dut: Any, op: int, addr: int = 0, data: int = 0, limit: int = 0) -> tuple[int, int]:
    """One command; its read word and the live bank. With `limit`, fail if busy that long."""
    await FallingEdge(dut.h_clk)
    dut.h_go.value, dut.h_op.value, dut.h_addr.value, dut.h_wdata.value = 1, op, addr, data
    await FallingEdge(dut.h_clk)
    dut.h_go.value = 0
    cycles = 0
    while int(dut.h_busy.value):
        await FallingEdge(dut.h_clk)
        cycles += 1
        assert not limit or cycles <= limit, f"op {op} busy for {cycles} host cycles"
    return int(dut.h_rdata.value), int(dut.h_live.value)


async def load(dut: Any, image: list[int]) -> None:
    for a, v in enumerate(image):
        await host(dut, WRITE, a, v, limit=BUSY_LIMIT)


async def hot_read(dut: Any, addr: int) -> int:
    await FallingEdge(dut.clk)
    dut.rd_en.value, dut.rd_addr.value = 1, addr
    await FallingEdge(dut.clk)
    dut.rd_en.value = 0
    await ClockCycles(dut.clk, latency_of(dut) - 1, rising=False)
    return int(dut.rd_data.value)


def image(seed: int) -> list[int]:
    rng = random.Random(seed)
    return [rng.getrandbits(W) for _ in range(DEPTH)]


async def two_images(dut: Any) -> tuple[list[int], list[int]]:
    """Image A live, image B in the shadow bank."""
    a, b = image(1), image(2)
    await load(dut, a)
    dut.swap_ok.value = 1
    await host(dut, SWAP)
    await load(dut, b)
    return a, b


@cocotb.test()
async def writes_fill_the_shadow_and_a_swap_waits_for_swap_ok(dut: Any) -> None:
    await start(dut)
    a, b = await two_images(dut)
    assert int(dut.live.value) == 1
    for addr in (0, 7, DEPTH - 1):
        assert await hot_read(dut, addr) == a[addr]  # the shadow's writes are not seen
    dut.swap_ok.value = 0
    await FallingEdge(dut.h_clk)
    dut.h_go.value, dut.h_op.value = 1, SWAP
    await FallingEdge(dut.h_clk)
    dut.h_go.value = 0
    await ClockCycles(dut.clk, 60)
    assert int(dut.h_busy.value) and int(dut.live.value) == 1  # mid-frame: no swap
    pulses = 0

    async def count() -> None:
        nonlocal pulses
        while True:
            await RisingEdge(dut.clk)
            pulses += int(dut.swapped.value)

    cocotb.start_soon(count())
    await FallingEdge(dut.clk)
    dut.swap_ok.value = 1
    while int(dut.h_busy.value):
        await FallingEdge(dut.h_clk)
    await ClockCycles(dut.clk, 4)
    assert pulses == 1 and int(dut.live.value) == 0 and int(dut.h_live.value) == 0
    for addr in (0, 7, DEPTH - 1):
        assert await hot_read(dut, addr) == b[addr]


@cocotb.test()
@cocotb.parametrize(host_ns=[2.0, 4.0, 6.2, 10.0, 20.0])
async def a_write_is_busy_for_the_stated_cycles(dut: Any, host_ns: float) -> None:
    """4 to 5 clk cycles plus 3 to 4 h_clk cycles, from the h_clk edge that takes h_go to the
    h_clk edge at which h_busy reads low. The phase between the clocks varies from write to write
    only where the two periods differ; at 6.2 ns it is fixed, and the upper bound is seen."""
    await start(dut, host_ns)
    low, high = 4 * CLK_NS + 3 * host_ns, 5 * CLK_NS + 4 * host_ns
    seen: list[float] = []
    for i in range(60):
        await ClockCycles(dut.clk, i % 3, rising=False)  # start at a varying point
        await FallingEdge(dut.h_clk)
        dut.h_go.value, dut.h_op.value, dut.h_addr.value = 1, WRITE, i % DEPTH
        await RisingEdge(dut.h_clk)
        t0 = get_sim_time("ns")
        await FallingEdge(dut.h_clk)
        dut.h_go.value = 0
        while int(dut.h_busy.value):
            await RisingEdge(dut.h_clk)
        seen.append(get_sim_time("ns") - t0)
    assert low - 0.01 <= min(seen) and max(seen) <= high + 0.01, (low, high, min(seen), max(seen))


@cocotb.test()
async def the_host_reads_either_bank(dut: Any) -> None:
    await start(dut)
    a, b = await two_images(dut)
    for addr in (3, 19):
        assert (await host(dut, READ_LIVE, addr))[0] == a[addr]
        assert (await host(dut, READ_SHADOW, addr))[0] == b[addr]


@cocotb.test()
async def a_read_of_the_live_bank_waits_for_a_cycle_the_hot_path_leaves_free(dut: Any) -> None:
    await start(dut)
    a, _ = await two_images(dut)
    await FallingEdge(dut.clk)
    dut.rd_en.value, dut.rd_addr.value = 1, 0  # the hot path reads every cycle
    await FallingEdge(dut.h_clk)
    dut.h_go.value, dut.h_op.value, dut.h_addr.value = 1, READ_LIVE, 9
    await FallingEdge(dut.h_clk)
    dut.h_go.value = 0
    await ClockCycles(dut.clk, 80)
    assert int(dut.h_busy.value)
    reads: list[int] = []
    for _ in range(4):  # the hot path's own reads are not disturbed
        await FallingEdge(dut.clk)
        reads.append(int(dut.rd_data.value))
    assert reads == [a[0]] * 4
    await FallingEdge(dut.clk)
    dut.rd_en.value = 0  # one free cycle
    await FallingEdge(dut.clk)
    dut.rd_en.value = 1
    while int(dut.h_busy.value):
        await FallingEdge(dut.h_clk)
    assert int(dut.h_rdata.value) == a[9]
    await ClockCycles(dut.clk, latency_of(dut) + 1, rising=False)
    assert int(dut.rd_data.value) == a[0]
    dut.rd_en.value = 0


@cocotb.test()
async def a_shadow_read_has_priority_over_the_host_on_that_bank(dut: Any) -> None:
    await start(dut)
    a, b = await two_images(dut)
    dut.rd_shadow.value = 1
    assert await hot_read(dut, 0) == b[0]
    dut.rd_en.value = 1
    assert (await host(dut, READ_LIVE, 1, limit=BUSY_LIMIT))[0] == a[1]
    read = cocotb.start_soon(host(dut, READ_SHADOW, 1))
    await ClockCycles(dut.h_clk, 20)
    assert int(dut.h_busy.value) and int(dut.rd_data.value) == b[0]
    dut.rd_en.value = 0
    assert (await read)[0] == b[1]


@cocotb.test()
async def hot_reads_stream_at_the_stated_latency_across_a_swap(dut: Any) -> None:
    """A read asked for in the cycle of a swap still comes from the bank it was asked of."""
    await start(dut)
    a, b = await two_images(dut)
    dut.swap_ok.value = 0
    await FallingEdge(dut.h_clk)
    dut.h_go.value, dut.h_op.value = 1, SWAP
    await FallingEdge(dut.h_clk)
    dut.h_go.value = 0
    await ClockCycles(dut.clk, 20, rising=False)  # the swap waits for swap_ok
    lat = latency_of(dut)
    asked: list[tuple[int, int]] = []  # (address, the bank it was asked of)
    seen: list[int] = []
    for cycle in range(DEPTH + lat):
        addr = cycle % DEPTH
        dut.rd_en.value, dut.rd_addr.value = int(cycle < DEPTH), addr
        dut.swap_ok.value = int(cycle == DEPTH // 2)  # the swap lands mid-stream
        live = int(dut.live.value)
        if cycle < DEPTH:
            asked.append((addr, live))
        await FallingEdge(dut.clk)
        if cycle >= lat - 1:
            seen.append(int(dut.rd_data.value))
    dut.rd_en.value = dut.swap_ok.value = 0
    banks = {1: a, 0: b}  # A was live in bank 1 after two_images, B in bank 0
    assert seen[:DEPTH] == [banks[bank][addr] for addr, bank in asked]
    assert {bank for _, bank in asked} == {0, 1}


@cocotb.test()
async def a_command_while_busy_is_dropped_and_counted(dut: Any) -> None:
    await start(dut)
    a, b = await two_images(dut)
    dut.swap_ok.value = 0
    await FallingEdge(dut.h_clk)
    dut.h_go.value, dut.h_op.value = 1, SWAP
    await FallingEdge(dut.h_clk)
    dut.h_op.value, dut.h_addr.value, dut.h_wdata.value = WRITE, 1, a[1] ^ b[1] ^ 1  # dropped
    await FallingEdge(dut.h_clk)
    dut.h_go.value = 0
    assert int(dut.h_lost.value) == 1
    dut.swap_ok.value = 1
    while int(dut.h_busy.value):
        await FallingEdge(dut.h_clk)
    # the swap ran, the write did not: B is live, A is the shadow, both as loaded
    assert (await host(dut, READ_LIVE, 1))[0] == b[1]
    assert (await host(dut, READ_SHADOW, 1))[0] == a[1]


async def frame_ends(dut: Any, cycles: int) -> None:
    await ClockCycles(dut.clk, cycles, rising=False)
    dut.swap_ok.value = 1


@cocotb.test()
async def random_commands_match_a_model(dut: Any) -> None:
    await start(dut, host_ns=4.0)  # a host clock faster than the datapath's
    rng = random.Random(7)
    banks = [[0] * DEPTH, [0] * DEPTH]
    for _ in range(2):  # known contents in both banks
        for a in range(DEPTH):
            await host(dut, WRITE, a, 0)
        dut.swap_ok.value = 1
        await host(dut, SWAP)
    live = 0
    hot = cocotb.start_soon(hot_reads(dut, random.Random(8)))  # contend for the live bank's port
    for _ in range(400):
        op, addr, data = (
            rng.choice((WRITE, WRITE, READ_SHADOW, READ_LIVE, SWAP)),
            rng.randrange(DEPTH),
            rng.getrandbits(W),
        )
        dut.swap_ok.value = ok = rng.random() < 0.7
        if op == SWAP and not ok:  # mid-frame: the swap waits, then the frame ends
            cocotb.start_soon(frame_ends(dut, rng.randrange(1, 30)))
        word, h_live = await host(dut, op, addr, data)
        if op == WRITE:
            banks[1 - live][addr] = data
        elif op == SWAP:
            live ^= 1
        elif op == READ_SHADOW:
            assert word == banks[1 - live][addr]
        else:
            assert word == banks[live][addr]
        assert h_live == live == int(dut.live.value)
    hot.cancel()
    for addr in range(DEPTH):
        assert await hot_read(dut, addr) == banks[live][addr]


async def hot_reads(dut: Any, rng: random.Random) -> None:
    """The hot path reading in bursts, with gaps as between frames."""
    while True:
        await FallingEdge(dut.clk)
        dut.rd_en.value, dut.rd_addr.value = int(rng.random() < 0.6), rng.randrange(DEPTH)


@pytest.mark.parametrize("out_reg", [0, 1])
@pytest.mark.parametrize("style", ["block", "ultra"])
def test_lut_banked(style: str, out_reg: int) -> None:
    params = {"W": W, "DEPTH": DEPTH, "STYLE": f'"{style}"', "OUT_REG": out_reg}
    run("lut_banked", __file__, params, tag=f"{style}{out_reg}")
