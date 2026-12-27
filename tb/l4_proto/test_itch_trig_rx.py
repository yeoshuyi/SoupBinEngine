"""cocotb tests for itch_trig_rx, behind the real eth_rx_deframe (itch_trig_harness): the Order
Book IDs, field records and MoldUDP64 events of random feed frames, against the card model
(sw/hal/mock_t2t.py), on both start lanes, with every message alignment.

Cycles are those the module header states, from the recorded early blocks and aligned beats: a
result comes with the block holding its last byte, or with the message's head if that is later (a
head is registered one cycle after the aligned beat with the type byte; the first message's one
cycle after block 8, and it also waits for the header in beat 7). On top of that the offsets to
the block are checked: none on lane 0 and for first messages, at most 1 for lane 4's other A, E,
C, D and P messages.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, Timer

from sw.hal.mock_t2t import feed_packet
from tb.lib import trig_feed as feed
from tb.lib.baser import ERROR, encode
from tb.lib.eth import LaneStream, with_fcs
from tb.runner import run

SOF_BEFORE_BLOCK0 = 2


@dataclass
class Frame:
    data: bytes  # without the FCS
    lane: int
    hot: bool = True
    good_fcs: bool = True
    cut: int | None = None  # blocks sent before an error block ends the frame
    arrival: dict[int, int] = field(default_factory=dict)  # block number -> cycle
    beats: list[int] = field(default_factory=list)  # the cycle of each aligned beat
    mold_next: int = 0  # the module's, once the frame is over
    packet: tuple[int, int] = (0, 0)  # and its pkt_seq and pkt_ts

    @property
    def shift(self) -> int:
        return self.lane // 4


class Bench:
    def __init__(self, dut: Any, frames: list[Frame]) -> None:
        self.dut, self.frames = dut, frames
        self.cycle = 0
        self.early = -1  # the frame in the early view
        self.aligned = 0  # the frame on the aligned stream
        self.class_due: bool | None = None
        self.ids: list[tuple[int, ...]] = []
        self.records: list[tuple[int, ...]] = []
        self.events: list[tuple[int, bool, int, int]] = []

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6206, unit="ps").start()
        dut.rst.value = 1
        dut.lock.value = 1
        dut.now.value = 0
        dut.in_blk_valid.value = dut.trig_class_valid.value = dut.trig_class_hot.value = 0
        dut.in_header.value = dut.in_payload.value = 0
        for _ in range(3):
            await FallingEdge(dut.clk)
        dut.rst.value = 0

    async def step(self, block: tuple[int, int] | None) -> None:
        dut = self.dut
        await FallingEdge(dut.clk)
        self.cycle += 1
        dut.now.value = self.cycle
        dut.in_blk_valid.value = int(block is not None)
        if block is not None:
            dut.in_header.value, dut.in_payload.value = block
        dut.trig_class_valid.value = int(self.class_due is not None)
        dut.trig_class_hot.value = int(bool(self.class_due))
        self.class_due = None
        await Timer(1, unit="ns")
        self.sample()

    def sample(self) -> None:
        dut = self.dut
        if int(dut.trig_early_valid.value):
            blk = int(dut.trig_early_blk.value)
            if blk == 0:
                if self.early >= 0:
                    self.frame_over()
                self.early += 1
            self.frames[self.early].arrival[blk] = self.cycle
        if int(dut.trig_rx_tvalid.value):
            f = self.frames[self.aligned]
            f.beats.append(self.cycle)
            if len(f.beats) == 5:  # the beat with byte 37: the class comes a cycle later
                self.class_due = f.hot
            if int(dut.trig_rx_tlast.value):
                self.aligned += 1
        if int(dut.in_valid.value):
            assert (int(dut.in_first.value), int(dut.in_last.value)) == (1, 1)
            assert int(dut.in_mask.value) == 0xF
            self.ids.append(
                (
                    self.cycle,
                    int(dut.in_word.value),
                    int(dut.in_kind.value),
                    int(dut.msg_type.value),
                    int(dut.msg_idx.value),
                    int(dut.msg_id_blk.value),
                    int(dut.msg_last_blk.value),
                )
            )
        if int(dut.rec_valid.value):
            names = "type idx side quantity price has_quantity has_price id_blk last_blk"
            self.records.append(
                (self.cycle, *(int(getattr(dut, f"rec_{n}").value) for n in names.split()))
            )
        if int(dut.mold_valid.value):
            dup, seq = bool(int(dut.mold_dup.value)), int(dut.mold_seq.value)
            self.events.append((self.cycle, dup, seq, int(dut.mold_ts.value)))

    def frame_over(self) -> None:
        f = self.frames[self.early]
        f.mold_next = int(self.dut.mold_next.value)
        f.packet = (int(self.dut.pkt_seq.value), int(self.dut.pkt_ts.value))

    async def play(self, rng: random.Random, gaps: float) -> None:
        for f in self.frames:
            stream = LaneStream()
            stream.add(with_fcs(f.data, f.good_fcs), f.lane, gap=rng.randrange(12, 28))
            blocks = stream.blocks()
            if f.cut is not None:
                start = stream.frames[0].start_char // 8
                error = encode(int.from_bytes(bytes([ERROR]) * 8, "little"), 255)
                blocks = [*blocks[: start + f.cut], error]
            for block in blocks:
                while rng.random() < gaps:
                    await self.step(None)
                await self.step(block)
        for _ in range(8):
            await self.step(None)
        self.frame_over()

    async def play_close(self, rng: random.Random, gaps: float) -> None:
        """Every frame in one stream, 5 to 11 idle characters apart (play's are 32 or more)."""
        stream = LaneStream()
        for f in self.frames:
            stream.add(with_fcs(f.data, f.good_fcs), f.lane, gap=rng.randrange(5, 12))
        for block in stream.blocks():
            while rng.random() < gaps:
                await self.step(None)
            await self.step(block)
        for _ in range(8):
            await self.step(None)
        self.frame_over()


def check(bench: Bench, gaps: float) -> Counter[tuple[int, str, str, int]]:
    """Compare everything with the model; returns the count of (lane, first or later, type,
    cycles after the block) seen for the Order Book IDs."""
    model = feed.Model()
    ids: list[tuple[int, ...]] = []
    records: list[tuple[int, ...]] = []
    events: list[tuple[bool, int, int]] = []
    first_events: list[int] = []  # the cycle each packet's first event is due
    offsets: Counter[tuple[int, str, str, int]] = Counter()
    packet: tuple[int, int] | None = None  # the last feed packet's sequence number and time
    for f in bench.frames:
        if f.cut is not None:
            continue
        if f.hot:
            evs, taken = model.on_frame(f.data)
        else:
            evs, taken = [], []
        t0 = f.arrival[0]
        if f.hot and feed_packet(f.data) is not None:
            packet = (int.from_bytes(f.data[52:60], "big"), t0 - SOF_BEFORE_BLOCK0)
        assert packet is None or f.packet == packet, (f.packet, packet, f.hot, f.data[:24].hex())
        if evs:
            first_events.append(f.beats[7] + 1)
            events += [(dup, seq, t0 - SOF_BEFORE_BLOCK0) for dup, seq in evs]
        for m in taken:
            first = m.index == 0
            id_blk = (m.id_end + 4 * f.shift) // 8
            head = f.arrival[8] + 1 if first else f.beats[m.at // 8] + 1
            if first:
                head = max(head, f.beats[7] + 1)  # the header: count and duplicates
            cycle = max(f.arrival[id_blk], head)
            late = cycle - f.arrival[id_blk]
            offsets[(f.lane, "first" if first else "later", chr(m.type), late)] += 1
            if not m.state:
                bound = 0 if first or f.lane == 0 else 1
                assert late <= bound, (f.lane, first, chr(m.type), late)
            elif first:
                assert late <= f.shift, (f.lane, late)
            else:
                assert late <= (1 if f.lane == 0 else 2), (f.lane, late)
            last_blk = 0 if m.state else (m.last + 4 * f.shift) // 8  # an O has no record
            ids.append((cycle, m.obid, m.kind, m.type, m.index, id_blk, last_blk))
            if not m.state:
                assert m.side is not None
                records.append(
                    (
                        max(f.arrival[last_blk], head) + 1,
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
        assert f.mold_next == model.mold_next, (f.mold_next, model.mold_next, f.data[52:62].hex())
    # msg_last_blk of an O message has no field behind it.
    seen = [i if i[3] != feed.ORDER_BOOK_STATE else i[:6] for i in bench.ids]
    want = [i if i[3] != feed.ORDER_BOOK_STATE else i[:6] for i in ids]
    compare("ids", seen, want)
    compare("records", bench.records, records)
    compare("events", [e[1:] for e in bench.events], events)
    starts = [
        c
        for i, (c, *_) in enumerate(bench.events)
        if i == 0 or bench.events[i - 1][3] != bench.events[i][3]
    ]
    compare("first event cycles", starts, first_events)
    return offsets


def compare(what: str, got: list[Any], want: list[Any]) -> None:
    bad = next((i for i, (g, w) in enumerate(zip(got, want, strict=False)) if g != w), None)
    if bad is not None:
        print(what, got[bad], want[bad], sep="\n")
    assert bad is None and len(got) == len(want), (
        what,
        len(got),
        len(want),
        bad,
        got[bad : bad + 3] if bad is not None else got[len(want) :][:3],
        want[bad : bad + 3] if bad is not None else want[len(got) :][:3],
    )


def random_frames(rng: random.Random, n: int, lanes: tuple[int, ...]) -> list[Frame]:
    frames: list[Frame] = []
    expected = 100
    for _ in range(n):
        messages = [feed.message(rng) for _ in range(rng.choice((1, 2, 3, 4, 6, 10)))]
        seq, count = feed.next_header(rng, expected, len(messages))
        data = feed.frame(feed.payload(seq, count, messages))
        hot = rng.random() > 0.04
        other = rng.random()
        if other < 0.02:  # not IPv4
            data, hot = data[:12] + b"\x86\xdd" + data[14:], False
        elif other < 0.10:
            data = not_a_packet(rng, data)
        if hot and feed_packet(data) is not None:
            expected = max(expected, seq + (count and min(count, len(messages))))
        frames.append(Frame(data, rng.choice(lanes), hot, good_fcs=rng.random() > 0.1))
    return frames


def not_a_packet(rng: random.Random, data: bytes) -> bytes:
    """The frame made one that neither the card nor its model reads as a feed packet, though the
    match table may still send it to the hot path: IPv4 options, TCP, a fragment or a VLAN tag."""
    how = rng.choice(("options", "tcp", "more fragments", "fragment offset", "vlan"))
    if how == "vlan":
        return data[:12] + b"\x81\x00\x00\x05" + data[12:]
    at, value = {
        "options": (14, 0x46),
        "tcp": (23, 6),
        "more fragments": (20, 0x20),
        "fragment offset": (21, 1 + rng.randrange(255)),
    }[how]
    return data[:at] + bytes([value]) + data[at + 1 :]


async def run_frames(
    dut: Any, frames: list[Frame], seed: int, gaps: float, close: bool = False
) -> Any:
    bench = Bench(dut, frames)
    await bench.start()
    await (bench.play_close if close else bench.play)(random.Random(seed), gaps)
    offsets = check(bench, gaps)
    return bench, offsets


@cocotb.test()
async def random_feed_without_gaps(dut: Any) -> None:
    rng = random.Random(553)
    _, offsets = await run_frames(dut, random_frames(rng, 1500, (0, 4)), 1, gaps=0.0)
    for key in sorted(offsets):
        dut._log.info("lane %d %s %s: %d cycles late, %d times", *key, offsets[key])
    later = {(lane, kind) for lane, which, kind, _ in offsets if which == "later"}
    assert later >= {(lane, k) for lane in (0, 4) for k in "AECDPO"}


@cocotb.test()
async def random_feed_with_gaps(dut: Any) -> None:
    rng = random.Random(554)
    await run_frames(dut, random_frames(rng, 800, (0, 4)), 2, gaps=0.15)


@cocotb.test()
async def every_alignment_of_every_type(dut: Any) -> None:
    """A second message of each type at every start alignment, on both lanes, behind a first one
    whose length sets it."""
    frames: list[Frame] = []
    rng = random.Random(555)
    seq = 1
    for kind in "AECDPO":
        for pad in range(8):
            for lane in (0, 4):
                first = b"T" + bytes(3 + pad)
                second = kind.encode() + rng.randbytes(feed.NEED[kind] - 1)
                frames.append(
                    Frame(feed.frame(feed.payload(seq, 3, [first, second, second])), lane)
                )
                seq += 3
    bench, _ = await run_frames(dut, frames, 3, gaps=0.0)
    seen = Counter(chr(i[3]) for i in bench.ids)
    assert seen == Counter({k: 32 for k in "AECDPO"}), seen


@cocotb.test()
async def the_first_message_of_every_type(dut: Any) -> None:
    rng = random.Random(556)
    frames = []
    seq = 1
    for kind in "AECDPO":
        for short in (0, 1):
            for lane in (0, 4):
                one = kind.encode() + rng.randbytes(feed.NEED[kind] - 1 - short)
                frames.append(Frame(feed.frame(feed.payload(seq, 1, [one])), lane))
                seq += 1
    bench, offsets = await run_frames(dut, frames, 4, gaps=0.0)
    assert len(bench.ids) == 12
    assert all(late == (lane == 4 and kind == "O") for lane, _, kind, late in offsets), offsets
    for f, got in zip(frames[::4], bench.ids[::2], strict=True):
        if f.lane == 0 and got[3] != feed.ORDER_BOOK_STATE:
            assert got[0] == f.arrival[0] + (80 if got[3] != ord("P") else 93) // 8


@cocotb.test()
async def zero_length_messages(dut: Any) -> None:
    """A message of length 0 takes a sequence number and gives nothing, wherever it is and at any
    alignment: the messages around it are found all the same. Each packet comes a second time, so
    all of it is duplicates, and a third time ahead, so it is a gap."""
    rng = random.Random(563)
    frames: list[Frame] = []
    seq = 1
    for pad in range(8):
        first = b"T" + bytes(3 + pad)
        a, e = (k.encode() + rng.randbytes(feed.NEED[k] - 1) for k in "AE")
        add = a.ljust(45, b"\0")
        for msgs in (
            [b"", a, e],
            [first, b"", a, b"", e],
            [first, a, b""],
            [b""],
            [first, b"", b"", add],
            [first, b"", b"", b"", add],
            [first, b"T", b"T", add],
        ):
            for lane in (0, 4):
                for start in (seq, seq, seq + len(msgs) + 1):
                    data = feed.frame(feed.payload(start, len(msgs), msgs))
                    frames.append(Frame(data, lane))
                seq += 2 * len(msgs) + 1
    bench, _ = await run_frames(dut, frames, 9, gaps=0.0)
    assert Counter(chr(i[3]) for i in bench.ids) == Counter({"A": 192, "E": 64})  # no duplicates
    assert frames[-1].mold_next == seq


@cocotb.test()
async def gap_duplicate_and_heartbeat_timing(dut: Any) -> None:
    """The first event of a packet is at t0 + 9 on lane 0 and t0 + 10 on lane 4, before the
    first message's match (t0 + 11 for an A E C D ID in block 10)."""
    rng = random.Random(557)
    frames = []
    for lane in (0, 4):
        msgs = [b"A" + rng.randbytes(44) for _ in range(3)]
        base = 1000 * (lane + 1)
        frames += [
            Frame(feed.frame(feed.payload(base, 3, msgs)), lane),
            Frame(feed.frame(feed.payload(base + 1, 3, msgs)), lane),  # 2 behind
            Frame(feed.frame(feed.payload(base + 50, 3, msgs)), lane),  # ahead
            Frame(feed.frame(feed.payload(base + 90, 0, [])), lane),  # a heartbeat ahead
            Frame(feed.frame(feed.payload(base + 80, 0, [])), lane),  # and one behind
            Frame(feed.frame(feed.payload(base + 90, 3, msgs)), lane, good_fcs=False),
        ]
    bench, _ = await run_frames(dut, frames, 5, gaps=0.0)
    for f in frames[1:4] + frames[7:10]:
        cycles = [e[0] for e in bench.events if e[3] == f.arrival[0] - SOF_BEFORE_BLOCK0]
        assert cycles[0] == f.arrival[0] + (9 if f.lane == 0 else 10), (f.lane, cycles)


@cocotb.test()
async def a_frame_cut_short_leaves_nothing_behind(dut: Any) -> None:
    rng = random.Random(558)
    frames = []
    seq = 1
    for cut in range(2, 18):
        for lane in (0, 4):
            msgs = [b"C" + rng.randbytes(57) for _ in range(2)]
            frames.append(Frame(feed.frame(feed.payload(seq, 2, msgs)), lane, cut=cut))
            after = [feed.message(rng) for _ in range(3)]
            seq += 10
            frames.append(Frame(feed.frame(feed.payload(seq, 3, after)), lane))
            seq += 3
    bench = Bench(dut, frames)
    await bench.start()
    await bench.play(random.Random(6), gaps=0.0)
    model = feed.Model()
    for f in frames[1::2]:
        _, taken = model.on_frame(f.data)
        t0 = f.arrival[0]
        end = max(f.arrival.values()) + 8
        got = [(i[1], i[4]) for i in bench.ids if t0 <= i[0] <= end]
        assert got == [(m.obid, m.index) for m in taken], (got, taken)


@cocotb.test()
async def frames_close_together(dut: Any) -> None:
    rng = random.Random(559)
    await run_frames(dut, random_frames(rng, 1200, (0, 4)), 7, gaps=0.0, close=True)


@cocotb.test()
async def frames_close_together_with_gaps(dut: Any) -> None:
    rng = random.Random(562)
    await run_frames(dut, random_frames(rng, 600, (0, 4)), 8, gaps=0.15, close=True)


@cocotb.test()
async def pkt_ts_and_seq_hold_over_other_frames(dut: Any) -> None:
    rng = random.Random(560)
    msgs = [b"A" + rng.randbytes(44)]
    frames = []
    for lane in (0, 4):
        base = 1 + 100 * lane
        other = feed.frame(feed.payload(base + 50, 1, msgs))
        frames.append(Frame(feed.frame(feed.payload(base, 1, msgs)), lane))
        frames.append(Frame(other, lane, hot=False))
        frames.append(Frame(other[:12] + b"\x86\xdd" + other[14:], lane, hot=False))
        frames += [Frame(not_a_packet(rng, other), lane) for _ in range(12)]
    await run_frames(dut, frames, 10, gaps=0.0)
    for first in (0, len(frames) // 2):
        want = (1 + 100 * frames[first].lane, frames[first].arrival[0] - SOF_BEFORE_BLOCK0)
        got = {f.packet for f in frames[first : first + len(frames) // 2]}
        assert got == {want}, (got, want)


async def short_o_then_a(dut: Any, gaps: float) -> None:
    """`[T, O, A]` on one book, for T and O of every length around their limits, on both lanes:
    the A is compared q//8 - p//8 cycles after the O, p and q being their type bytes' offsets (as
    few as 1); with gaps between blocks, still at least 1."""
    rng = random.Random(561)
    book = (0x01020304).to_bytes(4, "big")
    frames: list[Frame] = []
    shapes: list[tuple[int, int]] = []  # (p, q)
    for lane in (0, 4):
        for first in range(4, 12):
            for size in range(9, 30):
                o = b"O" + bytes(4) + book + bytes(size - 9)
                a = b"A" + bytes(12) + book + rng.randbytes(45 - 17)
                data = feed.payload(1 + 3 * len(frames), 3, [b"T" + bytes(first - 1), o, a])
                frames.append(Frame(feed.frame(data), lane))
                p = 64 + first + 2
                shapes.append((p, p + size + 2))
    bench, _ = await run_frames(dut, frames, 11, gaps=gaps)
    assert [chr(i[3]) for i in bench.ids] == ["O", "A"] * len(frames)
    closest = {0: 99, 4: 99}
    for k, (f, (p, q)) in enumerate(zip(frames, shapes, strict=True)):
        apart = bench.ids[2 * k + 1][0] - bench.ids[2 * k][0]
        closest[f.lane] = min(closest[f.lane], apart)
        if gaps:
            assert apart >= 1, (f.lane, p, q, apart)
        else:
            assert apart == q // 8 - p // 8, (f.lane, p, q, apart)
    assert closest == {0: 1, 4: 1}, closest


@cocotb.test()
async def a_short_o_before_a_message_on_its_book(dut: Any) -> None:
    await short_o_then_a(dut, gaps=0.0)


@cocotb.test()
async def a_short_o_before_a_message_with_gaps(dut: Any) -> None:
    await short_o_then_a(dut, gaps=0.2)


def test_itch_trig_rx() -> None:
    run(
        "itch_trig_harness",
        __file__,
        extra_sources=[Path(__file__).with_name("itch_trig_harness.sv")],
    )
