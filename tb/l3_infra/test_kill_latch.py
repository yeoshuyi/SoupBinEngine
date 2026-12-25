"""cocotb tests for kill_latch: random writes of the kill register give the card model's killed
bit, a cycle after each write; set wins over a keyed clear, and a wrong key never clears."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import MockT2t
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import KILL_KEY
from tb.runner import run

KILL = BLOCK.register("kill").address()


def model(now: list[int]) -> MockT2t:
    return MockT2t(1, lambda _: False, lambda *_: (False, 0), lambda: now[0], lambda: [True, True])


@cocotb.test()
async def killed_follows_the_card_model(dut: Any) -> None:
    rng = random.Random(44)
    Clock(dut.clk, 6206, unit="ps").start()
    dut.wr.value = dut.set.value = dut.clear.value = dut.key.value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    now = [0]
    card = model(now)
    seen = {"set": 0, "cleared": 0, "refused": 0, "both": 0}
    for _ in range(4000):
        wr = rng.random() < 0.3
        set_, clear = rng.random() < 0.3, rng.random() < 0.6
        key = KILL_KEY if rng.random() < 0.7 else rng.getrandbits(16)
        dut.wr.value, dut.set.value, dut.clear.value, dut.key.value = wr, set_, clear, key
        before = card.killed
        if wr:
            card.write32(KILL, int(set_) | int(clear) << 1 | key << 16)
            if set_ and clear and key == KILL_KEY:
                seen["both"] += 1
            elif set_:
                seen["set"] += 1
            elif clear and before:
                seen["cleared" if key == KILL_KEY else "refused"] += 1
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
        now[0] += 1
        assert int(dut.killed.value) == card.read32(KILL) >> 8, now[0]
    assert min(seen.values()) > 10, seen


@cocotb.test()
async def reset_clears_it(dut: Any) -> None:
    Clock(dut.clk, 6206, unit="ps").start()
    await FallingEdge(dut.clk)
    dut.wr.value, dut.set.value = 1, 1
    await FallingEdge(dut.clk)
    dut.wr.value = 0
    assert int(dut.killed.value) == 1
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    assert int(dut.killed.value) == 0


def test_kill_latch() -> None:
    run("kill_latch", __file__, {})
