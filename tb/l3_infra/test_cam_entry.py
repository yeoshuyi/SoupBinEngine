"""cocotb tests for cam_entry: the ID's bytes, in any split across cycles, match a key one cycle
after the last of them."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge

from tb.runner import run

Chunk = tuple[int, int, bool, bool]  # mask, word, first, last


def chunks(obid: int, rng: random.Random, drop: int | None = None) -> list[Chunk]:
    """The ID's four bytes in wire order, cut into runs of 1 to 4 bytes, one run a cycle.
    `drop` leaves out one byte (a cut message)."""
    out: list[Chunk] = []
    at = 0
    while at < 4:
        n = rng.randint(1, 4 - at)
        mask = 0
        for k in range(at, at + n):  # byte k on the wire sits in bits 31-8k:24-8k
            if k != drop:
                mask |= 1 << (3 - k)
        word = obid & sum(0xFF << 8 * i for i in range(4) if mask >> i & 1)
        out.append((mask, word | rng.getrandbits(32) & ~_bits(mask), at == 0, at + n == 4))
        at += n
    return out


def _bits(mask: int) -> int:
    return sum(0xFF << 8 * i for i in range(4) if mask >> i & 1)


async def setup(dut: Any) -> None:
    Clock(dut.clk, 6.2, unit="ns").start()
    dut.in_valid.value = dut.in_first.value = dut.in_last.value = 0
    dut.in_mask.value = dut.in_word.value = 0
    dut.key.value, dut.key_valid.value = 0, 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    dut.rst.value = 0


async def send(dut: Any, parts: list[Chunk], rng: random.Random) -> list[int]:
    """Drive the runs, with idle cycles between; match in every cycle until one past the last."""
    seen: list[int] = []
    for i, (mask, word, first, last) in enumerate(parts):
        while i and rng.random() < 0.3:  # a gap: the next block is late
            await FallingEdge(dut.clk)
            dut.in_valid.value = 0
            seen.append(int(dut.match.value))
        await FallingEdge(dut.clk)
        seen.append(int(dut.match.value))
        dut.in_valid.value, dut.in_mask.value, dut.in_word.value = 1, mask, word
        dut.in_first.value, dut.in_last.value = int(first), int(last)
    await FallingEdge(dut.clk)
    dut.in_valid.value = dut.in_first.value = dut.in_last.value = 0
    seen.append(int(dut.match.value))  # one cycle after the in_last cycle
    return seen


@cocotb.test()
async def matches_one_cycle_after_the_last_byte_in_any_split(dut: Any) -> None:
    await setup(dut)
    rng = random.Random(1)
    for _ in range(400):
        key = rng.getrandbits(32)
        same = rng.random() < 0.5
        obid = key if same else key ^ 1 << rng.randrange(32)  # one bit off: the closest miss
        dut.key.value, dut.key_valid.value = key, 1
        seen = await send(dut, chunks(obid, rng), rng)
        assert seen[-1] == int(same), (hex(key), hex(obid))
        assert not any(seen[:-1]), "match only in the cycle after the last byte"


@cocotb.test()
async def a_cut_id_or_an_invalid_key_never_matches(dut: Any) -> None:
    await setup(dut)
    rng = random.Random(2)
    for i in range(100):
        key = rng.getrandbits(32)
        dut.key.value = key
        if i % 2:
            dut.key_valid.value = 1
            seen = await send(dut, chunks(key, rng, drop=rng.randrange(4)), rng)
        else:
            dut.key_valid.value = 0
            seen = await send(dut, chunks(key, rng), rng)
        assert not any(seen)


@cocotb.test()
async def back_to_back_ids_are_judged_apart(dut: Any) -> None:
    """A miss followed at once by a hit: in_first starts the compare over."""
    await setup(dut)
    key = 0x12345678
    dut.key.value, dut.key_valid.value = key, 1
    await FallingEdge(dut.clk)
    sequence = [(0b1100, 0x9999_0000, 1, 0), (0b0011, 0x5678, 0, 1), (0b1111, key, 1, 1)]
    seen = []
    for mask, word, first, last in sequence:
        dut.in_valid.value, dut.in_mask.value, dut.in_word.value = 1, mask, word
        dut.in_first.value, dut.in_last.value = first, last
        await FallingEdge(dut.clk)
        seen.append(int(dut.match.value))
    dut.in_valid.value = 0
    await FallingEdge(dut.clk)
    seen.append(int(dut.match.value))
    assert seen == [0, 0, 1, 0]  # each sample is the cycle after its chunk


def test_cam_entry() -> None:
    run("cam_entry", __file__)
