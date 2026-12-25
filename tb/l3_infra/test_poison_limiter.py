"""cocotb tests for poison_limiter against the card model (sw/hal/mock_t2t.py): its Bucket for
the tokens, and the poison_limited flag raised by a POISON_RATE stop or by a poison that leaves
the bucket empty, cleared by the host. Random poisons, stops and clears, often in one cycle, and
period and burst changes; tokens match every cycle and the flag a cycle after each event."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import Bucket
from tb.runner import run

LW = 8


@cocotb.test()
async def the_limiter_follows_the_card_model(dut: Any) -> None:
    rng = random.Random(4602)
    Clock(dut.clk, 6206, unit="ps").start()
    period, burst = 20, 4
    dut.period.value, dut.burst.value = period, burst
    dut.poison.value = dut.stop.value = dut.clear.value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    bucket = Bucket()
    bucket.refill(0, period, burst)
    limited = False
    seen = {"by_stop": 0, "by_poison": 0, "cleared": 0, "rise_beats_clear": 0}
    rate = 0.05
    for now in range(1, 40000):
        if rng.random() < 0.002:
            rate = rng.choice([0.0, 0.02, 0.05, 0.3])
        if rng.random() < 0.0005:
            burst = rng.choice([0, 1, 4, 4, 8])
        if rng.random() < 0.001:
            period = rng.choice([0, 1, 20, 20, 100])
        poison, stop, clear = (rng.random() < p for p in (rate, rate / 4, 0.02))
        dut.period.value, dut.burst.value = period, burst
        dut.poison.value, dut.stop.value, dut.clear.value = poison, stop, clear
        await RisingEdge(dut.clk)
        level = bucket.refill(now, period, burst)
        assert int(dut.tokens.value) == level, (now, level)
        was = limited
        if clear:  # the host's write, then this cycle's events, as the model takes them
            limited = False
        if stop:
            limited = True
            seen["by_stop"] += not was
        if poison:
            bucket.take(period)
            if period and bucket.level == 0:
                limited = True
                seen["by_poison"] += not was and not stop
        seen["cleared"] += was and not limited
        seen["rise_beats_clear"] += clear and limited
        await FallingEdge(dut.clk)
        assert bool(int(dut.limited.value)) == limited, now
    assert all(n > 30 for n in seen.values()), seen


def test_poison_limiter() -> None:
    run("poison_limiter", __file__, {"LW": LW})
