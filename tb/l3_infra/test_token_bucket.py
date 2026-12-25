"""cocotb tests for token_bucket against the card model's Bucket (sw/hal/mock_t2t.py), looked at
every cycle: random takes in bursts and quiet stretches, burst changes at any time and period
changes while the bucket is full (where the module header says the two agree), including no
limit (period 0) and a token every cycle. `tokens` equals the model's level in every cycle."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import Bucket
from tb.runner import run

LW = 8


async def start(dut: Any, period: int, burst: int) -> None:
    Clock(dut.clk, 6206, unit="ps").start()
    dut.period.value, dut.burst.value, dut.take.value = period, burst, 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0


@cocotb.test()
async def tokens_follow_the_card_model(dut: Any) -> None:
    rng = random.Random(4402)
    period, burst = 7, 8
    await start(dut, period, burst)
    bucket = Bucket()
    bucket.refill(0, period, burst)
    busy = 0.5
    taken = refused = 0
    for now in range(1, 60000):
        if rng.random() < 0.002:
            busy = rng.choice([0.0, 0.05, 0.3, 0.9])
        if rng.random() < 0.001:
            burst = rng.choice([0, 1, 2, 8, 8, 8, 12, 255])
        if bucket.level == burst and rng.random() < 0.01:
            period = rng.choice([0, 1, 2, 5, 7, 7, 30])
        take = rng.random() < busy
        dut.period.value, dut.burst.value, dut.take.value = period, burst, take
        await RisingEdge(dut.clk)
        level = bucket.refill(now, period, burst)
        assert int(dut.tokens.value) == level, (now, period, burst, level)
        if take:
            if period and level:
                taken += 1
            elif period:
                refused += 1
            bucket.take(period)
        await FallingEdge(dut.clk)
    assert taken > 3000 and refused > 3000, (taken, refused)


@cocotb.test()
async def a_take_from_a_full_bucket_comes_back_a_period_later(dut: Any) -> None:
    await start(dut, 10, 3)
    await FallingEdge(dut.clk)
    dut.take.value = 1
    await FallingEdge(dut.clk)
    dut.take.value = 0
    levels = []
    for _ in range(12):
        await RisingEdge(dut.clk)
        levels.append(int(dut.tokens.value))
        await FallingEdge(dut.clk)
    assert levels == [2] * 9 + [3] * 3


@cocotb.test()
async def no_limit_never_runs_dry(dut: Any) -> None:
    await start(dut, 0, 4)
    dut.take.value = 1
    for _ in range(50):
        await RisingEdge(dut.clk)
        assert int(dut.tokens.value) == 4
    dut.take.value = 0


def test_token_bucket() -> None:
    run("token_bucket", __file__, {"LW": LW})
