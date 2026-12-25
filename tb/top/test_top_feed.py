"""The SGX feed decode on the card's feed port: the per-message decode log equals the host
software's reading of the same frames (sw/proto and the MoldUDP64 sequence model), and the card
model reads the same trigger fields.

- top_feed (nic_core with feed_rx on hot_rx[FEED_PORT]), FEED_PORT 0 and 1, a cable between the
  cages: the host sends a synthetic feed out of the other port, mixed with session TCP and other
  frames; the match table sends the feed to the hot path. The hot path must decode exactly the feed.
- sim_wrap_feed (the same decode behind plain AXI-Stream ports), FEED_PORT 0 and 1: at least a
  million synthetic messages of three sessions (one not in the session table) with gaps,
  duplicates, reordering and heartbeats, some frames with a bad FCS, mixed with TCP and other
  frames on the feed port and with another feed on the other port, which must not be decoded. The
  testbench replays the beats from a file and writes the log, so this runs at simulator speed.
"""

from __future__ import annotations

import os
import random
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.match import route
from sw.hal.nic import HOST_SINK, Nic
from sw.pktio.feed import feed_entry
from sw.pktio.port import FramePort
from sw.proto.moldudp64 import Packet
from tb.lib.feed_log import Line, Sent, check_card, expected, feed_frames, other_traffic
from tb.lib.itch_taps import Rec, read_slot
from tb.lib.mold_rx import EV_DUP, EV_END, EV_GAP, EV_NEW, EV_UNKNOWN, Event, Tracker
from tb.lib.nic_bench import start_nic_core
from tb.runner import ROOT, run
from tools.synth_titan_feed.feed import Config

S = 4
SESSIONS = [("SYNTH00001", True, 0), ("SYNTH00002", False, 1)]  # (name, learn, expected)
GROUP, UDP_PORT = Config.group, Config.port
MESSAGES = int(os.environ.get("FEED_MESSAGES", "1000000"))  # for the long run, at least
H_PORTS = ("h_wr", "h_idx", "h_name", "h_expected", "h_valid", "h_learn", "h_rd_idx")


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


def first_difference(got: list[Line], want: list[Line]) -> str | None:
    bad = next((i for i, (g, w) in enumerate(zip(got, want, strict=False)) if g != w), None)
    if bad is None and len(got) == len(want):
        return None
    at = bad if bad is not None else min(len(got), len(want))
    return f"line {at} of {len(got)} (want {len(want)}): {got[at : at + 2]} != {want[at : at + 2]}"


def kinds(log: list[Line]) -> set[int]:
    return {e.ev for e in log if isinstance(e, Event)}


# ---------------------------------------------------------------------- top_feed (the NIC path)


async def watch(dut: Any, got: list[Line], flags: list[str]) -> None:
    while True:
        await RisingEdge(dut.clk)
        if int(dut.lost.value) or int(dut.dropped.value):
            flags.append("lost or dropped")
        if int(dut.error.value) and int(dut.hot_rx_tvalid.value) >> int(dut.FEED_PORT.value) & 1:
            flags.append("error")
        await FallingEdge(dut.clk)
        if int(dut.ev_valid.value):
            got.append(
                Event(
                    int(dut.ev.value),
                    int(dut.ev_sess.value),
                    int(dut.ev_seq.value),
                    int(dut.ev_count.value),
                    int(dut.ev_skip.value),
                    int(dut.ev_gap_first.value),
                    int(dut.ev_gap_count.value),
                )
            )
        v = int(dut.m_valid.value)
        for k in range(2):
            if v >> k & 1:
                got.append(read_slot(dut, k))


@cocotb.test()
async def the_card_decodes_exactly_the_feed(dut: Any) -> None:
    feed_port = int(dut.FEED_PORT.value)
    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)
    tracker = Tracker(S)
    await write_sessions(dut, tracker)
    rng = random.Random(40 + feed_port)
    feed = feed_frames(feed_port, 400, SESSIONS[0][0])
    rule = feed_entry(GROUP, UDP_PORT)
    sent: list[bytes] = []
    for frame in feed:
        while rng.random() < 0.3:
            other = other_traffic(rng)
            sinks, _ = route([rule], other, HOST_SINK)
            if sinks == 1 << HOST_SINK:  # left to the host by the feed rule
                sent.append(other)
        sent.append(frame)
    got: list[Line] = []
    flags: list[str] = []
    cocotb.start_soon(watch(dut, got, flags))

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait = resume(_wait)

    @bridge
    def host() -> int:
        nic = Nic(bus)
        nic.set_match(feed_port, 0, rule)
        out, into = FramePort(nic, 1 - feed_port), FramePort(nic, feed_port)
        received = 0
        for frame in sent:
            while not out.send([frame]):
                received += len(into.receive())
            received += len(into.receive())
        for _ in range(40):
            wait(300)
            received += len(into.receive())
            if received == len(sent):
                break
        assert nic.counters(feed_port).rx_drops == 0
        return received

    received = await host()
    await ClockCycles(dut.clk, 20)
    assert received == len(sent), "the host ring got the feed (mirrored) and the rest"
    frames = [Sent(f) for f in feed]
    want = list(expected(frames, tracker))
    assert (diff := first_difference(got, want)) is None, diff
    assert flags == []
    assert kinds(want) >= {EV_NEW, EV_GAP, EV_DUP, EV_END}
    assert check_card(frames, got) == sum(isinstance(w, Rec) for w in want)


def test_top_feed_port_0() -> None:
    run(
        "top_feed",
        __file__,
        {"FEED_PORT": 0, "S": S},
        test_filter="the_card_decodes_exactly_the_feed",
    )


def test_top_feed_port_1() -> None:
    run(
        "top_feed",
        __file__,
        {"FEED_PORT": 1, "S": S},
        test_filter="the_card_decodes_exactly_the_feed",
    )


# ---------------------------------------------------------------------- sim_wrap_feed (long run)


def beat_lines(port: int, sent: Sent, rng: random.Random, gaps: float) -> list[str]:
    out = []
    frame = sent.frame
    nbeats = (len(frame) + 7) // 8
    for k in range(nbeats):
        if rng.random() < gaps:
            out.append(". 1\n")
        data = frame[8 * k : 8 * k + 8]
        last = k == nbeats - 1
        word = int.from_bytes(data, "little")
        out.append(
            f"{port} {int(last)} {int(last and sent.bad)} {(1 << len(data)) - 1:x} {word:x}\n"
        )
    out.append(f". {rng.choice([1, 1, 2, 3])}\n")  # frames are a cycle or more apart
    return out


def stimulus(feed_port: int, path: Path) -> list[Sent]:
    """Writes the beats file; returns the frames on the feed port, in order."""
    rng = random.Random(400 + feed_port)
    feeds = [
        feed_frames(10 + feed_port, MESSAGES, SESSIONS[0][0]),
        feed_frames(20 + feed_port, MESSAGES // 20, SESSIONS[1][0]),
        feed_frames(30 + feed_port, MESSAGES // 200, "SYNTH00003"),  # not in the table
    ]
    elsewhere = feed_frames(40 + feed_port, 3000, SESSIONS[0][0])  # on the other port
    pool = [other_traffic(rng) for _ in range(300)]
    weights = [len(f) for f in feeds]
    cursor = [0, 0, 0]
    frames: list[Sent] = []
    with path.open("w") as out:
        while any(cursor[i] < len(feeds[i]) for i in range(3)):
            roll = rng.random()
            if roll < 0.03:
                frames.append(Sent(rng.choice(pool), rng.random() < 0.05))
                out.writelines(beat_lines(feed_port, frames[-1], rng, 0.02))
                continue
            if roll < 0.06:
                out.writelines(beat_lines(1 - feed_port, Sent(rng.choice(elsewhere)), rng, 0.02))
                continue
            left = [w if cursor[i] < len(feeds[i]) else 0 for i, w in enumerate(weights)]
            i = rng.choices(range(3), left)[0]
            frames.append(Sent(feeds[i][cursor[i]], rng.random() < 0.001))
            cursor[i] += 1
            out.writelines(beat_lines(feed_port, frames[-1], rng, 0.02))
        out.write("q\n")
    return frames


def parse_log(path: Path) -> tuple[list[Line], list[str]]:
    log: list[Line] = []
    flags: list[str] = []
    for text in path.read_text().splitlines():
        kind, *fields = text.split()
        v = [int(x, 16) for x in fields]
        if kind == "E":
            log.append(Event(*v))
        elif kind == "M":
            log.append(Rec(v[0], v[1], tuple(v[2:9]), bool(v[9])))
            if v[10]:
                flags.append(f"missed: {text}")
        else:
            flags.append(text)
    return log, flags


def wrap_files(feed_port: int) -> tuple[Path, Path]:
    base = ROOT / "build" / "sim" / f"sim_wrap_feed_{feed_port}"
    return base.with_suffix(".beats"), base.with_suffix(".log")


@cocotb.test()
async def a_million_messages_at_simulator_speed(dut: Any) -> None:
    feed_port = int(dut.FEED_PORT.value)
    beats, log_path = wrap_files(feed_port)
    frames = stimulus(feed_port, beats)
    Clock(dut.clk, 6206, unit="ps").start()
    dut.start.value = 0
    for name in H_PORTS:
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    tracker = Tracker(S)
    await write_sessions(dut, tracker)
    dut.start.value = 1
    await RisingEdge(dut.done)
    log, flags = parse_log(log_path)
    beats.unlink()
    log_path.unlink()
    want = list(expected(frames, tracker))
    assert (diff := first_difference(log, want)) is None, diff
    assert flags == [], flags[:5]
    messages = check_card(frames, log)
    assert messages == sum(isinstance(w, Rec) for w in want) >= MESSAGES
    assert kinds(want) >= {EV_NEW, EV_GAP, EV_DUP, EV_END, EV_UNKNOWN}
    dut._log.info("decoded %d messages in %d frames", messages, len(frames))


def wrap_run(feed_port: int) -> None:
    beats, log = wrap_files(feed_port)
    beats.parent.mkdir(parents=True, exist_ok=True)
    run(
        "sim_wrap_feed",
        __file__,
        {"FEED_PORT": feed_port, "S": S},
        extra_sources=[Path(__file__).with_name("sim_wrap_feed.sv")],
        plusargs=[f"+beats={beats}", f"+log={log}"],
        test_filter="a_million_messages_at_simulator_speed",
    )


def test_sim_wrap_feed_port_0() -> None:
    wrap_run(0)


def test_sim_wrap_feed_port_1() -> None:
    wrap_run(1)
