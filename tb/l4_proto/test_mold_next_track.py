"""cocotb tests for mold_next_track against the card model's MoldUDP64 rules
(sw/hal/mock_t2t.py): packets in order, behind, ahead, heartbeats, counts below the messages
they hold and sequence numbers far apart, with the message count rising in steps of any size.
Each event's cycle and mold_next's are checked."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, Timer

from tb.lib import trig_feed as feed
from tb.runner import run

Event = tuple[int, bool, int, int]  # cycle, duplicate, sequence, time


class Bench:
    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.cycle = 0
        self.events: list[Event] = []

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6206, unit="ps").start()
        dut.rst.value = 1
        dut.hdr_valid.value = dut.hdr_seq.value = dut.hdr_count.value = 0
        dut.hdr_ts.value = dut.msgs.value = 0
        for _ in range(3):
            await FallingEdge(dut.clk)
        dut.rst.value = 0

    async def step(self, msgs: int, header: tuple[int, int, int] | None = None) -> None:
        """One cycle with `msgs` messages framed, and a header (sequence, count, time) if any."""
        dut = self.dut
        await FallingEdge(dut.clk)
        self.cycle += 1
        dut.msgs.value = msgs
        dut.hdr_valid.value = int(header is not None)
        if header is not None:
            dut.hdr_seq.value, dut.hdr_count.value, dut.hdr_ts.value = header
        await Timer(1, unit="ns")
        if int(dut.mold_valid.value):
            self.events.append(
                (
                    self.cycle,
                    bool(int(dut.mold_dup.value)),
                    int(dut.mold_seq.value),
                    int(dut.mold_ts.value),
                )
            )


async def packet(
    bench: Bench, model: feed.Model, rng: random.Random, seq: int, count: int, n: int, ts: int
) -> None:
    """One packet of n messages through both, checked."""
    dut = bench.dut
    before = int(dut.mold_next.value)
    assert before == model.mold_next
    messages = [b"T" + bytes(4)] * n
    events, _ = model.on_frame(feed.frame(feed.payload(seq, count, messages)))
    bench.events.clear()
    await bench.step(0, (seq, count, ts))
    h = bench.cycle
    framed, steps = 0, []
    while framed < n:
        framed = min(n, framed + rng.choice((0, 1, 1, 2)))
        await bench.step(framed)
        steps.append(framed)
    for _ in range(n + 3):  # the run of duplicates drains
        await bench.step(n)
        steps.append(n)
    assert (int(dut.pkt_seq.value), int(dut.pkt_count.value)) == (seq, count)

    want: list[Event] = []
    last = h
    for i, (dup, number) in enumerate(events):
        if count == 0:
            cycle = h + 1
        else:  # one a cycle, from the cycle its message is framed
            framed_at = next(h + 1 + k for k, got in enumerate(steps) if got > i)
            cycle = max(framed_at, last + 1)
        last = cycle
        want.append((cycle, dup, number, ts))
    assert bench.events == want, (seq, count, n, before, bench.events[:4], want[:4])
    assert int(dut.mold_next.value) == model.mold_next, (seq, count, n, before)
    await bench.step(0)


@cocotb.test()
async def random_packets_match_the_model(dut: Any) -> None:
    rng = random.Random(553)
    bench = Bench(dut)
    await bench.start()
    model = feed.Model()
    seen = {"dup": 0, "gap": 0, "heartbeat gap": 0, "all duplicates": 0}
    expected = 1
    for k in range(1500):
        n = rng.choice((1, 2, 3, 5, 12))
        seq, count = feed.next_header(rng, expected, n)
        behind = model.mold_next - seq
        seen["dup"] += 0 < behind < n and count > behind
        seen["all duplicates"] += behind >= n and count > 0
        seen["gap"] += bool(model.mold_next) and seq > model.mold_next and count > 0
        seen["heartbeat gap"] += bool(model.mold_next) and seq > model.mold_next and count == 0
        await packet(bench, model, rng, seq, count, n if count else 0, 1000 + k)
        expected = max(expected, seq + min(count, n))
    assert all(v >= 5 for v in seen.values()), seen


@cocotb.test()
async def first_packet_heartbeats_and_far_numbers(dut: Any) -> None:
    rng = random.Random(1)
    bench = Bench(dut)
    await bench.start()
    model = feed.Model()
    big = 1 << 63
    for seq, count, n in (
        (70_000, 0, 0),  # the first heartbeat sets mold_next with no gap
        (70_000, 3, 3),
        (1, 4, 4),  # 70002 behind: more than 16 bits, all duplicates
        (4_465, 2, 2),  # 65538 behind
        (70_002, 3, 3),  # one duplicate
        (big, 2, 2),
        (big + 2, 1, 1),
        (5, 0, 0),  # a heartbeat behind says nothing
        (big + 3, 0, 0),
        (big + 4, 0, 0),
        ((1 << 64) - 8, 3, 3),
    ):
        await packet(bench, model, rng, seq, count, n, seq & 0xFFFF)


@cocotb.test()
async def the_first_packet_is_taken_as_it_comes(dut: Any) -> None:
    rng = random.Random(2)
    bench = Bench(dut)
    await bench.start()
    model = feed.Model()
    await packet(bench, model, rng, 500, 3, 3, 1)
    assert model.mold_next == 503


@cocotb.test()
async def a_new_header_drops_what_is_left(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()
    await bench.step(0, (100, 8, 1))
    await bench.step(8)
    for _ in range(10):
        await bench.step(8)
    await bench.step(0, (100, 8, 2))  # all duplicates
    await bench.step(8)
    await bench.step(8)
    bench.events.clear()
    await bench.step(0, (108, 2, 3))
    await bench.step(2)
    await bench.step(2)
    assert [e for e in bench.events if e[3] == 3] == []
    assert int(bench.dut.mold_next.value) == 110


def test_mold_next_track() -> None:
    run("mold_next_track", __file__)
