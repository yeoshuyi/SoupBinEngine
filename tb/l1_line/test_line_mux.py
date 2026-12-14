"""cocotb tests for line_mux in front of the real MAC/PCS, judged by what the receiver decodes.

Three sources: input 0 is the hot path (early start, first beat with it), inputs 1 and 2 send host
frames. Every source keeps tvalid high through a frame, as the mux requires.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from tb.lib.eth import fcs
from tb.lib.serdes import serial_loopback
from tb.runner import run

N = 3


@dataclass
class Sent:
    source: int
    data: bytes
    poison: bool
    tag: int = 0  # the frame's tag, held on every beat: its source and its number there
    fire_cycle: int = -1  # hot frames: the cycle tstart was raised
    start_cycle: int = -1  # hot frames: the cycle the MAC took the start


@dataclass
class Bench:
    dut: Any
    cycle: int = 0
    events: dict[str, int] = field(default_factory=lambda: {"park": 0, "cut_start": 0})
    cut_sources: list[int] = field(default_factory=list)  # the input each cut hit, in order
    sent: list[Sent] = field(default_factory=list)
    received: list[tuple[bytes, bool]] = field(default_factory=list)  # (bytes, bad)
    tags: list[int] = field(default_factory=list)  # each frame's tag as the MAC took it
    beats: list[list[tuple[int, int, int, int]]] = field(
        default_factory=lambda: [[] for _ in range(N)]
    )


def _beats(data: bytes, poison: bool) -> list[tuple[int, int, int, int]]:
    chunks = [data[i : i + 8] for i in range(0, len(data), 8)]
    return [
        (
            int.from_bytes(c.ljust(8, b"\0"), "little"),
            (1 << len(c)) - 1,
            int(i == len(chunks) - 1),
            int(poison and i == len(chunks) - 1),
        )
        for i, c in enumerate(chunks)
    ]


async def _setup(dut: Any, preempt: bool) -> Bench:
    Clock(dut.clk, 6206, unit="ps").start()
    Clock(dut.rx_clk, 6206, unit="ps").start()
    dut.preempt_en.value = int(preempt)
    dut.s_axis_tvalid.value = 0
    dut.s_axis_tdata.value = 0
    dut.s_axis_tkeep.value = 0
    dut.s_axis_tlast.value = 0
    dut.s_axis_tuser.value = 0
    dut.s_axis_ttag.value = 0
    dut.s0_tstart.value = 0
    dut.serdes_rx_data.value = 0
    dut.rst.value = 1
    dut.rx_rst.value = 1
    cocotb.start_soon(serial_loopback(dut.clk, dut.serdes_tx_data, dut.serdes_rx_data, 21))
    await ClockCycles(dut.clk, 3)
    dut.rst.value = 0
    dut.rx_rst.value = 0
    for _ in range(3000):
        await RisingEdge(dut.clk)
        if int(dut.block_lock.value):
            break
    assert int(dut.block_lock.value)
    bench = Bench(dut)
    cocotb.start_soon(_collect(bench))
    cocotb.start_soon(_collect_tags(bench))
    cocotb.start_soon(_count_events(bench))
    return bench


async def _count_events(bench: Bench) -> None:
    """How often the mux parked or cut a frame, and which input each cut hit (internal strobes)."""
    while True:
        await RisingEdge(bench.dut.clk)
        m = bench.dut.mux_i
        for name in bench.events:
            bench.events[name] += int(getattr(m, name).value)
        if int(m.cut_start.value):
            bench.cut_sources.append(int(m.grant.value).bit_length() - 1)


async def _collect(bench: Bench) -> None:
    dut = bench.dut
    current = b""
    pending: list[bytes] = []
    while True:
        await FallingEdge(dut.clk)
        if int(dut.fcs_valid.value):
            bench.received.append((pending.pop(0), bool(int(dut.fcs_bad.value))))
        if int(dut.m_axis_rx_tvalid.value):
            keep = int(dut.m_axis_rx_tkeep.value)
            raw = int(dut.m_axis_rx_tdata.value).to_bytes(8, "little")
            current += bytes(b for i, b in enumerate(raw) if keep >> i & 1)
            if int(dut.m_axis_rx_tlast.value):
                pending.append(current)
                current = b""


async def _collect_tags(bench: Bench) -> None:
    """Every beat's tag as the MAC takes it: one per frame, a cut's last beat included."""
    dut = bench.dut
    frame: list[int] = []
    while True:
        await RisingEdge(dut.clk)
        if int(dut.mux_take.value):
            frame.append(int(dut.mux_tag.value))
            if int(dut.mux_last.value):
                assert len(set(frame)) == 1, f"a frame's tag changed: {frame}"
                bench.tags.append(frame[0])
                frame = []


@dataclass
class Source:
    queue: list[Sent]
    wait: int
    frame: Sent | None = None
    beats: list[tuple[int, int, int, int]] = field(default_factory=list)
    k: int = 0


async def _drive(
    bench: Bench,
    frames: list[Sent],
    rng: random.Random,
    hot: bool,
    hot_when: Callable[[Any], bool] | None = None,
) -> None:
    """All sources at once: each sends its frames in order, gapless, with random pauses between.
    With hot_when, input 0 starts each frame only once hot_when(dut) holds (or the host sources
    have nothing left to send)."""
    dut = bench.dut
    sources = [Source([f for f in frames if f.source == s], rng.randrange(0, 20)) for s in range(N)]
    # Four times what the schedule needs (beats plus the longest pauses), so a stuck mux fails fast.
    limit = bench.cycle + 4 * sum(len(f.data) // 8 + 350 for f in frames)
    while any(src.queue or src.frame is not None for src in sources):
        await FallingEdge(dut.clk)
        bench.cycle += 1
        assert bench.cycle < limit, "the sources stopped being served (the mux is stuck)"
        valid = data = keep = last = user = tag = tstart = 0
        hosts_busy = any(src.queue or src.frame is not None for src in sources[1:])
        for s, src in enumerate(sources):
            if src.frame is None and src.queue:
                if src.wait > 0:
                    src.wait -= 1
                elif not (s == 0 and hot_when is not None and hosts_busy and not hot_when(dut)):
                    src.frame = src.queue.pop(0)
                    src.beats = _beats(src.frame.data, src.frame.poison)
                    src.k = 0
                    if s == 0 and hot:
                        src.frame.fire_cycle = bench.cycle
            if src.frame is not None:
                d, kp, lt, us = src.beats[src.k]
                valid |= 1 << s
                data |= d << (64 * s)
                keep |= kp << (8 * s)
                last |= lt << s
                user |= us << s
                tag |= src.frame.tag << (8 * s)
                if s == 0 and hot and src.frame.start_cycle < 0:
                    tstart = 1
        dut.s_axis_tvalid.value = valid
        dut.s_axis_tdata.value = data
        dut.s_axis_tkeep.value = keep
        dut.s_axis_tlast.value = last
        dut.s_axis_tuser.value = user
        dut.s_axis_ttag.value = tag
        dut.s0_tstart.value = tstart
        await RisingEdge(dut.clk)
        ready = int(dut.s_axis_tready.value)
        hot_frame = sources[0].frame
        if tstart and hot_frame is not None and int(dut.s0_started.value):
            hot_frame.start_cycle = bench.cycle
        for s, src in enumerate(sources):
            if src.frame is not None and ready >> s & 1:
                src.k += 1
                if src.k == len(src.beats):
                    src.frame = None
                    # Host sources often send the next frame at once, so its first beat waits in
                    # the mux while the MAC finishes the previous one (where parking happens).
                    if s:
                        src.wait = 0 if rng.random() < 0.5 else rng.randrange(0, 40)
                    else:
                        src.wait = rng.randrange(0, 300)
    await FallingEdge(dut.clk)
    dut.s_axis_tvalid.value = 0
    dut.s0_tstart.value = 0
    await ClockCycles(dut.clk, 200)


def _frames(rng: random.Random, hot: int, host: int) -> list[Sent]:
    out = []
    for _ in range(hot):
        out.append(
            Sent(
                0,
                bytes(rng.getrandbits(8) for _ in range(rng.randrange(60, 180))),
                rng.random() < 0.2,
            )
        )
    for s in (1, 2):
        for _ in range(host):
            out.append(
                Sent(
                    s,
                    bytes(rng.getrandbits(8) for _ in range(rng.randrange(60, 1500))),
                    rng.random() < 0.1,
                )
            )
    for s in range(N):
        for k, f in enumerate(x for x in out if x.source == s):
            f.tag = s << 6 | k % 64
    return out


def _on_wire(f: Sent) -> bytes:
    """The frame as sent: its data and FCS, the FCS inverted when poisoned."""
    check = fcs(f.data)
    if f.poison:
        check = bytes(b ^ 0xFF for b in check)
    return f.data + check


def _check(bench: Bench, preempt: bool) -> tuple[int, list[int]]:
    """Every frame arrives once, in its source's order: intact (FCS good unless poisoned) or, for
    a cut host frame, as a bad prefix. Returns the number of cut frames and hot start delays."""
    expected = {s: [f for f in bench.sent if f.source == s] for s in range(N)}
    cuts = list(bench.cut_sources)
    cut = 0
    for data, bad in bench.received:
        # A cut frame arrives as a bad prefix (possibly empty) of the next frame of the input that
        # was cut; anything else must be some source's next frame, whole.
        whole = [s for s, q in expected.items() if q and data == _on_wire(q[0])]
        if not whole and bad and preempt and cuts:
            victim = expected[cuts[0]]
            assert victim and _on_wire(victim[0]).startswith(data), "a cut frame is a prefix"
            victim.pop(0)
            cuts.pop(0)
            cut += 1
            continue
        for s, queue in expected.items():
            if queue and data == _on_wire(queue[0]):
                assert bad == queue[0].poison, f"source {s}: verdict {bad}"
                queue.pop(0)
                break
        else:
            raise AssertionError(
                f"received {len(data)} bytes (bad={bad}) that match no source's next frame"
            )
    assert all(not q for q in expected.values()), "every frame arrived"
    assert not cuts, "every cut frame arrived"
    # Each source's frames reach the MAC once each, in order, with their own tags.
    for s in range(N):
        assert [t for t in bench.tags if t >> 6 == s] == [
            f.tag for f in bench.sent if f.source == s
        ], f"source {s}: tags"
    delays = [f.start_cycle - f.fire_cycle for f in bench.sent if f.source == 0]
    return cut, delays


@cocotb.test()
async def mixed_traffic_with_preemption(dut: Any) -> None:
    rng = random.Random(21)
    bench = await _setup(dut, preempt=True)
    bench.sent = _frames(rng, hot=60, host=60)
    await _drive(bench, bench.sent, rng, hot=True)
    cut, delays = _check(bench, preempt=True)
    assert cut == int(dut.preemptions.value) > 0, (
        f"{cut} cut frames, counter {int(dut.preemptions.value)}"
    )
    assert max(delays) <= 6, f"hot start delays {sorted(delays)}"
    dut._log.info("events %s; hot start delays %s", bench.events, sorted(set(delays)))


def _mux_state(dut: Any) -> tuple[int, int, int, int, int]:
    m = dut.mux_i
    return (
        int(m.busy.value),
        int(m.grant.value),
        int(m.begun.value),
        int(m.reg_valid.value),
        int(m.sink_idle.value),
    )


def _first_beat_waiting(dut: Any) -> bool:
    """A host frame's first beat sits in the register while the MAC finishes the frame before."""
    busy, grant, begun, reg_valid, sink_idle = _mux_state(dut)
    return bool(busy and not grant & 1 and begun and reg_valid and sink_idle)


@cocotb.test()
async def parks_a_frame_the_mac_has_not_started(dut: Any) -> None:
    rng = random.Random(23)
    bench = await _setup(dut, preempt=True)
    bench.sent = _frames(rng, hot=20, host=40)
    await _drive(bench, bench.sent, rng, hot=True, hot_when=_first_beat_waiting)
    cut, delays = _check(bench, preempt=True)
    assert bench.events["park"] >= 10, bench.events
    assert cut == int(dut.preemptions.value)
    dut._log.info("events %s; hot start delays %s", bench.events, sorted(set(delays)))


@cocotb.test()
async def without_preemption_hot_frames_wait(dut: Any) -> None:
    rng = random.Random(22)
    bench = await _setup(dut, preempt=False)
    bench.sent = _frames(rng, hot=15, host=15)
    await _drive(bench, bench.sent, rng, hot=True)
    cut, delays = _check(bench, preempt=False)
    assert cut == 0 and int(dut.preemptions.value) == 0
    assert max(delays) > 20, "some hot frames waited behind host frames"


def test_line_mux() -> None:
    harness = Path(__file__).with_name("line_mux_on_mac.sv")
    run("line_mux_on_mac", __file__, extra_sources=[harness])
