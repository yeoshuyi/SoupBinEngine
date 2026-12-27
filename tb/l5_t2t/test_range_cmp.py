"""cocotb tests for range_cmp: lo <= x <= hi, signed and unsigned, one cycle after the inputs."""

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from tb.runner import run

Case = tuple[int, int, int]  # x, lo, hi as raw bits


def number(raw: int, width: int, signed: bool) -> int:
    return raw - (1 << width) if signed and raw >> (width - 1) else raw


def cases(width: int, rng: random.Random) -> list[Case]:
    """Every triple of the edge values (min, max, the sign boundary, and so equal bounds, lo above
    hi and x on each bound), then random ones close to and far from the bounds."""
    mask, sign = (1 << width) - 1, 1 << (width - 1)
    edges = sorted({v & mask for v in (0, 1, 2, sign - 1, sign, sign + 1, mask - 1, mask)})
    out: list[Case] = [(x, lo, hi) for x in edges for lo in edges for hi in edges]
    for _ in range(3000):
        lo = rng.getrandbits(width)
        hi = rng.choice([lo, (lo + rng.randrange(4)) & mask, rng.getrandbits(width)])
        near = (rng.choice([lo, hi]) + rng.choice([-1, 0, 1])) & mask
        out.append((rng.choice([near, rng.getrandbits(width)]), lo, hi))
    rng.shuffle(out)
    return out


@cocotb.test()
async def the_answer_comes_one_cycle_after_the_inputs(dut: Any) -> None:
    width, signed = int(dut.WIDTH.value), bool(int(dut.SIGNED.value))
    Clock(dut.clk, 6206, unit="ps").start()
    expected: bool | None = None
    seen = {True: 0, False: 0}
    for x, lo, hi in cases(width, random.Random(width * 2 + signed)):
        await FallingEdge(dut.clk)
        dut.x.value, dut.lo.value, dut.hi.value = x, lo, hi
        await ReadOnly()
        if expected is not None:  # still the case before: nothing combinational from the inputs
            assert bool(int(dut.in_range.value)) == expected, (x, lo, hi)
        await RisingEdge(dut.clk)
        await ReadOnly()
        n, low, high = (number(v, width, signed) for v in (x, lo, hi))
        expected = low <= n <= high
        assert bool(int(dut.in_range.value)) == expected, (x, lo, hi)
        seen[expected] += 1
    assert min(seen.values()) > 100, seen


@pytest.mark.parametrize("signed", [0, 1])
@pytest.mark.parametrize("width", [1, 8, 32, 48, 64])
def test_range_cmp(width: int, signed: int) -> None:
    run("range_cmp", __file__, {"WIDTH": width, "SIGNED": signed})
