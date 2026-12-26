"""cocotb tests for obid_cam: the host loads the shadow bank and swaps; IDs streamed in any split
hit the entry that holds them, one cycle after their last byte."""

from __future__ import annotations

import itertools
import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge

from tb.l3_infra.test_cam_entry import chunks
from tb.runner import run

Entry = tuple[int, bool, int, int]  # obid, valid, flow, slot


def control(valid: bool, flow: int, slot: int) -> int:
    return int(valid) << 31 | flow << 8 | slot  # word 1 as the host's CamEntry packs it


async def setup(dut: Any) -> None:
    Clock(dut.clk, 6.2, unit="ns").start()
    for name in ("in_valid", "in_first", "in_last", "in_mask", "in_word", "h_wr", "h_row"):
        getattr(dut, name).value = 0
    for name in ("h_word", "h_wdata", "h_rd", "h_rd_live", "swap"):
        getattr(dut, name).value = 0
    dut.take.value = (1 << int(dut.N.value)) - 1  # every entry's rule takes the type
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    dut.rst.value = 0


async def write(dut: Any, row: int, word: int, value: int) -> None:
    await FallingEdge(dut.clk)
    dut.h_wr.value, dut.h_row.value, dut.h_word.value, dut.h_wdata.value = 1, row, word, value
    await FallingEdge(dut.clk)
    dut.h_wr.value = 0


async def load(dut: Any, image: list[Entry]) -> None:
    """Into the shadow bank."""
    for row, (obid, valid, flow, slot) in enumerate(image):
        await write(dut, row, 0, obid)
        await write(dut, row, 1, control(valid, flow, slot))


async def swap(dut: Any) -> None:
    await FallingEdge(dut.clk)
    dut.swap.value = 1
    await FallingEdge(dut.clk)
    dut.swap.value = 0


async def read(dut: Any, row: int, word: int, live: bool) -> int:
    await FallingEdge(dut.clk)
    dut.h_rd.value, dut.h_row.value, dut.h_word.value, dut.h_rd_live.value = 1, row, word, live
    await FallingEdge(dut.clk)  # 1 cycle
    dut.h_rd.value = 0
    return int(dut.h_rdata.value)


async def look_up(dut: Any, obid: int, rng: random.Random) -> tuple[int, int, int, int, int]:
    """Stream the ID; hit, idx, flow, slot and match one cycle after its last byte. hit must be
    low in every cycle before that."""
    for mask, word, first, last in chunks(obid, rng):
        await FallingEdge(dut.clk)
        assert not int(dut.hit.value), "hit before the cycle after the last byte"
        dut.in_valid.value, dut.in_mask.value, dut.in_word.value = 1, mask, word
        dut.in_first.value, dut.in_last.value = int(first), int(last)
    await FallingEdge(dut.clk)
    dut.in_valid.value = dut.in_first.value = dut.in_last.value = 0
    got = (dut.hit, dut.hit_idx, dut.hit_flow, dut.hit_slot, dut.match)
    out = tuple(int(s.value) for s in got)
    await FallingEdge(dut.clk)
    assert not int(dut.hit.value), "hit lasts one cycle"
    return out  # type: ignore[return-value]


def image(n: int, rng: random.Random) -> list[Entry]:
    obids = rng.sample(range(1 << 32), n)  # distinct, as the host keeps them
    return [(o, rng.random() < 0.8, rng.randrange(16), rng.randrange(64)) for o in obids]


@cocotb.test()
async def ids_hit_their_entry_one_cycle_after_the_last_byte(dut: Any) -> None:
    await setup(dut)
    n = int(dut.N.value)
    rng = random.Random(1)
    img = image(n, rng)
    await load(dut, img)
    await swap(dut)
    for _ in range(300):
        row = rng.randrange(n)
        obid, valid, flow, slot = img[row]
        if rng.random() < 0.2:
            obid = rng.getrandbits(32)  # most likely in no entry
            row = next((i for i, e in enumerate(img) if e[0] == obid and e[1]), -1)
            valid = row >= 0
            flow, slot = (img[row][2], img[row][3]) if valid else (0, 0)
        hit, idx, f, s, match = await look_up(dut, obid, rng)
        if valid:
            assert (hit, idx, f, s, match) == (1, row, flow, slot, 1 << row)
        else:
            assert (hit, idx, f, s) == (0, 0, 0, 0)


@cocotb.test()
async def the_shadow_bank_goes_live_only_on_swap_and_the_old_one_is_kept(dut: Any) -> None:
    await setup(dut)
    n = int(dut.N.value)
    rng = random.Random(2)
    a, b = image(n, rng), image(n, rng)
    a = [(o, True, f, s) for o, _, f, s in a]
    b = [(o, True, f, s) for o, _, f, s in b]
    await load(dut, a)
    await swap(dut)
    await load(dut, b)  # into the shadow: A still decides
    assert (await look_up(dut, a[3][0], rng))[:2] == (1, 3)
    assert (await look_up(dut, b[3][0], rng))[0] == 0
    assert int(dut.live.value) == 1
    await swap(dut)
    assert int(dut.live.value) == 0
    assert (await look_up(dut, b[n - 1][0], rng))[:2] == (1, n - 1)
    assert (await look_up(dut, a[3][0], rng))[0] == 0
    # no copy: the shadow is A again, and the host reads either bank
    assert await read(dut, 3, 0, live=False) == a[3][0]
    assert await read(dut, 3, 0, live=True) == b[3][0]
    assert await read(dut, 5, 1, live=True) == control(True, b[5][2], b[5][3])


def live_rows(dut: Any) -> list[tuple[bool, int, int]]:
    """valid, flow and slot of every entry, from the live_ vectors."""
    valid, flow, slot = (int(s.value) for s in (dut.live_valid, dut.live_flow, dut.live_slot))
    return [
        (bool(valid >> i & 1), flow >> 4 * i & 15, slot >> 6 * i & 63)
        for i in range(int(dut.N.value))
    ]


@cocotb.test()
async def the_live_vectors_are_the_active_bank_rows(dut: Any) -> None:
    await setup(dut)
    n = int(dut.N.value)
    rng = random.Random(4)
    images = [image(n, rng) for _ in range(4)]
    await load(dut, images[0])
    await swap(dut)
    for active, shadow in itertools.pairwise(images):
        await load(dut, shadow)  # writing the shadow changes nothing live
        assert live_rows(dut) == [e[1:] for e in active]
        await swap(dut)
        await FallingEdge(dut.clk)
        assert live_rows(dut) == [e[1:] for e in shadow]


@cocotb.test()
async def the_hit_is_the_lowest_entry_whose_rule_takes_the_type(dut: Any) -> None:
    """One book, an entry per message type: take says which entries' rules take this message."""
    await setup(dut)
    n = int(dut.N.value)
    rng = random.Random(3)
    await load(dut, [(0xDEADBEEF, True, 1, 2), (0x1, True, 0, 0), (0xDEADBEEF, True, 3, 4)])
    await swap(dut)
    every = (1 << n) - 1
    for take, want in ((every, (1, 0, 1, 2, 0b101)), (every & ~1, (1, 2, 3, 4, 0b100))):
        dut.take.value = take
        assert await look_up(dut, 0xDEADBEEF, rng) == want
    dut.take.value = every & ~0b101  # neither rule takes it: no trigger
    assert (await look_up(dut, 0xDEADBEEF, rng))[0] == 0
    dut.take.value = every
    assert (await look_up(dut, 0x1, rng))[:2] == (1, 1)


@cocotb.test()
async def a_swap_in_the_last_byte_cycle_keeps_the_flow_and_slot_of_the_bank_compared(
    dut: Any,
) -> None:
    """The ID is compared with the old bank in its in_last cycle; the hit's flow and slot must
    come from that bank too, not from the one the swap just made live."""
    await setup(dut)
    await load(dut, [(0xCAFE, True, 5, 6)])
    await swap(dut)
    await load(dut, [(0xBEEF, True, 9, 10)])  # the shadow: another ID, other fields
    await FallingEdge(dut.clk)
    dut.in_valid.value, dut.in_mask.value, dut.in_word.value = 1, 0b1100, 0
    dut.in_first.value, dut.in_last.value = 1, 0
    await FallingEdge(dut.clk)
    dut.in_mask.value, dut.in_word.value, dut.in_first.value, dut.in_last.value = (
        0b0011,
        0xCAFE,
        0,
        1,
    )
    dut.swap.value = 1  # lands in the in_last cycle
    await FallingEdge(dut.clk)
    dut.in_valid.value = dut.in_last.value = dut.swap.value = 0
    got = tuple(int(x.value) for x in (dut.hit, dut.hit_idx, dut.hit_flow, dut.hit_slot))
    assert got == (1, 0, 5, 6)
    assert int(dut.live.value) == 0  # the swap did land


@cocotb.test()
async def take_counts_only_in_the_last_byte_cycle(dut: Any) -> None:
    await setup(dut)
    n = int(dut.N.value)
    await load(dut, [(0x01020304, True, 1, 1), (0x01020304, True, 2, 2)])
    await swap(dut)
    for early, late, want in ((0b01, 0b10, 1), (0b10, 0b01, 0), (0, 0b11, 0), (0b11, 0, None)):
        await FallingEdge(dut.clk)
        dut.take.value = early
        dut.in_valid.value, dut.in_mask.value, dut.in_word.value = 1, 0b1000, 0x01000000
        dut.in_first.value, dut.in_last.value = 1, 0
        await FallingEdge(dut.clk)
        dut.take.value = late
        dut.in_mask.value, dut.in_word.value, dut.in_first.value, dut.in_last.value = (
            0b0111,
            0x020304,
            0,
            1,
        )
        await FallingEdge(dut.clk)
        dut.in_valid.value = dut.in_last.value = 0
        hit, idx = int(dut.hit.value), int(dut.hit_idx.value)
        assert (hit, idx) == ((0, 0) if want is None else (1, want)), (early, late)
    dut.take.value = (1 << n) - 1


@pytest.mark.parametrize("n", [64, 8])
def test_obid_cam(n: int) -> None:
    run("obid_cam", __file__, {"N": n}, tag=f"n{n}")
