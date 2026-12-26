"""cocotb tests for retx_ring.

The test plays the stamper's output and the flow table's end of frame: beats with gaps and
back-pressure, at least one cycle without a transfer between frames, and frames that are kept
(tracked, committed, taking sequence space), or not (untracked, poisoned or cut, a pure ACK, too
long for a slot). A model of the ring says what each slot holds; head and oversize are compared on
every clock edge, each new slot's header is read as soon as head steps, and every slot a host may
take is read back at the end.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from sw.hal.flows import RETX_MAX, RETX_SLOT_BYTES, RETX_SLOTS, RetxFrame
from tb.runner import run

WORDS = RETX_SLOT_BYTES // 8
HEAD_EDGES, OVERSIZE_EDGES = 2, 1  # after the edge that takes the last beat


@dataclass
class Sent:
    data: bytes
    flow: int
    hot: bool
    tracked: bool = True
    commit: bool = True
    seq_adv: int = 1

    @property
    def qualifies(self) -> bool:
        return self.tracked and self.commit and self.seq_adv != 0


@dataclass
class Bench:
    dut: Any
    rng: random.Random
    edge: int = 0
    head: int = 0
    oversize: int = 0
    kept: list[RetxFrame] = field(default_factory=list)
    steps: dict[int, tuple[int, int]] = field(default_factory=dict)  # edge -> (head, oversize)
    reads: dict[int, int] = field(default_factory=dict)  # edge -> header word due on rd_data
    read_next: int | None = None  # slot whose header to read in the next cycle

    async def tick(self) -> None:
        """One clock edge with the inputs as they stand; returns at the falling edge after it."""
        dut = self.dut
        dut.rd_en.value = 0
        if self.read_next is not None:
            dut.rd_en.value = 1
            dut.rd_addr.value = self.read_next % RETX_SLOTS * WORDS
            self.reads[self.edge + 2] = self.kept[self.read_next].header()
            self.read_next = None
        await RisingEdge(dut.clk)
        self.edge += 1
        await ReadOnly()
        head, oversize = self.steps.pop(self.edge, (0, 0))
        self.head += head
        self.oversize += oversize
        assert int(dut.head.value) == self.head, f"head at edge {self.edge}"
        assert int(dut.oversize.value) == self.oversize, f"oversize at edge {self.edge}"
        if self.edge in self.reads:
            assert int(dut.rd_data.value) == self.reads.pop(self.edge), "header behind head"
        if head > 0:
            self.read_next = self.head - 1
        await FallingEdge(dut.clk)

    def quiet(self) -> None:
        """A cycle with no transfer: a gap, back-pressure, or both."""
        dut, rng = self.dut, self.rng
        valid = rng.random() < 0.5
        dut.s_tvalid.value = int(valid)
        dut.s_tready.value = 0 if valid else rng.getrandbits(1)
        dut.s_tdata.value = rng.getrandbits(64)
        dut.s_tkeep.value = rng.getrandbits(8)
        dut.s_tlast.value = rng.getrandbits(1)
        dut.from0.value = rng.getrandbits(1)
        dut.frm_end.value = 0
        dut.frm_commit.value = rng.getrandbits(1)
        dut.frm_seq_adv.value = rng.getrandbits(16)
        dut.frm_flow.value = rng.getrandbits(4)

    async def beat(self, frame: Sent, k: int) -> None:
        """Beat k of a frame, after any gaps."""
        dut, rng = self.dut, self.rng
        while rng.random() < 0.2:
            self.quiet()
            await self.tick()
        chunk = frame.data[8 * k : 8 * k + 8]
        last = 8 * k + 8 >= len(frame.data)
        junk = rng.randbytes(8 - len(chunk))
        dut.s_tvalid.value = 1
        dut.s_tready.value = 1
        dut.s_tdata.value = int.from_bytes(chunk + junk, "little")
        dut.s_tkeep.value = (1 << len(chunk)) - 1
        dut.s_tlast.value = int(last)
        dut.from0.value = int(frame.hot)
        dut.frm_end.value = int(last and frame.tracked)
        dut.frm_commit.value = int(frame.commit)
        dut.frm_seq_adv.value = frame.seq_adv
        dut.frm_flow.value = frame.flow

    async def send(self, frame: Sent) -> None:
        """A whole frame, then the one quiet cycle the MAC's start block always gives."""
        beats = (len(frame.data) + 7) // 8
        for k in range(beats):
            await self.beat(frame, k)
            if k == beats - 1 and frame.qualifies:
                taken = self.edge + 1
                if len(frame.data) > RETX_MAX:
                    self.steps[taken + OVERSIZE_EDGES] = (0, 1)
                else:
                    self.kept.append(RetxFrame(frame.flow, frame.hot, frame.data))
                    self.steps[taken + HEAD_EDGES] = (1, 0)
            await self.tick()
        self.quiet()
        await self.tick()

    async def idle(self, cycles: int = 4) -> None:
        for _ in range(cycles):
            self.quiet()
            await self.tick()

    async def read(self, address: int) -> int:
        dut = self.dut
        dut.rd_en.value = 1
        dut.rd_addr.value = address
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
        dut.rd_en.value = 0
        await RisingEdge(dut.clk)
        await ReadOnly()
        word = int(dut.rd_data.value)
        await FallingEdge(dut.clk)
        return word

    async def check_slot(self, n: int) -> None:
        """Frame n of the kept ones, read from its slot as the host reads it."""
        want = self.kept[n]
        base = n % RETX_SLOTS * WORDS
        assert await self.read(base) == want.header(), f"header of frame {n}"
        words = [await self.read(base + 1 + i) for i in range((len(want.data) + 7) // 8)]
        got = b"".join(w.to_bytes(8, "little") for w in words)[: len(want.data)]
        assert got == want.data, f"bytes of frame {n}"

    async def reset(self, line: bool = False, ring: bool = False, cycles: int = 2) -> None:
        self.dut.rst.value = int(line)
        self.dut.ring_rst.value = int(ring)
        for _ in range(cycles):
            self.quiet()
            if ring:
                self.steps[self.edge + 1] = (-self.head, -self.oversize)
            await self.tick()
        self.dut.rst.value = 0
        self.dut.ring_rst.value = 0


async def start(dut: Any, seed: int) -> Bench:
    Clock(dut.clk, 6206, unit="ps").start()
    for name in ("s_tvalid", "s_tready", "frm_end", "rd_en", "rd_addr"):
        getattr(dut, name).value = 0
    dut.rst.value = dut.ring_rst.value = 1
    await FallingEdge(dut.clk)
    for _ in range(3):
        await FallingEdge(dut.clk)
    dut.rst.value = dut.ring_rst.value = 0
    return Bench(dut, random.Random(seed))


def random_frame(rng: random.Random) -> Sent:
    length = rng.choice(
        (
            rng.randrange(1, 100),
            rng.randrange(54, RETX_MAX + 1),
            rng.randrange(RETX_MAX - 8, RETX_MAX + 9),
            rng.choice((RETX_MAX, RETX_MAX + 1, RETX_SLOT_BYTES, 8, 16)),
            rng.randrange(RETX_MAX + 1, 700),
        )
    )
    return Sent(
        data=rng.randbytes(length),
        flow=rng.randrange(16),
        hot=rng.random() < 0.5,
        tracked=rng.random() < 0.85,
        commit=rng.random() < 0.85,
        seq_adv=0 if rng.random() < 0.15 else rng.randrange(1, 1 << 16),
    )


@cocotb.test()
async def keeps_what_the_card_commits(dut: Any) -> None:
    bench = await start(dut, 170)
    for _ in range(900):
        await bench.send(random_frame(bench.rng))
    await bench.idle()
    assert len(bench.kept) > 2 * RETX_SLOTS and bench.oversize > 20, "wrapped, with long frames"
    # The slot written next may hold part of a frame that was not kept.
    for n in range(bench.head - RETX_SLOTS + 1, bench.head):
        await bench.check_slot(n)


@cocotb.test()
async def resets(dut: Any) -> None:
    bench = await start(dut, 171)
    rng = bench.rng

    def good(length: int = 100) -> Sent:
        return Sent(rng.randbytes(length), rng.randrange(16), True)

    for _ in range(3):
        await bench.send(good())
    await bench.send(good(RETX_MAX + 1))
    # A line reset in the middle of a frame: it is not kept, the next one is, in its slot.
    cut = good(200)
    for k in range(10):
        await bench.beat(cut, k)
        await bench.tick()
    await bench.reset(line=True)
    await bench.send(good(60))
    # A line reset in the last beat's cycle, or between it and the header word: the flow table
    # commits the frame regardless, so the ring keeps it.
    for edges in (0, 1, 2):
        late = good(16)
        await bench.beat(late, 0)
        await bench.tick()
        await bench.beat(late, 1)
        bench.kept.append(RetxFrame(late.flow, late.hot, late.data))
        bench.steps[bench.edge + 1 + HEAD_EDGES] = (1, 0)
        bench.dut.rst.value = int(edges == 0)
        await bench.tick()
        bench.dut.rst.value = 0
        for _ in range(edges - 1):
            bench.quiet()
            await bench.tick()
        if edges:
            await bench.reset(line=True, cycles=1)
        await bench.idle()
    await bench.send(good())
    await bench.idle()
    assert (bench.head, bench.oversize) == (8, 1), "counts keep through a line reset"
    for n in range(bench.head):
        await bench.check_slot(n)
    # The rings' reset clears the counts, not the RAM.
    old = bench.kept[1].header()
    await bench.reset(line=True, ring=True)
    assert await bench.read(WORDS) == old
    bench.kept.clear()
    await bench.send(good(248))
    await bench.idle()
    assert bench.head == 1
    await bench.check_slot(0)


def test_retx_ring() -> None:
    run("retx_ring", __file__)
