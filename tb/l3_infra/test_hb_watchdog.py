"""cocotb tests for hb_watchdog against the card model, looked at every cycle: random kicks,
timeout writes (some of the same value, some 0) and quiet stretches. The expiry event comes in
the model's disarm cycle and `expired` follows the model's hb.expired bit, including a write or
a kick in the very cycle the old timeout runs out."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import MockT2t
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import Reason
from tb.runner import run

HB = BLOCK.register("hb").address()
HB_TIMEOUT = BLOCK.register("hb_timeout").address()


class Card:
    """The card model, with its watchdog disarm events recorded by cycle."""

    def __init__(self) -> None:
        self.now = 0
        self.model = MockT2t(1, lambda _: False, lambda *_: (False, 0), lambda: self.now,
                             lambda: [True, True])  # fmt: skip
        self.events: list[int] = []
        disarm = self.model._disarm

        def record(reason: Reason, at: int, *args: Any, **kwargs: Any) -> None:
            if reason is Reason.WATCHDOG:
                self.events.append(at)
            disarm(reason, at, *args, **kwargs)

        self.model._disarm = record  # type: ignore[method-assign]

    def expired(self) -> bool:
        return bool(self.model.read32(HB) >> 8 & 1)


async def start(dut: Any) -> None:
    Clock(dut.clk, 6206, unit="ps").start()
    dut.kick.value = dut.restart.value = dut.timeout.value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0


@cocotb.test()
async def it_expires_as_the_card_model_does(dut: Any) -> None:
    rng = random.Random(4401)
    await start(dut)
    card = Card()
    timeout = 0
    fired: list[int] = []
    edge_cases = 0
    for _ in range(30000):
        expire, expired = int(dut.expire.value), int(dut.expired.value)
        events = len(card.events)
        assert expired == card.expired(), card.now
        assert expire == (len(card.events) > events), card.now
        if expire:
            fired.append(card.now)
            assert card.events[-1] == card.now
        kick = rng.random() < 0.01
        restart = rng.random() < 0.004
        if restart:
            timeout = rng.choice([0, timeout, rng.randrange(1, 60), rng.randrange(1, 400)])
            card.model.write32(HB_TIMEOUT, timeout)
        if kick:
            card.model.write32(HB, 1)
        edge_cases += int(expire and (kick or restart))
        dut.kick.value, dut.restart.value, dut.timeout.value = kick, restart, timeout
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
        dut.kick.value = dut.restart.value = 0
        card.now += 1
    assert fired == card.events
    assert len(fired) > 50, len(fired)
    dut._log.info("%d expiries, %d with a kick or write in the same cycle", len(fired), edge_cases)


@cocotb.test()
async def a_write_in_the_expiry_cycle_lets_the_expiry_through(dut: Any) -> None:
    await start(dut)
    dut.timeout.value, dut.restart.value = 10, 1
    await FallingEdge(dut.clk)
    dut.restart.value = 0
    await ClockCycles(dut.clk, 9)
    await FallingEdge(dut.clk)
    assert int(dut.expire.value) == 1, "10 cycles after the write"
    dut.timeout.value, dut.restart.value = 20, 1  # a new timeout in the same cycle
    await FallingEdge(dut.clk)
    dut.restart.value = 0
    assert int(dut.expired.value) == 1 and int(dut.expire.value) == 0
    dut.kick.value = 1
    await FallingEdge(dut.clk)
    dut.kick.value = 0
    assert int(dut.expired.value) == 0
    await ClockCycles(dut.clk, 19)
    await FallingEdge(dut.clk)
    assert int(dut.expire.value) == 1, "20 cycles after the kick"


def test_hb_watchdog() -> None:
    run("hb_watchdog", __file__, {})
