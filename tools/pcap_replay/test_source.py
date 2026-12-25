"""The testbench pcap source, on the feed decode.
- feed_rx driven by AxisSource from a synthetic feed's pcap file: back to back, then at the file's
  own spacing (sped up). The log equals the host software's reading of the frames, and paced
  frames start on their due cycles.
- sim_wrap_feed fed the beats file written from the same pcap file: the same log.
- With `TESTDATA_DIR` set, every capture under it through sim_wrap_feed: the decode log equals
  the host software's reading (the nightly long replay). Without it, the test is skipped.
"""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.pktio import pcap, udp
from sw.proto.moldudp64 import Packet
from tb.lib.feed_log import (
    H_PORTS,
    PERIOD_PS,
    Line,
    Sent,
    check_card,
    expected,
    first_difference,
    first_difference_at,
    parse_log,
    watch,
    write_sessions,
)
from tb.lib.itch_taps import Rec
from tb.lib.mold_rx import Event, Tracker
from tb.runner import ROOT, run
from tools.pcap_replay.source import AxisSource, due_cycles, pcap_to_beats, play_pcap
from tools.synth_titan_feed.feed import Config, build, records

S = 4
WRAP = ROOT / "tb" / "top" / "sim_wrap_feed.sv"
FEED_PORT = Config.port
SESSION_LEN = 10  # the MoldUDP64 header's session field
SPEEDUP = 4.0  # the synthetic feed is microseconds apart; this keeps every gap above a frame


def plusarg_path(name: str) -> Path:
    return Path(str(cocotb.plusargs[name]))


async def reset(dut: Any) -> None:
    Clock(dut.clk, PERIOD_PS, unit="ps").start()
    for name in H_PORTS:
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0


def session_rows(path: Path) -> list[tuple[str, bool, int]]:
    """The capture's busiest feed sessions (UDP to the feed's port), as many as the table holds,
    each learning its first sequence number."""
    seen: Counter[bytes] = Counter()
    for r in pcap.read(path):
        try:
            datagram = udp.parse(r.frame)
        except udp.FrameError:
            continue
        if datagram.dst_port == FEED_PORT and len(datagram.payload) >= SESSION_LEN:
            seen[datagram.payload[:SESSION_LEN]] += 1
    return [(name.decode("ascii", "replace"), True, 0) for name, _ in seen.most_common(S)]


# ---------------------------------------------------------------------- feed_rx, AxisSource


@cocotb.test()
async def the_source_plays_a_pcap_file_into_the_decode(dut: Any) -> None:
    path = plusarg_path("pcap")
    frames = [Sent(r.frame) for r in pcap.read(path)]
    await reset(dut)
    tracker = Tracker(S)
    await write_sessions(dut, tracker)
    got: list[tuple[int, Line]] = []
    flags: list[str] = []
    cocotb.start_soon(watch(dut, got, flags))
    source = AxisSource(dut, dut.clk)

    await play_pcap(source, path)
    await ClockCycles(dut.clk, 10)
    want = list(expected(frames, tracker))
    log = [line for _, line in got]
    assert (diff := first_difference(log, want)) is None, diff
    assert check_card(frames, log) == sum(isinstance(w, Rec) for w in want) > 1000

    got.clear()
    starts = await play_pcap(source, path, PERIOD_PS, SPEEDUP)
    await ClockCycles(dut.clk, 10)
    due = due_cycles([r.time_ns for r in pcap.read(path)], PERIOD_PS, SPEEDUP)
    want_starts = [0]
    for i in range(1, len(frames)):
        free = want_starts[-1] + (len(frames[i - 1].frame) + 7) // 8 + 1  # a cycle apart
        want_starts.append(max(due[i], free))
    assert starts == want_starts, "each frame starts on its due cycle, or a cycle after the last"
    assert sum(a == d for a, d in zip(starts, due, strict=True)) > len(frames) // 2
    want = list(expected(frames, tracker))  # the replay again: duplicates now
    assert (diff := first_difference([line for _, line in got], want)) is None, diff
    assert flags == [], flags[:5]


def synthetic_pcap(name: str) -> Path:
    config = Config(seed=41, events=2000, gaps=3, duplicates=3, reorders=3, heartbeats=5)
    path = ROOT / "build" / "sim" / f"{name}.pcap"
    path.parent.mkdir(parents=True, exist_ok=True)
    pcap.write(path, records(build(config), config))
    return path


def test_axis_source_into_feed_rx() -> None:
    path = synthetic_pcap("pcap_replay_axis")
    run(
        "feed_rx",
        __file__,
        {"S": S},
        plusargs=[f"+pcap={path}"],
        test_filter="the_source_plays_a_pcap_file_into_the_decode",
    )


# ---------------------------------------------------------------------- sim_wrap_feed, beats file


def check_redacted(log: list[Line], want: list[Line], flags: list[str], frames: list[Sent]) -> int:
    """The checks of a licensed capture, failing with positions and counts only: the job log of
    a public repository must not carry decoded market data."""
    if (at := first_difference_at(log, want)) is not None:
        raise AssertionError(f"decode log differs at line {at} of {len(log)} (want {len(want)})")
    if flags:
        raise AssertionError(f"{len(flags)} flag lines in the decode log")
    try:
        return check_card(frames, log)
    except AssertionError:
        raise AssertionError("the card model reads the capture differently") from None


@cocotb.test()
async def the_beats_file_replays_a_pcap_file(dut: Any) -> None:
    path, log_path = plusarg_path("pcap"), plusarg_path("log")
    redact = "redact" in cocotb.plusargs
    rows = session_rows(path)
    await reset(dut)
    dut.start.value = 0
    tracker = Tracker(S)
    await write_sessions(dut, tracker, rows)
    dut.start.value = 1
    await RisingEdge(dut.done)
    log, flags = parse_log(log_path)
    frames = [Sent(r.frame) for r in pcap.read(path)]
    want = list(expected(frames, tracker))
    if redact:
        messages = check_redacted(log, want, flags, frames)
    else:
        assert (diff := first_difference(log, want)) is None, diff
        assert flags == [], flags[:5]
        messages = check_card(frames, log)
    dut._log.info("%s: %d messages in %d frames", path.name, messages, len(frames))


def wrap_run(path: Path, tag: str, redact: bool = False) -> None:
    beats = path.with_suffix(".beats")
    log = path.with_suffix(".log")
    pcap_to_beats(path, beats)
    try:
        run(
            "sim_wrap_feed",
            __file__,
            {"FEED_PORT": 0, "S": S},
            extra_sources=[WRAP],
            plusargs=[f"+beats={beats}", f"+log={log}", f"+pcap={path}"]
            + (["+redact"] if redact else []),
            tag=tag,
            test_filter="the_beats_file_replays_a_pcap_file",
        )
    finally:
        beats.unlink(missing_ok=True)
        log.unlink(missing_ok=True)


def test_beats_file_into_sim_wrap_feed() -> None:
    wrap_run(synthetic_pcap("pcap_replay_wrap"), "pcap")


def captures() -> list[Path]:
    root = os.environ.get("TESTDATA_DIR")
    return sorted(Path(root).rglob("*.pcap")) if root else []


@pytest.mark.skipif(not captures(), reason="needs TESTDATA_DIR with captures (*.pcap)")
@pytest.mark.parametrize("path", captures(), ids=lambda p: p.name)
def test_capture_day_into_sim_wrap_feed(path: Path) -> None:
    """The licensed capture never leaves TESTDATA_DIR: the beats and log files are written next
    to it and deleted afterwards."""
    wrap_run(path, f"t2_{path.stem}", redact=True)


def test_session_rows_are_the_busiest_sessions(tmp_path: Path) -> None:
    def frame(session: str, port: int = FEED_PORT) -> pcap.Record:
        d = udp.Datagram(
            src_mac=Config.src_mac, dst_mac=udp.multicast_mac(Config.group), src_ip=Config.src_ip,
            dst_ip=Config.group, src_port=Config.src_port, dst_port=port,
            payload=Packet(session, 1).encode(),
        )  # fmt: skip
        return pcap.Record(0, udp.build(d))

    path = tmp_path / "f.pcap"
    names = ["A", "B", "B", "C", "C", "C", "D", "E", "E", "E", "E"]
    other = [frame("SESSIONZ00", FEED_PORT + 1)] * 9  # not the feed: never counted
    pcap.write(path, [frame(f"SESSION{n}00") for n in names] + other)
    assert [n for n, _, _ in session_rows(path)] == [
        "SESSIONE00", "SESSIONC00", "SESSIONB00", "SESSIONA00",
    ]  # fmt: skip


def test_a_redacted_failure_carries_no_market_data() -> None:
    secret = Event(1, 2, 0x5EC2E7, 3, 0, 0, 0)
    with pytest.raises(AssertionError) as failed:
        check_redacted([secret], [], [], [])
    assert str(failed.value) == "decode log differs at line 0 of 1 (want 0)"
    with pytest.raises(AssertionError) as failed:
        check_redacted([], [], ["M 41 1 5ec2e7"], [])
    assert str(failed.value) == "1 flag lines in the decode log"
