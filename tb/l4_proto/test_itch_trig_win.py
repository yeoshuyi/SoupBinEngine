"""cocotb tests for itch_trig_win, with the early window and msg_head's heads driven directly:
every type at every alignment on both start lanes, with and without gaps between blocks, short
messages, messages past the count and duplicates, against the model's tapped fields.

A block n of a frame with start lane 4 * s holds frame bytes 8n - 4s on. Its aligned beat j
comes a cycle after block j + s. Drive heads with that beat and msgs through the previous beat.
The window registers each selected head internally.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, Timer

from tb.lib import trig_feed as feed
from tb.runner import run

FIRST_AT = 64  # the first message's type byte, behind the headers


@dataclass
class Cycle:
    block: int | None = None
    heads: tuple[tuple[int, int, int], ...] = ()  # (frame offset, length, type byte)


def layout(messages: list[bytes]) -> tuple[bytes, list[int]]:
    data = feed.frame(feed.payload(1, len(messages), messages))
    at, offset = [], 62
    for m in messages:
        at.append(offset + 2)
        offset += 2 + len(m)
    return data, at


class Bench:
    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.cycle = 0
        self.ids: list[tuple[int, ...]] = []
        self.records: list[tuple[int, ...]] = []
        self.prev = 0

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6206, unit="ps").start()
        dut.rst.value = 1
        dut.early_valid.value = dut.early_bytes.value = dut.early_prev.value = 0
        dut.early_blk.value = dut.early_shift.value = 0
        dut.head_valid.value = dut.head_pos.value = dut.head_len.value = dut.head_byte.value = 0
        dut.msgs.value = dut.count.value = dut.dup_msgs.value = 0
        for _ in range(3):
            await FallingEdge(dut.clk)
        dut.rst.value = 0

    async def frame(
        self,
        rng: random.Random,
        messages: list[bytes],
        shift: int,
        count: int,
        dup: int,
        gaps: float,
        cut: int | None = None,
    ) -> None:
        """Play a frame and check what comes of it against the model; `cut` stops it after that
        many blocks, and then nothing is checked."""
        dut = self.dut
        data, ats = layout(messages)
        nblocks = (len(data) + 4 + 4 * shift) // 8 + 1
        padded = bytes(4 * shift) + data + bytes(8 * nblocks)
        cycles: list[Cycle] = []
        arrival: list[int] = []
        for n in range(nblocks if cut is None else cut):
            while rng.random() < gaps:
                cycles.append(Cycle())
            arrival.append(len(cycles))
            cycles.append(Cycle(block=n))
        cycles += [Cycle() for _ in range(8)]

        def beat(j: int) -> int:
            return arrival[j + shift] + 1 if j + shift < len(arrival) else len(cycles)

        heads: dict[int, list[tuple[int, int, int]]] = {}
        for at, m in zip(ats, messages, strict=True):
            heads.setdefault(beat(at // 8), []).append((at, len(m), m[0]))
        framed = [beat((at - 1) // 8) + 1 for at in ats]  # when msgs counts each record

        header = beat(7) if len(arrival) > 7 + shift else len(cycles)
        start = self.cycle
        self.ids.clear()
        self.records.clear()
        for c, now in enumerate(cycles):
            await FallingEdge(dut.clk)
            self.cycle += 1
            if c == header:  # the MoldUDP64 header's beat: its count and duplicates hold from here
                dut.count.value, dut.dup_msgs.value = count, dup
            dut.early_valid.value = int(now.block is not None)
            dut.early_prev.value = self.prev
            if now.block is not None:
                word = int.from_bytes(padded[8 * now.block : 8 * now.block + 8], "little")
                dut.early_bytes.value, dut.early_blk.value = word, now.block
                dut.early_shift.value = shift
                self.prev = word
            here = heads.get(c, [])[:2]
            dut.head_valid.value = (1 << len(here)) - 1
            dut.head_pos.value = sum(h[0] << 16 * i for i, h in enumerate(here))
            dut.head_len.value = sum(h[1] << 16 * i for i, h in enumerate(here))
            dut.head_byte.value = sum(h[2] << 8 * i for i, h in enumerate(here))
            dut.msgs.value = sum(1 for f in framed if f <= c)
            await Timer(1, unit="ns")
            self.sample(start)
        if cut is None:
            self.check(data, ats, shift, count, dup, arrival, beat)

    def sample(self, start: int) -> None:
        dut = self.dut
        c = self.cycle - start - 1
        if int(dut.cam_valid.value):
            names = "cam_word cam_kind msg_type msg_idx msg_id_blk"
            self.ids.append((c, *(int(getattr(dut, n).value) for n in names.split())))
        if int(dut.rec_valid.value):
            names = "type idx side quantity price has_quantity has_price id_blk last_blk"
            self.records.append((c, *(int(getattr(dut, f"rec_{n}").value) for n in names.split())))

    def check(
        self,
        data: bytes,
        ats: list[int],
        shift: int,
        count: int,
        dup: int,
        arrival: list[int],
        beat: Any,
    ) -> None:
        _, every = feed.Model().on_frame(data)
        ids: list[tuple[int, ...]] = []
        records: list[tuple[int, ...]] = []
        for m in every:
            if not dup <= m.index < count:
                continue
            id_blk = (m.id_end + 4 * shift) // 8
            head = arrival[8] + 1 if m.index == 0 else beat(m.at // 8) + 1
            if m.index == 0:
                head = max(head, beat(7) + 1)
            ids.append((max(arrival[id_blk], head), m.obid, m.kind, m.type, m.index, id_blk))
            if not m.state:
                last_blk = (m.last + 4 * shift) // 8
                records.append(
                    (
                        max(arrival[last_blk], head) + 1,
                        m.type,
                        m.index,
                        m.side,
                        m.quantity or 0,
                        (m.price or 0) & 0xFFFFFFFF,
                        int(m.quantity is not None),
                        int(m.price is not None),
                        id_blk,
                        last_blk,
                    )
                )
        assert self.ids == ids, (shift, count, dup, self.ids, ids)
        assert self.records == records, (shift, count, dup, self.records, records)
        for m, got in zip([m for m in every if dup <= m.index < count], self.ids, strict=True):
            late = got[0] - arrival[(m.id_end + 4 * shift) // 8]
            if not m.state:
                assert late <= (0 if m.index == 0 else shift), (shift, m.index, chr(m.type), late)


@cocotb.test()
async def every_type_at_every_alignment(dut: Any) -> None:
    rng = random.Random(1)
    bench = Bench(dut)
    await bench.start()
    seen: Counter[tuple[int, str, int]] = Counter()
    for kind in "AECDPO":
        for pad in range(8):
            for shift in (0, 1):
                first = b"T" + bytes(3 + pad)
                second = kind.encode() + rng.randbytes(feed.NEED[kind] - 1)
                await bench.frame(rng, [first, second, second], shift, 3, 0, gaps=0.0)
                assert len(bench.ids) == 2
                seen.update((shift, kind, (FIRST_AT + len(first) + 2) % 8) for _ in bench.ids[:1])
    assert len(seen) == 6 * 8 * 2, len(seen)


@cocotb.test()
async def random_frames_with_counts_duplicates_and_gaps(dut: Any) -> None:
    rng = random.Random(2)
    bench = Bench(dut)
    await bench.start()
    for k in range(600):
        messages = [feed.message(rng) for _ in range(rng.choice((1, 2, 3, 5, 9)))]
        n = len(messages)
        count = n if rng.random() < 0.7 else rng.randrange(0, n + 1)
        dup = 0 if rng.random() < 0.7 else rng.choice((rng.randrange(n + 1), 0xFFFF))
        await bench.frame(rng, messages, rng.randrange(2), count, dup, gaps=0.2 * (k % 2))


@cocotb.test()
async def the_first_message_of_every_type_short_and_whole(dut: Any) -> None:
    rng = random.Random(3)
    bench = Bench(dut)
    await bench.start()
    for kind in "AECDPO":
        for short in (0, 1):
            for shift in (0, 1):
                one = kind.encode() + rng.randbytes(feed.NEED[kind] - 1 - short)
                await bench.frame(rng, [one], shift, 1, 0, gaps=0.0)
                assert len(bench.ids) == 1 - short, (kind, short, shift, bench.ids)


@cocotb.test()
async def a_cut_frame_leaves_nothing_behind(dut: Any) -> None:
    rng = random.Random(4)
    bench = Bench(dut)
    await bench.start()
    for cut in range(1, 18):
        for shift in (0, 1):
            msgs = [b"C" + rng.randbytes(57) for _ in range(2)]
            await bench.frame(rng, msgs, shift, 2, 0, gaps=0.0, cut=cut)
            after = [feed.message(rng) for _ in range(3)]
            await bench.frame(rng, after, shift, 3, 0, gaps=0.0)


def test_itch_trig_win() -> None:
    run("itch_trig_win", __file__)
