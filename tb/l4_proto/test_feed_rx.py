"""cocotb tests for feed_rx: frames as the NIC's hot receive port gives them, the feed of three
MoldUDP64 sessions (one not in the session table) mixed with TCP and other frames that are not
UDP, some with a bad FCS, with gaps between beats. The log of events and records equals the host
software's reading of the same frames (sw/proto and the sequence model), the card model reads the
same trigger fields, and each event comes 4 cycles after the beat with the MoldUDP64 header's last
byte."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.proto.moldudp64 import Packet
from tb.l4_proto.test_mold_hdr_tap import PERIOD_PS, now
from tb.lib.feed_log import Line, Sent, check_card, expected, feed_frames, is_udp, other_traffic
from tb.lib.itch_taps import read_slot
from tb.lib.mold_rx import Event, Tracker
from tb.runner import run

S = 4
SESSIONS = [("SYNTH00001", True, 0), ("SYNTH00002", False, 1)]  # (name, learn, expected)
UNKNOWN_SESSION = "SYNTH00003"
MOLD_HEADER_END = 14 + 20 + 8 + 20 - 1  # frame offset of the header's last byte


def name_of(session: str) -> bytes:
    return Packet(session, 1).encode()[:10]


async def write_sessions(dut: Any, tracker: Tracker) -> None:
    for idx, (session, learn, exp) in enumerate(SESSIONS):
        await FallingEdge(dut.clk)
        dut.h_wr.value, dut.h_idx.value = 1, idx
        dut.h_name.value = int.from_bytes(name_of(session), "big")
        dut.h_expected.value, dut.h_valid.value, dut.h_learn.value = exp, 1, learn
        tracker.write(idx, name_of(session), exp, True, learn)
    await FallingEdge(dut.clk)
    dut.h_wr.value = 0


async def watch(dut: Any, got: list[tuple[int, Line]], flags: list[str]) -> None:
    while True:
        await RisingEdge(dut.clk)  # these depend on the cycle's inputs: read before the edge
        if int(dut.lost.value) or int(dut.dropped.value):
            flags.append(f"lost or dropped@{now()}")
        if int(dut.error.value) and int(dut.s_axis_tvalid.value):
            flags.append(f"error@{now()}")
        await FallingEdge(dut.clk)
        if int(dut.ev_valid.value):
            event = Event(
                int(dut.ev.value),
                int(dut.ev_sess.value),
                int(dut.ev_seq.value),
                int(dut.ev_count.value),
                int(dut.ev_skip.value),
                int(dut.ev_gap_first.value),
                int(dut.ev_gap_count.value),
            )
            got.append((now(), event))
        v = int(dut.m_valid.value)
        for k in range(2):
            if v >> k & 1:
                got.append((now(), read_slot(dut, k)))


async def drive(dut: Any, rng: random.Random, sent: Sent, gaps: float) -> list[int]:
    """Streams one frame (FCS stripped, tuser on the last beat if bad); the cycle of each beat."""
    cycles = []
    nbeats = (len(sent.frame) + 7) // 8
    for k in range(nbeats):
        while rng.random() < gaps:
            dut.s_axis_tvalid.value = 0
            await RisingEdge(dut.clk)
            await FallingEdge(dut.clk)
        data = sent.frame[8 * k : 8 * k + 8]
        dut.s_axis_tdata.value = int.from_bytes(data.ljust(8, b"\xee"), "little")
        dut.s_axis_tkeep.value = (1 << len(data)) - 1
        last = k == nbeats - 1
        dut.s_axis_tlast.value = int(last)
        dut.s_axis_tuser.value = int(last and sent.bad)
        dut.s_axis_tvalid.value = 1
        cycles.append(now())
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
    dut.s_axis_tvalid.value = dut.s_axis_tlast.value = dut.s_axis_tuser.value = 0
    return cycles


@cocotb.test()
async def the_log_equals_the_host_reading(dut: Any) -> None:
    rng = random.Random(40)
    Clock(dut.clk, PERIOD_PS, unit="ps").start()
    for name in ("s_axis_tvalid", "s_axis_tlast", "s_axis_tuser", "s_axis_tdata", "s_axis_tkeep"):
        getattr(dut, name).value = 0
    for name in ("h_wr", "h_idx", "h_name", "h_expected", "h_valid", "h_learn", "h_rd_idx"):
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    tracker = Tracker(S)
    await write_sessions(dut, tracker)

    feeds = [feed_frames(s, 1500, n) for s, n in enumerate([*(n for n, _, _ in SESSIONS)])]
    feeds.append(feed_frames(9, 200, UNKNOWN_SESSION))
    frames: list[Sent] = []
    while any(feeds):
        roll = rng.random()
        if roll < 0.2:
            frames.append(Sent(other_traffic(rng), rng.random() < 0.05))
            continue
        feed = rng.choice([f for f in feeds if f])
        frames.append(Sent(feed.pop(0), rng.random() < 0.03))

    got: list[tuple[int, Line]] = []
    flags: list[str] = []
    cocotb.start_soon(watch(dut, got, flags))
    header_beats = []
    for sent in frames:
        cycles = await drive(dut, rng, sent, gaps=0.15)
        if is_udp(sent.frame):
            header_beats.append(cycles[MOLD_HEADER_END // 8])
        for _ in range(rng.choice([1, 1, 2, 5])):  # frames are a cycle or more apart
            await RisingEdge(dut.clk)
            await FallingEdge(dut.clk)
    await ClockCycles(dut.clk, 10)

    want = list(expected(frames, tracker))
    log = [line for _, line in got]
    bad = next((i for i, (g, w) in enumerate(zip(log, want, strict=False)) if g != w), None)
    assert bad is None and len(log) == len(want), (bad, len(log), len(want))
    assert flags == [], flags[:5]
    events = [c for c, line in got if isinstance(line, Event)]
    assert events == [b + 4 for b in header_beats], "each event 4 cycles after the header"
    assert {e.ev for e in want if isinstance(e, Event)} >= {0, 1, 2, 4, 5, 6}, "event kinds"
    assert check_card(frames, log) == sum(1 for w in want if not isinstance(w, Event))


def test_feed_rx() -> None:
    run("feed_rx", __file__, {"S": S})
