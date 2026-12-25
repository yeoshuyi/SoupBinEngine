"""cocotb tests for arm_credit against the card model's credits: random host sets and saturating
adds (some to entries past the table), commits and auto-disarm clears, often in the same cycle
and on the same entry. Credits and armed bits equal the model's a cycle after each change, with
the model taking each cycle's commit, then the host's command, then the clear."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import MockT2t
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import CREDIT_MAX, Reason, word
from tb.runner import run

N = 64
CREDIT_CMD = BLOCK.register("credit_cmd").address()


def model() -> MockT2t:
    return MockT2t(1, lambda _: False, lambda *_: (False, 0), lambda: 0, lambda: [True, True])


def read_credits(dut: Any) -> list[int]:
    v = int(dut.credits.value)
    return [v >> (8 * i) & 0xFF for i in range(N)]


@cocotb.test()
async def credits_follow_the_card_model(dut: Any) -> None:
    rng = random.Random(4501)
    Clock(dut.clk, 6206, unit="ps").start()
    for name in ("host_wr", "host_entry", "host_value", "host_add", "commit", "commit_entry",
                 "clr", "clr_mask"):  # fmt: skip
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    card = model()
    hot = list(range(6))  # a few entries get most of the traffic, so events meet
    seen = {"saturated": 0, "same_cycle": 0, "commit_at_zero": 0, "past_table": 0}

    def pick() -> int:
        return rng.choice(hot) if rng.random() < 0.8 else rng.randrange(N)

    for _ in range(20000):
        host_wr, commit, clr = rng.random() < 0.3, rng.random() < 0.4, rng.random() < 0.03
        entry = pick() if rng.random() < 0.97 else rng.randrange(N, 256)
        value = rng.choice([0, 1, 2, 5, 200, 255, rng.randrange(256)])
        add = rng.random() < 0.6
        c_entry = pick()
        mask = 0
        if clr:
            mask = (1 << N) - 1 if rng.random() < 0.3 else sum(1 << pick() for _ in range(3))
        dut.host_wr.value, dut.host_entry.value = host_wr, entry
        dut.host_value.value, dut.host_add.value = value, add
        dut.commit.value, dut.commit_entry.value = commit, c_entry
        dut.clr.value, dut.clr_mask.value = clr, mask

        if commit:
            if card.credits[c_entry]:
                card.credits[c_entry] -= 1
            else:
                seen["commit_at_zero"] += 1
        if host_wr:
            if entry >= N:
                seen["past_table"] += 1
            elif add and card.credits[entry] + value > CREDIT_MAX:
                seen["saturated"] += 1
            card.write32(CREDIT_CMD, word("credit_cmd", entry=entry, value=value, add=int(add)))
        if clr:
            card._disarm(Reason.MOLD_GAP, 0, [e for e in range(N) if mask >> e & 1])
        seen["same_cycle"] += int(host_wr and commit and entry == c_entry)

        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
        got = read_credits(dut)
        assert got == card.credits
        assert int(dut.armed.value) == sum(1 << e for e, c in enumerate(got) if c)
    assert min(seen.values()) > 20, seen


def test_arm_credit() -> None:
    run("arm_credit", __file__, {"N": N, "CW": 8})
