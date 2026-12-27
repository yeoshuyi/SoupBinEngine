"""cocotb tests for line_classify: on fuzzed match tables and frames it decides as the card's
receive routing does (sw.hal.match, which test_line_demux holds line_demux to), on the MAC's stream
with its FCS, and in time for the trigger."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from scapy.layers.inet import IP, TCP, UDP
from scapy.layers.l2 import Ether

from sw.hal.match import Entry, Fields, Key, pack_table, parse, route
from tb.lib.eth import with_fcs
from tb.lib.frames import HOST_MAC, beats, mixed
from tb.runner import run

ENTRIES, SINKS, HOST, HOT = 4, 2, 0, 1
# Cycles from the beat holding byte 37 to class_valid, and from a shorter frame's last beat.
LATENCY, SHORT_LATENCY = 1, 2
# The MAC's early window shows block 0 (bytes 0-7) at t0 and, for a lane-0 frame, its aligned
# stream has beat k at t0 + k + 1 (a lane-4 frame's one cycle later). The first Order Book ID
# (bytes 77-80 on the wire) is in the window from t0 + 9.
BYTE_37_BEAT, ID_BLOCK, LANE4_DELAY = 4, 9, 1


def _frame(rng: random.Random) -> bytes:
    """A frame without FCS, at least 38 bytes: mixed traffic, or one over a few field values that
    random tables are likely to hit."""
    if rng.random() < 0.4:
        while len(frame := mixed(rng)) < 38:
            pass
        return frame
    eth = Ether(
        dst=rng.choice([HOST_MAC, "ff:ff:ff:ff:ff:ff", "01:00:5e:01:01:01"]),
        src="02:00:00:00:00:02",
    )
    ip = IP(src="10.0.0.2", dst=rng.choice(["10.0.0.1", "239.1.1.1", "239.1.1.2"]))
    l4 = rng.choice([UDP, TCP])(sport=1, dport=rng.choice([31001, 31002, 5000]))
    return bytes(eth / ip / l4 / bytes(rng.randrange(0, 60))).ljust(60, b"\0")


def _entry(rng: random.Random) -> Entry:
    """A key matching some fields of a random frame, sometimes under partial masks."""
    f = parse(_frame(rng)).fields
    widths = {"dst_mac": 48, "ethertype": 16, "ip_proto": 8, "dst_ip": 32, "dst_port": 16}
    masks = {}
    for name, width in widths.items():
        if rng.random() < 0.25:
            full = (1 << width) - 1
            masks[name] = full if rng.random() < 0.8 else rng.getrandbits(width)
    key = Key(f, Fields(**masks), enable=rng.random() < 0.9)
    return Entry(key, rng.getrandbits(SINKS), mirror=rng.random() < 0.3)


async def _start(dut: Any) -> None:
    Clock(dut.clk, 10, unit="ns").start()
    dut.rst.value = 1
    dut.tvalid.value = 0
    dut.entries.value = 0
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst.value = 0


async def _play(
    dut: Any, frames: list[bytes], gap: float, rng: random.Random
) -> tuple[list[int], list[int], list[tuple[int, int, int, int]]]:
    """Drive the frames with their FCS and random gaps; return each frame's cycle of the beat
    holding byte 37, of its last beat, and each decision as (cycle, route, entry, hot)."""
    queue: list[tuple[int, int, bool, int] | None] = []
    for frame in frames:
        for k, (data, keep, last) in enumerate(beats(with_fcs(frame))):
            while rng.random() < gap:
                queue.append(None)
            queue.append((data, keep, last, k))
        queue += [None] * 2  # the deframer's minimum between frames
    at_37: list[int] = []
    at_last: list[int] = []
    decisions: list[tuple[int, int, int, int]] = []
    for cycle, item in enumerate(queue + [None] * 4):
        dut.tvalid.value = int(item is not None)
        if item is not None:
            data, keep, last, k = item
            dut.tdata.value, dut.tkeep.value, dut.tlast.value = data, keep, int(last)
            if k == BYTE_37_BEAT:
                at_37.append(cycle)
            if last:
                at_last.append(cycle)
        await Timer(1, unit="ns")
        if int(dut.class_valid.value):
            decisions.append(
                (
                    cycle,
                    int(dut.class_route.value),
                    int(dut.class_entry.value),
                    int(dut.class_hot.value),
                )
            )
        await FallingEdge(dut.clk)
    return at_37, at_last, decisions


@cocotb.test()
async def decides_as_the_receive_routing_on_random_tables(dut: Any) -> None:
    await _start(dut)
    rng = random.Random(21)
    seen: set[tuple[int, int]] = set()
    overlaps = 0
    for _ in range(60):
        table = [_entry(rng) for _ in range(ENTRIES)]
        dut.entries.value = pack_table(table)
        frames = [_frame(rng) for _ in range(25)]
        at_37, _, decisions = await _play(dut, frames, gap=0.15, rng=rng)
        want = []
        for frame in frames:
            sinks, entry = route(table, frame, HOST)
            want.append((sinks, entry, sinks >> HOT & 1))
            seen.add((entry, sinks >> HOT & 1))
            overlaps += sum(e.key.matches(parse(frame)) for e in table) > 1
        assert [d[1:] for d in decisions] == want
        assert [d[0] - b for d, b in zip(decisions, at_37, strict=True)] == [LATENCY] * len(frames)
    assert {e for e, _ in seen} == set(range(ENTRIES + 1)), "every entry and the default decided"
    assert {hot for _, hot in seen} == {0, 1}
    assert overlaps > 50, "the lowest of several matches had to be picked"


@cocotb.test()
async def the_lowest_matching_entry_decides(dut: Any) -> None:
    await _start(dut)
    table = [
        Entry(Key(enable=False), 0b10),
        Entry(Key(), 0b01),  # takes everything to the host
        Entry(Key(), 0b10),
        Entry(Key(), 0b10),
    ]
    dut.entries.value = pack_table(table)
    _, _, decisions = await _play(dut, [_frame(random.Random(22))], 0.0, random.Random(0))
    assert [d[1:] for d in decisions] == [(0b01, 1, 0)]


@cocotb.test()
async def decides_before_the_first_order_book_id(dut: Any) -> None:
    await _start(dut)
    frame = _frame(random.Random(23))
    table = [Entry(Key(), 1 << HOT), *[Entry(Key(enable=False))] * (ENTRIES - 1)]
    dut.entries.value = pack_table(table)
    at_37, _, decisions = await _play(dut, [frame], 0.0, random.Random(0))
    # beat 0 is driven in cycle 0, which is t0 + 1 for a lane-0 frame
    t_class = decisions[0][0] + 1
    assert at_37 == [BYTE_37_BEAT] and t_class == BYTE_37_BEAT + 1 + LATENCY
    assert t_class + LANE4_DELAY < ID_BLOCK, "both start lanes are decided in time"


@cocotb.test()
async def short_frames_are_decided_after_their_last_beat(dut: Any) -> None:
    """Runts, which never leave a MAC, still get one decision each, so the flags stay in step."""
    await _start(dut)
    dut.entries.value = pack_table([Entry(Key(enable=False))] * ENTRIES)
    rng = random.Random(24)
    frames = [bytes(rng.getrandbits(8) for _ in range(rng.randrange(1, 29))) for _ in range(40)]
    _, at_last, decisions = await _play(dut, frames, 0.0, rng)
    assert [d[1:] for d in decisions] == [(1 << HOST, ENTRIES, 0)] * len(frames)
    assert [d[0] - c for d, c in zip(decisions, at_last, strict=True)] == [SHORT_LATENCY] * 40


def test_line_classify() -> None:
    run(
        "line_classify",
        __file__,
        {"ENTRIES": ENTRIES, "SINKS": SINKS, "HOST_SINK": HOST, "HOT_SINK": HOT},
    )
