"""cocotb tests for risk_gate against the card model's gate order (GATES in sw/hal/mock_t2t.py):
random card, entry and flow state that changes every cycle, with every gate often the first to
apply, flows past those built, and the cap and the limits turned off. The allow and reason for
the selected entry, and every entry's in reasons, in each cycle, are the model's first stopping
gate over the state of the cycle before."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import GATES
from sw.hal.t2t import Reason
from tb.runner import run

N, F = 64, 12
RISK_GATES = GATES[: GATES.index(Reason.POISON_RATE) + 1]  # the rest are the line's, at fire


def pack(values: Sequence[int], width: int) -> int:
    return sum(v << (width * i) for i, v in enumerate(values))


class State:
    """One cycle's inputs, drawn so each gate is often the first to stop."""

    def __init__(self, rng: random.Random, rare: float) -> None:
        def p(x: float) -> bool:
            return rng.random() < x

        self.killed, self.expired, self.arm_all = p(rare), p(rare), not p(rare)
        self.credits = [0 if p(0.15) else rng.randrange(1, 256) for _ in range(N)]
        self.flow = [rng.randrange(16) if p(0.1) else rng.randrange(4) for _ in range(N)]
        self.owned = [not p(0.15) for _ in range(F)]
        self.header_ok = [not p(0.15) for _ in range(F)]
        self.max_out = rng.choice([0, 1, 3, 255])
        self.outstanding = [rng.choice([0, 1, 2, 3, 255]) for _ in range(F)]
        self.bucket_on, self.poison_on = not p(0.2), not p(0.2)
        self.tokens = [0 if p(0.15) else rng.randrange(1, 9) for _ in range(F)]
        self.poison_tokens = 0 if p(0.15) else rng.randrange(1, 5)

    def drive(self, dut: Any) -> None:
        dut.killed.value, dut.expired.value, dut.arm_all.value = (
            self.killed, self.expired, self.arm_all,
        )  # fmt: skip
        dut.credits.value, dut.cam_flow.value = pack(self.credits, 8), pack(self.flow, 4)
        dut.owned.value, dut.header_ok.value = pack(self.owned, 1), pack(self.header_ok, 1)
        dut.outstanding.value, dut.max_outstanding.value = pack(self.outstanding, 8), self.max_out
        dut.bucket_on.value, dut.tokens.value = self.bucket_on, pack(self.tokens, 8)
        dut.poison_on.value, dut.poison_tokens.value = self.poison_on, self.poison_tokens

    def stop(self, e: int) -> Reason | None:
        """The model's first stopping gate for entry e, as in MockT2t._message."""
        f = self.flow[e]
        built = f < F
        stops: dict[Reason, Callable[[], bool]] = {
            Reason.KILL: lambda: self.killed,
            Reason.WATCHDOG: lambda: self.expired,
            Reason.DISARMED: lambda: not self.arm_all,
            Reason.NO_CREDIT: lambda: not self.credits[e],
            Reason.NOT_OWNED: lambda: not built or not self.owned[f],
            Reason.BAD_TEMPLATE: lambda: not self.header_ok[f],
            Reason.OUTSTANDING: lambda: bool(self.max_out) and self.outstanding[f] >= self.max_out,
            Reason.BUCKET: lambda: self.bucket_on and self.tokens[f] == 0,
            Reason.POISON_RATE: lambda: self.poison_on and self.poison_tokens == 0,
        }
        return next((g for g in RISK_GATES if stops[g]()), None)


@cocotb.test()
async def the_first_stopping_gate_is_the_card_models(dut: Any) -> None:
    rng = random.Random(4603)
    Clock(dut.clk, 6206, unit="ps").start()
    state = State(rng, 0.1)
    state.drive(dut)
    dut.sel.value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    await FallingEdge(dut.clk)  # the first look after reset
    seen = {g: 0 for g in RISK_GATES}
    allowed = 0
    for _ in range(20000):
        before = state
        state = State(rng, rng.choice([0.0, 0.02, 0.1]))
        state.drive(dut)
        sel = rng.randrange(N)
        dut.sel.value = sel
        await RisingEdge(dut.clk)
        want = before.stop(sel)
        got = int(dut.reason.value)
        assert got == (want or 0) and bool(int(dut.allow.value)) == (want is None), (sel, want)
        every = int(dut.reasons.value)
        assert [every >> 5 * e & 31 for e in range(N)] == [before.stop(e) or 0 for e in range(N)]
        if want is None:
            allowed += 1
        else:
            seen[want] += 1
        await FallingEdge(dut.clk)
    assert allowed > 500 and all(n > 300 for n in seen.values()), (allowed, list(seen.values()))


def test_risk_gate() -> None:
    run("risk_gate", __file__, {"N": N, "F": F})
