"""cocotb tests for outstanding against the card model's count: random commits and host reports
(outstanding_cmd writes through the model's register map), often on the same flow in the same
cycle, with reports larger than the count and runs of commits that reach 255. Each flow's count
equals the model's a cycle after each change, the report coming before the commit."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import MockT2t
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import word
from tb.runner import run

F = 16
OUTSTANDING_CMD = BLOCK.register("outstanding_cmd").address()


def counts(dut: Any) -> list[int]:
    v = int(dut.count.value)
    return [v >> (8 * f) & 0xFF for f in range(F)]


@cocotb.test()
async def counts_follow_the_card_model(dut: Any) -> None:
    rng = random.Random(4601)
    Clock(dut.clk, 6206, unit="ps").start()
    for name in ("commit", "commit_flow", "done_wr", "done_flow", "done"):
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    card = MockT2t(F, lambda _: True, lambda *_: (False, 0), lambda: 0, lambda: [True, True])
    seen = {"top": 0, "below_zero": 0, "same_cycle": 0}
    rate = 0.5
    for _ in range(10000):
        if rng.random() < 0.003:
            rate = rng.choice([0.05, 0.5, 0.99])  # runs that fill to 255, and that drain
        commit, report = rng.random() < rate, rng.random() < 0.6 * (1 - rate) + 0.002
        flow, r_flow = rng.randrange(3), rng.randrange(3) if rng.random() < 0.9 else 15
        done = rng.choice([0, 1, 1, 2, 3, 255, rng.randrange(256)])
        dut.commit.value, dut.commit_flow.value = commit, flow
        dut.done_wr.value, dut.done_flow.value, dut.done.value = report, r_flow, done
        await RisingEdge(dut.clk)
        if report:
            seen["below_zero"] += done > card.outstanding[r_flow]
            card.write32(OUTSTANDING_CMD, word("outstanding_cmd", flow=r_flow, done=done))
        if commit:  # as the model counts a committed order
            seen["top"] += card.outstanding[flow] == 0xFF
            seen["same_cycle"] += report and r_flow == flow
            card.outstanding[flow] = min(card.outstanding[flow] + 1, 0xFF)
        await FallingEdge(dut.clk)
        assert counts(dut) == card.outstanding[:F]
    assert all(n > 50 for n in seen.values()), seen


def test_outstanding() -> None:
    run("outstanding", __file__, {"F": F})
