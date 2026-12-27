"""cocotb tests for t2t_rules against Rule.passes and TAPS (sw/hal/t2t.py): every type and side
with every mask and field presence, then random prices and quantities around the bounds."""

from __future__ import annotations

import itertools
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from sw.hal.t2t import TAPS, Rule
from tb.runner import run

OUTPUTS = ("pass", "type_ok", "side_ok", "price_ok", "quantity_ok")
TYPES = (*TAPS, ord("O"), ord("a"), 0)  # the tapped types and some that are not
SIDES = (ord("B"), ord("S"), ord("b"), ord(" "), 0)
PRICES = (-(1 << 31), -(1 << 31) + 1, -1, 0, 1, (1 << 31) - 2, (1 << 31) - 1)
QUANTITIES = (0, 1, (1 << 32) - 1, 1 << 32, (1 << 63) - 1, 1 << 63, (1 << 64) - 2, (1 << 64) - 1)

Message = tuple[int, int, int | None, int | None]  # type, side, quantity, price


def expected(rule: Rule, msg: Message) -> tuple[bool, ...]:
    msg_type, side, quantity, price = msg
    tap = TAPS.get(msg_type)
    type_ok = tap is not None and bool(rule.type_mask >> tap.bit & 1)
    anything = Rule()  # each check on its own: every other one wide open
    side_ok = Rule(side_mask=rule.side_mask).passes(side, None, None)
    quantity_ok = Rule(quantity_min=rule.quantity_min, quantity_max=rule.quantity_max)
    price_ok = Rule(price_min=rule.price_min, price_max=rule.price_max)
    return (
        type_ok and rule.passes(side, quantity, price),
        type_ok,
        side_ok,
        price_ok.passes(ord("B"), None, price),
        anything.passes(ord("B"), None, None) and quantity_ok.passes(ord("B"), quantity, None),
    )


class Bench:
    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.before: tuple[bool, ...] | None = None
        self.seen = {(name, value): 0 for name in OUTPUTS for value in (False, True)}
        Clock(dut.clk, 6206, unit="ps").start()

    def outputs(self) -> tuple[bool, ...]:
        return tuple(bool(int(getattr(self.dut, name).value)) for name in OUTPUTS)

    async def check(self, rule: Rule, msg: Message) -> None:
        """One message, its answer exactly one cycle after the inputs. The row's unused bits and
        the value of an absent field are random."""
        d, rng = self.dut, self.rng
        msg_type, side, quantity, price = msg
        words = rule.words()
        words[0] |= rng.getrandbits(32) & ~0x31F
        words[7] = rng.getrandbits(32)
        await FallingEdge(d.clk)
        d.rule_row.value = sum(w << 32 * i for i, w in enumerate(words))
        d.msg_type.value, d.side.value = msg_type, side
        d.price_valid.value, d.quantity_valid.value = price is not None, quantity is not None
        d.price.value = rng.getrandbits(32) if price is None else price & 0xFFFFFFFF
        d.quantity.value = rng.getrandbits(64) if quantity is None else quantity
        await ReadOnly()
        if self.before is not None:
            assert self.outputs() == self.before
        await RisingEdge(d.clk)
        await ReadOnly()
        self.before = expected(rule, msg)
        assert self.outputs() == self.before, (rule, msg)
        for name, value in zip(OUTPUTS, self.before, strict=True):
            self.seen[name, value] += 1


@cocotb.test()
async def every_type_side_mask_and_presence(dut: Any) -> None:
    bench = Bench(dut, 1)
    # bounds that 100 is inside and 200 outside, for each field
    bounds = {"price_min": 50, "price_max": 150, "quantity_min": 50, "quantity_max": 150}
    for type_mask, side_mask in itertools.product(range(32), range(4)):
        rule = Rule(type_mask, side_mask, **bounds)
        for msg_type, side in itertools.product(TYPES, SIDES):
            quantity = bench.rng.choice([None, 100, 200])
            price = bench.rng.choice([None, 100, 200])
            await bench.check(rule, (msg_type, side, quantity, price))
    open_rule = Rule(**bounds)
    for msg_type, side in itertools.product(TYPES, SIDES):
        for quantity, price in itertools.product((None, 100, 200), repeat=2):
            await bench.check(open_rule, (msg_type, side, quantity, price))
    assert all(bench.seen.values()), bench.seen


@cocotb.test()
async def the_fields_each_type_has(dut: Any) -> None:
    """A rule that no price and no quantity passes still passes a type that lacks the field."""
    bench = Bench(dut, 2)
    never = Rule(price_min=1, price_max=0, quantity_min=1, quantity_max=0)
    for msg_type, tap in TAPS.items():
        quantity = None if tap.quantity is None else 1
        price = None if tap.price is None else 1
        await bench.check(never, (msg_type, ord("B"), quantity, price))
        assert bench.outputs()[0] == (tap.quantity is None and tap.price is None)


@cocotb.test()
async def prices_and_quantities_around_the_bounds(dut: Any) -> None:
    bench = Bench(dut, 3)
    rng = bench.rng
    for price, low, high in itertools.product(PRICES, repeat=3):
        rule = Rule(price_min=low, price_max=high)
        await bench.check(rule, (ord("A"), ord("B"), 1, price))
    for quantity, small, large in itertools.product(QUANTITIES, repeat=3):
        rule = Rule(quantity_min=small, quantity_max=large)
        await bench.check(rule, (ord("A"), ord("S"), quantity, 1))

    def value(pool: tuple[int, ...], low: int, high: int) -> int:
        return rng.choice([*pool, rng.randint(low, high), rng.randint(low, high)])

    def near(a: int, b: int, low: int, high: int) -> int:
        v = rng.choice([a, b]) + rng.choice([-1, 0, 1])
        return rng.choice([min(max(v, low), high), rng.randint(low, high)])

    for _ in range(6000):
        low, high = sorted(value(PRICES, PRICES[0], PRICES[-1]) for _ in range(2))
        small, large = sorted(value(QUANTITIES, 0, QUANTITIES[-1]) for _ in range(2))
        rule = Rule(rng.getrandbits(5) | 1, rng.choice([1, 2, 3]), low, high, small, large)
        msg = (
            rng.choice(list(TAPS)),
            rng.choice(SIDES[:2]),
            near(small, large, 0, QUANTITIES[-1]),
            near(low, high, PRICES[0], PRICES[-1]),
        )
        await bench.check(rule, msg)
    assert all(n > 100 for n in bench.seen.values()), bench.seen


def test_t2t_rules() -> None:
    run("t2t_rules", __file__)
