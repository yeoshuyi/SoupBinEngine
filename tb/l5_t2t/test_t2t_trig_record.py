"""cocotb tests for t2t_trig_record: when a stop's record is given, and when the sent order's
fields take the message's price and quantity."""

from __future__ import annotations

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from tb.runner import run

PULSES = ("go", "stop", "have", "fill", "flush", "next")
# name of the dec_ input: a value of its width
FIELDS = {
    "reason": 5, "entry": 41, "flow": 9, "credit": 200, "confirmed": 1, "type": 65,
    "obid": 0x89ABCDEF, "seq": 1 << 62, "sof": 1 << 40, "fire": 9000, "order_end": 20000,
    "verdict": 7000,
}  # fmt: skip
ORDER = ("confirmed", "type", "obid", "seq", "fire", "order_end", "verdict")


class Bench:
    def __init__(self, dut: Any) -> None:
        self.dut = dut

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6.2, unit="ns").start()
        for name in PULSES:
            getattr(dut, name).value = 0
        for name in (*FIELDS, "price", "quantity", "late_credit"):
            getattr(dut, f"dec_{name}").value = 0
        dut.now_credit.value = 0
        dut.rst.value = 1
        await ClockCycles(dut.clk, 3)
        await FallingEdge(dut.clk)
        dut.rst.value = 0

    async def cycle(self, **inputs: int) -> None:
        """One cycle with these pulses (the others low) and dec_ values."""
        for name in PULSES:
            getattr(self.dut, name).value = inputs.pop(name, 0)
        for name, value in inputs.items():
            getattr(self.dut, f"dec_{name}").value = value
        await ReadOnly()
        await FallingEdge(self.dut.clk)

    def fields(self, prefix: str, names: tuple[str, ...]) -> dict[str, int]:
        return {n: int(getattr(self.dut, f"{prefix}_{n}").value) for n in names}

    def filled(self, prefix: str) -> tuple[int, int]:
        got = self.fields(prefix, ("price", "quantity"))
        return got["price"], got["quantity"]


@cocotb.test()
async def a_stops_record_waits_for_the_field_record_or_the_verdict(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()
    valid = dut.trec_valid
    # the fields are there: the record a cycle later
    await bench.cycle(stop=1, have=1, price=7, quantity=8, **FIELDS)
    assert valid.value == 1 and bench.filled("trec") == (7, 8)
    assert bench.fields("trec", tuple(FIELDS)) == FIELDS
    await bench.cycle()
    assert valid.value == 0
    # they come later, or the frame ends without them
    for late, want in (("fill", (11, 12)), ("flush", (0, 0))):
        await bench.cycle(stop=1, price=1, quantity=2, **FIELDS)
        for _ in range(3):
            assert valid.value == 0, late
            await bench.cycle(price=3, quantity=4, reason=1)
        await bench.cycle(**{late: 1}, price=11, quantity=12)
        assert valid.value == 1 and bench.filled("trec") == want, late
        assert bench.fields("trec", tuple(FIELDS)) == FIELDS, "as at the stop"
        await bench.cycle(fill=1)
        assert valid.value == 0, late


@cocotb.test()
async def the_orders_fields_are_taken_at_go_and_filled_once(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()
    order = {n: FIELDS[n] for n in ORDER}
    await bench.cycle(go=1, have=1, price=7, quantity=8, **FIELDS)
    assert bench.fields("ord", ORDER) == order and bench.filled("ord") == (7, 8)
    await bench.cycle(fill=1, price=1, quantity=2)
    assert bench.filled("ord") == (7, 8), "no fill is awaited"
    await bench.cycle(go=1, price=1, quantity=2, **FIELDS)
    assert bench.filled("ord") == (0, 0)
    await bench.cycle()
    await bench.cycle(fill=1, price=21, quantity=22, obid=5)
    assert bench.fields("ord", ORDER) == order and bench.filled("ord") == (21, 22)
    await bench.cycle(fill=1, price=31, quantity=32)
    assert bench.filled("ord") == (21, 22)
    # another message, a stop of another, or the frame's end: a later fill is not the order's
    for after in ("next", "flush"):
        await bench.cycle(go=1, **FIELDS)
        await bench.cycle(**{after: 1})
        await bench.cycle(fill=1, price=41, quantity=42)
        assert bench.filled("ord") == (0, 0), after
    await bench.cycle(go=1, have=1, price=7, quantity=8, **FIELDS)
    await bench.cycle(stop=1, have=1, price=51, quantity=52, obid=3)
    assert bench.fields("ord", ORDER) == order and bench.filled("ord") == (7, 8)


@cocotb.test()
async def a_late_credit_is_that_of_the_cycle_after_the_stop(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()

    async def next_cycle(now_credit: int, **inputs: int) -> tuple[int, int]:
        """trec_valid and trec_credit in one cycle with these inputs."""
        dut.now_credit.value = now_credit
        for name in PULSES:
            getattr(dut, name).value = inputs.pop(name, 0)
        for name, value in inputs.items():
            getattr(dut, f"dec_{name}").value = value
        await ReadOnly()
        got = int(dut.trec_valid.value), int(dut.trec_credit.value)
        await FallingEdge(dut.clk)
        return got

    # the record in the cycle after the stop, and one that waits for its fill
    await next_cycle(9, stop=1, have=1, late_credit=1, **FIELDS)
    assert await next_cycle(4) == (1, 4)
    assert (await next_cycle(3))[1] == 4, "held"
    await next_cycle(9, stop=1, late_credit=1, **FIELDS)
    assert (await next_cycle(5))[1] == 5
    await next_cycle(6, fill=1)
    assert await next_cycle(7) == (1, 5)
    # a stop in the cycle after: each record has its own credit
    await next_cycle(9, stop=1, have=1, late_credit=1, **FIELDS)
    assert await next_cycle(2, stop=1, have=1, late_credit=0, credit=8) == (1, 2)
    assert await next_cycle(1) == (1, 8)


@cocotb.test()
async def reset_drops_what_waits(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()
    await bench.cycle(stop=1)
    dut.rst.value = 1
    await bench.cycle()
    dut.rst.value = 0
    await bench.cycle(flush=1)
    assert dut.trec_valid.value == 0


def test_t2t_trig_record() -> None:
    run("t2t_trig_record", __file__)
