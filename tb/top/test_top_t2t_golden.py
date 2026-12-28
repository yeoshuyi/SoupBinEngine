"""Golden feed scenarios through the RX and TX MACs of top_t2t in each send mode.

Timestamp writes, link changes, session ends and host TX starts on the card. Replay those
times through golden, including RX gearbox gaps before a decision. The log's
verdict is predicted from IPv4 length, while Probe checks the actual verdict.
"""

from __future__ import annotations

import logging
import os
import xml.etree.ElementTree as ET
from dataclasses import replace
from typing import Any

import cocotb
import pytest
from cocotb.task import bridge
from cocotb.triggers import ClockCycles, Event, FallingEdge, RisingEdge, Timer, with_timeout

from sw.apps.t2tctl.image import enter_order
from sw.hal.mock_nic import _PREAMBLE_FCS_GAP
from sw.hal.mock_t2t import (
    FCS,
    GO_DELAY,
    TCP_PAYLOAD_AT,
    VERDICT_DELAY,
    busy_end,
    feed_packet,
    poison_at,
)
from sw.hal.nic import (
    HEADER_BYTES,
    SLOT_BYTES,
    FrameHeader,
    Ring,
    bytes_to_words,
    int_to_words,
    window,
)
from sw.hal.regmaps.nic import BLOCK as NIC_BLOCK
from sw.hal.t2t import TAPS, LogRecord, Reason, T2t
from tb.lib import golden, golden_scenarios
from tb.lib.baser import MASK64, Scrambler, idle_block
from tb.lib.eth import LaneStream, RxFrame, fcs_ok, with_fcs
from tb.lib.fabric_probe import CLK_PS, Probe
from tb.lib.feed_log import H_PORTS
from tb.lib.nic_bench import start_nic_core
from tb.lib.t2t_cover import Coverage
from tb.lib.trig_feed import Slice, deciding_byte, lane4_delay
from tb.runner import build_dir_for, run
from tb.top.test_latency_harness import decode_tx
from tb.top.test_top_flow import Model, check_flow
from tb.top.test_top_t2t_trigger import DATA_WORD, START_BLOCK, encode

CASES = {s["name"]: s for s in golden_scenarios.specs() if s["tier"] == "T0"}
BLOCKS = 32  # exactly 33 transceiver words
LANE = int(os.environ.get("GOLDEN_LANE", "0"))
FEED_PORT = int(os.environ.get("GOLDEN_FEED_PORT", "0"))
assert LANE in (0, 4) and FEED_PORT in (0, 1)
PARAMS = {"SYNC_STAGES": 1, "FEED_PORT": FEED_PORT, "FLOWS": 2}
FULL_WAITS = os.environ.get("GOLDEN_FULL_WAITS") == "1"
SHORT_PERIOD = 10_000
# The demux selects before ready, so the later AW/W handshake also reaches axil_cdc.
# One host_clk to launch spans 1 or 2 clk edges (10 ns / 6.206 ns). Then cdc_cmd
# takes 3 edges (two synchronizers and dst_valid), csr_axil latches AW/W on the
# next edge and t2t_csr registers *_wr on the last. axil_reset_answer adds none.
WRITE_STROBE_CYCLES = (6, 7)
# flow_watch registers the stripped beat, flushes the walk, then registers end_valid.
FLOW_END_CYCLES = 3
# From the tx_head handshake: CSR write, index follower and Gray encoder
# take three host clocks (4 or 5 clk edges), then 3 to cross and decode,
# 4 for ring_reader and 1 for line_mux. Both slots start clear of a TX pause.
HOST_START_CYCLES = (12, 13)
# line_preempt abort, dummy last, gap and the next start after the cut request.
CUT_CYCLES = 4
# From the start block: eight data/FCS blocks, /T/, deframe and FCS strip.
SESSION_LAST_CYCLES = 8 + 1 + 1 + 3
# Break at word 5, ten bits before header 5. Sixteen bad headers need 17
# words. After 4 * 66 slips the gearbox is aligned again. Each further slip
# takes five blocks (four settling, one invalid), and 66 slips eat a block.
BREAK_WORD = 5
SLIPS = 4 * 66
BREAK_BLOCKS = 16 + (SLIPS - 1) * 5 + 4 + SLIPS // 66
BREAK_WORDS = (BREAK_WORD * 66 % 64 + BREAK_BLOCKS * 66) // 64
# The completing word enters the gearbox, then lock registers and crosses two flops.
LOCK_FALL_CYCLES = 17 + 1 + 2
LOCK_RISE_CYCLES = 66 + 1 + 2  # 64 good headers in 66 words


def pauses(block: int) -> int:
    """Every group starts with the extra word needed to assemble 32 blocks."""
    return (START_BLOCK + 1 + block) // BLOCKS


def extra_delay(at: int, last: int) -> int:
    return lane4_delay(at, last, pauses=pauses) if LANE else pauses(last // 8)


def placed_frame(frame: golden.FeedFrame, sof: int) -> golden.FeedFrame:
    # The FCS pipeline follows the terminate block. A partial final beat on
    # lane 0 saves one cycle against the gate's worst alignment (test_eth_rx_ll).
    length = len(frame.data) + FCS
    delay = pauses((length + LANE) // 8) - int(LANE == 0 and length % 8 != 0)
    return replace(frame, at=sof, verdict_delay=delay)


def build_tag(mode: str) -> str:
    tag = f"golden-lane{LANE}-{mode}" + os.environ.get("GOLDEN_SYNTH_EVENTS", "")
    return tag + "-full" if FULL_WAITS else tag


def scenario(name: str, mode: str) -> golden_scenarios.Scenario:
    spec = CASES[name]
    if "synth" in spec and "GOLDEN_SYNTH_EVENTS" in os.environ:
        spec = dict(spec, synth=dict(spec["synth"], events=int(os.environ["GOLDEN_SYNTH_EVENTS"])))
    case = golden_scenarios.build(spec)
    rules = case.image.rules
    rules = replace(rules, rules=tuple(replace(r, mode=mode) for r in rules.rules))
    # Link loss follows the feed cage. Session traffic stays on port 0.
    rules = replace(rules, globals=replace(rules.globals, disarm_ports=1 << FEED_PORT))
    image = replace(case.image, rules=rules, feed=replace(case.image.feed, port=FEED_PORT))
    stream = [replace(e, port=FEED_PORT) if isinstance(e, golden.Link) else e for e in case.stream]
    return replace(case, image=image, stream=stream)


def scale_waits(case: golden_scenarios.Scenario) -> golden_scenarios.Scenario:
    """Shorten a limiter's refill period and the matching wait together."""
    rules = case.image.rules
    settings = rules.globals
    if case.name == "poison_limiter":
        period = settings.poison_period
        settings = replace(settings, poison_period=SHORT_PERIOD)
    elif case.name == "token_bucket":
        period = settings.bucket_period
        settings = replace(settings, bucket_period=SHORT_PERIOD)
    else:
        return case
    image = replace(case.image, rules=replace(rules, globals=settings))
    wait = golden.Wait(period)
    stream = [golden.Wait(SHORT_PERIOD) if e == wait else e for e in case.stream]
    return replace(case, image=image, stream=stream)


def idle_words(scramble: Scrambler) -> list[int]:
    """Pack a full gearbox period of idles. Advance the scrambler 64 bits at a
    time for the million idle cycles in poison_limiter. The first 25 bits of
    each output also feed back into that word, at distances 39 and 58.
    """
    header, payload = idle_block()
    bits = 0
    state = scramble.state
    for i in range(BLOCKS):
        x = payload ^ state ^ (state >> 19)
        word = (x ^ (x << 39) ^ (x << 58)) & MASK64
        state = word >> 6
        bits |= (header | word << 2) << (66 * i)
    scramble.state = state
    return [(bits >> (64 * i)) & MASK64 for i in range(33)]


class Feed:
    """Drive both cages, placing frames and line breaks at fixed gearbox phases."""

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.pending: golden.FeedFrame | None = None
        self.session = False
        self.sent = Event()
        self.first = Event()
        self.head = 0
        self.sof = 0
        self.break_port: int | None = None
        self.broken = Event()
        self.restored = Event()
        self.change = 0
        self.lock = 3

    async def drive(self) -> None:
        rx_clk = self.dut.u_nic.g_port[0].port_i.mac_i.rx_i.rx_clk
        scramblers = [Scrambler(), Scrambler()]
        idle = [idle_block()] * BLOCKS
        remaining = 0
        while True:
            frame = self.pending
            port = 0 if self.session else FEED_PORT
            feed, other = scramblers[port], scramblers[1 - port]
            if frame:
                stream = LaneStream()
                stream.add(
                    with_fcs(frame.data, good=not frame.bad),
                    0 if self.session else LANE,
                    gap=8 * START_BLOCK,
                )
                blocks = stream.blocks()
                blocks += idle[: -len(blocks) % BLOCKS]
                words = encode(blocks, feed)
                quiet = encode(idle * (len(blocks) // BLOCKS), other)
            else:
                words, quiet = idle_words(feed), idle_words(other)
            for j, (word, q) in enumerate(zip(words, quiet, strict=True)):
                await FallingEdge(rx_clk)
                if self.break_port is not None:
                    if not self.broken.is_set() and j == BREAK_WORD:
                        remaining = BREAK_WORDS
                        self.change = int(self.dut.u_t2t.now.value)
                        self.broken.set()
                    if remaining:
                        if self.break_port == port:
                            word = 0
                        else:
                            q = 0
                        remaining -= 1
                    elif self.broken.is_set():
                        self.change = int(self.dut.u_t2t.now.value)
                        self.restored.set()
                        self.break_port = None
                self.dut.serdes_rx_data.value = word << (64 * port) | q << (64 * (1 - port))
                if frame and not j:
                    self.sof = int(self.dut.u_t2t.now.value) + 1 + DATA_WORD
                    self.first.set()
            if frame:
                self.pending = None
                self.sent.set()

    async def link(self, event: golden.Link) -> int:
        if event.up:
            assert self.break_port == event.port
            await self.restored.wait()
            delay = LOCK_RISE_CYCLES
        else:
            self.broken.clear()
            self.restored.clear()
            self.break_port = event.port
            await self.broken.wait()
            delay = LOCK_FALL_CYCLES
        assert bool(self.lock & (1 << event.port)) != event.up
        self.lock ^= 1 << event.port
        for _ in range(delay):
            await FallingEdge(self.dut.clk)
            if int(self.dut.block_lock.value) == self.lock:
                break
        now = int(self.dut.u_t2t.now.value)
        assert int(self.dut.block_lock.value) == self.lock and now == self.change + delay, (
            f"{event}: line={self.change} lock={int(self.dut.block_lock.value)} "
            f"at {now}, expected {self.lock} at +{delay}"
        )
        return now

    async def session_end(
        self, event: golden.OrderPort, image: golden.TableImage
    ) -> tuple[int, int]:
        port = self.dut.u_nic.g_port[0].port_i
        core = self.dut.u_t2t
        self.sent.clear()
        self.session = True
        self.pending = golden.FeedFrame(event.frame(image).ljust(60, b"\0"))
        last = None
        while True:
            await FallingEdge(core.clk)
            now = int(core.now.value)
            if int(port.rx_tvalid.value) and int(port.rx_tlast.value):
                last = now
            if int(core.flow_end_valid.value):
                assert last is not None and now - last == FLOW_END_CYCLES, (
                    f"{event}: last={last} flow_end={now} expected +{FLOW_END_CYCLES}"
                )
                assert int(core.flow_end_flow.value) == event.flow
                # The disarm takes effect now but its record carries line_ts's start stamp.
                stamp = int(core.flow_end_ts.value)
                assert stamp == self.sof + 1 and last == stamp + SESSION_LAST_CYCLES
                await self.sent.wait()
                self.session = False
                return stamp, now

    async def host_send(
        self,
        event: golden.HostSend,
        case: golden_scenarios.Scenario,
        card: T2t,
        overlap: golden.FeedFrame | None,
    ) -> int:
        # Stage the slot before the feed. Only the tx_head write hands it to the card.
        bus = card.regs.bus
        data = event.frame(case.image)
        header = FrameHeader(len(data), flow=event.flow, stamp=True).pack()
        await bridge(bus.write_words)(
            window(0, Ring.TX_DATA) + self.head * SLOT_BYTES, bytes_to_words(data)
        )
        await bridge(bus.write_words)(
            window(0, Ring.TX_HEADER) + self.head * HEADER_BYTES,
            int_to_words(header, HEADER_BYTES // 4),
        )
        self.head += 1
        if overlap:
            self.sent.clear()
            self.first.clear()
            self.pending = overlap
            await self.first.wait()
            # The Add triggers three cycles later in confirmed mode.
            confirmed = case.image.rules.rules[0].mode == "confirmed"
            await ClockCycles(self.dut.clk, 4 if confirmed else 2)
        port = self.dut.u_nic.g_port[0].port_i
        task = cocotb.start_soon(
            bridge(bus.write32)(NIC_BLOCK.register("tx_head").address(0), self.head)
        )
        submit = await self.handshake()
        await task
        while True:
            await FallingEdge(self.dut.clk)
            if int(port.tx_started.value):
                assert not int(self.dut.u_t2t.hot_tx_started.value)
                start = int(self.dut.u_t2t.now.value)
                assert start - submit in HOST_START_CYCLES, (
                    f"{event}: submit={submit} start={start} expected +{HOST_START_CYCLES}"
                )
                return start

    async def play(self, case: golden_scenarios.Scenario, card: T2t) -> list[golden.Event]:
        placed: list[golden.Event] = []
        cycle = 0
        # Back-to-back writes are 12 host clocks apart. Four more span
        # 25 or 26 card cycles in total. Pick the initial phase so the first
        # order avoids a TX pause, then check the actual strobe spacing.
        # Programming the other cage changes the phase at the end of setup.
        phase = {
            "host_fire_on_the_last_busy_cycle": (5, 11)[FEED_PORT],
            "host_fire_after_busy": (4, 12)[FEED_PORT],
        }
        spacing = None
        if case.name in phase:
            await ClockCycles(self.dut.host_clk, phase[case.name])
        stream = iter(case.stream)
        for event in stream:
            if isinstance(event, golden.Wait):
                if case.name in phase:
                    spacing = event.cycles
                    await ClockCycles(self.dut.host_clk, 4)
                else:
                    await Timer(event.cycles * CLK_PS, unit="ps")
            elif isinstance(event, golden.HostSend):
                overlap = None
                if event.cut:
                    idle = next(stream)
                    assert isinstance(idle, golden.Wait)
                    await Timer(idle.cycles * CLK_PS, unit="ps")
                    following = next(stream)
                    assert isinstance(following, golden.FeedFrame)
                    overlap = following
                start = await with_timeout(self.host_send(event, case, card, overlap), 10, "us")
                if overlap is None:
                    assert start >= cycle
                    placed.append(replace(event, at=start))
                    cycle = start
                    continue
                await self.sent.wait()
                assert cycle <= self.sof < start
                placed.append(replace(event, at=start))
                placed.append(placed_frame(overlap, self.sof))
                cycle = self.sof + (len(overlap.data) + _PREAMBLE_FCS_GAP + 7) // 8
            elif isinstance(event, golden.OrderPort):
                stamp, end = await with_timeout(self.session_end(event, case.image), 5, "us")
                # MockNic dates the disarm at the frame stamp and consumes
                # the frame's wire time. Resume the stream at flow_end.
                duration = (len(event.frame(case.image)) + _PREAMBLE_FCS_GAP + 7) // 8
                assert stamp >= cycle and end >= stamp + duration
                placed.extend(
                    (golden.Wait(stamp - cycle), event, golden.Wait(end - stamp - duration))
                )
                cycle = end
            elif isinstance(event, golden.FeedFrame):
                self.sent.clear()
                self.pending = event
                await self.sent.wait()
                assert self.sof >= cycle
                placed.append(placed_frame(event, self.sof))
                # MockNic advances through preamble, FCS and interframe gap.
                cycle = self.sof + (len(event.data) + _PREAMBLE_FCS_GAP + 7) // 8
            else:
                if isinstance(event, golden.Link):
                    strobe = await with_timeout(self.link(event), 20, "us")
                else:
                    strobe = await self.write(card, event)
                if spacing is not None:
                    assert strobe - cycle == spacing
                assert strobe >= cycle
                placed.extend((golden.Wait(strobe - cycle), event))
                cycle = strobe
        await ClockCycles(self.dut.clk, golden.SETTLE)
        return placed

    async def handshake(self) -> int:
        """Timestamp the later host handshake in the same clk counter as the strobe."""
        dut = self.dut
        aw = w = False
        while not (aw and w):
            await RisingEdge(dut.host_clk)
            aw |= bool(dut.s_axil_awvalid.value and dut.s_axil_awready.value)
            w |= bool(dut.s_axil_wvalid.value and dut.s_axil_wready.value)
        return int(dut.u_t2t.now.value)

    async def write(self, card: T2t, event: golden.Event) -> int:
        core = self.dut.u_t2t
        match event:
            case golden.Arm(entry, credits):
                signal = core.credit_cmd_wr
                write = bridge(card.set_credit)(entry, credits)
            case golden.Done(flow, orders):
                signal = core.outstanding_cmd_wr
                write = bridge(card.report_done)(flow, orders)
            case golden.Fire(entry):
                signal = core.fire_wr
                write = bridge(card.fire)(entry)
            case golden.Kick():
                signal = core.hb_wr
                write = bridge(card.kick)()
            case golden.Kill(on):
                signal = core.kill_wr
                write = bridge(card.kill if on else card.unkill)()
            case _:
                raise AssertionError(event)
        task = cocotb.start_soon(write)
        handshake = await with_timeout(self.handshake(), 5, "us")
        await with_timeout(RisingEdge(signal), 5, "us")
        await FallingEdge(core.clk)
        strobe = int(core.now.value)
        assert strobe - handshake in WRITE_STROBE_CYCLES, (
            f"{event}: handshake={handshake} strobe={strobe} latency={strobe - handshake} "
            f"expected {WRITE_STROBE_CYCLES} clk cycles"
        )
        await task
        return strobe


COVERAGE = Coverage()


class Capture:
    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.records: list[LogRecord] = []
        self.tx: list[int] = []
        self.starts: list[int] = []
        self.commits: list[bool] = []
        self.host: list[tuple[int, int]] = []
        self.slots: list[bytes] = []
        self.locks: list[int] = []
        self.probe = Probe(dut, CLK_PS)

    async def monitor(self) -> None:
        lock = 3
        log = self.dut.u_t2t.u_log
        tx = self.dut.u_nic.g_port[0].port_i.mac_i.tx_i.frame_i
        while True:
            await FallingEdge(self.dut.clk)
            if int(self.dut.block_lock.value) != lock:
                lock = int(self.dut.block_lock.value)
                self.locks.append(lock)
            # Capture before the log ring drops records past its 128 slots.
            if int(log.log_valid.value):
                bits = int(log.log_record.value)
                self.records.append(
                    LogRecord.from_words([(bits >> (32 * i)) & 0xFFFFFFFF for i in range(16)])
                )
            core = self.dut.u_t2t
            if int(core.commit.value) or int(core.poison.value):
                self.commits.append(bool(core.commit.value))
            if int(tx.started.value):
                if int(core.hot_tx_started.value):
                    self.starts.append(len(self.tx))
                else:
                    self.host.append((len(self.tx), len(self.starts)))
            self.tx.append(int(self.dut.serdes_tx_data.value) & MASK64)

    async def capture_slots(self) -> None:
        port = self.dut.u_nic.g_port[0].port_i
        data = bytearray()
        while True:
            await FallingEdge(self.dut.clk)
            if int(port.host_tx_tvalid.value) and int(port.host_tx_tready.value):
                n = int(port.host_tx_tkeep.value).bit_count()
                data.extend(int(port.host_tx_tdata.value).to_bytes(8, "little")[:n])
                if int(port.host_tx_tlast.value):
                    self.slots.append(bytes(data))
                    data.clear()

    def wire(self, start: int) -> RxFrame:
        # Allow a preceding cut or the following hot start in the decoder window.
        starts, frames = decode_tx(self.tx[start - 6 : start + 34])
        (frame,) = [f for i, f in zip(starts, frames, strict=True) if i in (8, 9)]
        assert frame.preamble_ok
        return frame

    def check_hosts(
        self,
        image: golden.TableImage,
        placed: list[golden.Event],
        want: golden.Result,
        commits: dict[int, list[tuple[int, bytes]]],
    ) -> set[int]:
        hosts = [e for e in placed if isinstance(e, golden.HostSend)]
        cuts = set()
        for event, slot, (start, after), expected in zip(
            hosts, self.slots, self.host, want.host_frames, strict=True
        ):
            frame = self.wire(start)
            assert slot == event.frame(image)
            if event.cut:
                # The model retains the full, unstamped slot. The MAC aborts
                # before the first stamped field, with an error instead of FCS.
                assert frame.error and not fcs_ok(frame.data)
                hot = self.starts[after]
                # Each cycle from the host start to the request sends one beat.
                beats = hot - CUT_CYCLES - start
                assert 1 <= beats <= 2 and frame.data == slot[: 8 * beats], frame
                cuts.add(hot)
                actual = golden.HostFrame(slot, True, after)
            else:
                assert not frame.error and fcs_ok(frame.data)
                assert frame.data[:-4] == expected.data.ljust(60, b"\0")
                payload = frame.data[: len(slot)]
                commits[event.flow].append((start, payload))
                actual = golden.HostFrame(payload, False, after)
            assert actual == expected
        return cuts

    def compare(
        self, image: golden.TableImage, placed: list[golden.Event], want: golden.Result
    ) -> None:
        frames = []
        lock = 3
        changes = iter(self.locks)
        for event in placed:
            if isinstance(event, golden.Link):
                lock ^= 1 << event.port
                assert next(changes) == lock
            elif (isinstance(event, golden.OrderPort) and FEED_PORT == 0) or (
                isinstance(event, golden.FeedFrame) and lock & (1 << image.feed.port)
            ):
                frames.append(event)
        assert next(changes, None) is None
        offsets = {}
        rules = image.rules.rules
        lengths = [0] * PARAMS["FLOWS"]
        for rule in rules:
            lengths[rule.flow] = TCP_PAYLOAD_AT + len(enter_order(rule.order_book_id, rule))
        margin = image.rules.globals.deadline_margin
        part = Slice(rules[0].mode == "confirmed", LANE)
        COVERAGE.lengths, COVERAGE.margin = lengths, margin
        COVERAGE.masks = {
            r.order_book_id: sum(1 << TAPS[ord(kind)].bit for kind in r.types) for r in rules
        }
        for feed, frame in zip(frames, self.probe.frames, strict=True):
            if isinstance(feed, golden.OrderPort):
                assert frame.lane == 0 and frame.verdict >= 0 and not frame.bad
                continue
            assert frame.sof == feed.at and frame.lane == LANE
            predicted = (len(feed.data) + FCS - 1) // 8 + VERDICT_DELAY
            assert frame.verdict + 1 == frame.sof + predicted + feed.verdict_delay
            assert frame.bad == feed.bad
            for i, edge in enumerate(frame.blocks):
                assert edge == frame.blocks[0] + (i + pauses(i)) * CLK_PS
            packet = feed_packet(feed.data)
            assert packet is not None
            for i, m in enumerate(packet.messages):
                offsets[frame.sof, m.seq] = (frame, m.at, i)
            COVERAGE.sample(
                part,
                [r for r in self.records if r.sof == frame.sof],
                data=feed.data,
                orders=sum(p.sof == frame.sof for p in self.probe.orders),
            )
        # Session, link and host-fire records have no feed packet to sample.
        isolated = [
            r
            for r in self.records
            if (r.order_end and not r.msg_type)
            or r.reason in (Reason.DISARM_LINK, Reason.DISARM_SESSION)
        ]
        if isolated:
            order_rx = next(
                (e.frame(image) for e in placed if isinstance(e, golden.OrderPort)), b""
            )
            COVERAGE.sample(
                part,
                isolated,
                data=b"",
                orders=len(self.starts) - len(self.probe.orders),
                order_rx=order_rx,
            )
        for got, expected in zip(self.records, want.records, strict=True):
            assert got == expected
        assert [r for r in self.records if not r.order_end] == want.events
        commits: dict[int, list[tuple[int, bytes]]] = {f.flow: [] for f in image.flows}
        cuts = self.check_hosts(image, placed, want, commits)
        decisions = [r for r in self.records if r.order_end]
        # A stop can be logged ahead of an earlier message's commit. Compute
        # the slacks in decision order, then compare in log order.
        previous: int | None = None
        slacks: dict[LogRecord, tuple[int | None, int | None]] = {}
        sent = (Reason.COMMITTED, Reason.POISON_RULE, Reason.POISON_FCS)
        for r in sorted(decisions, key=lambda r: r.sof + r.fire):
            busy = deadline = None
            if r.reason in (*sent, Reason.BUSY, Reason.DEADLINE):
                if previous is not None:
                    busy = r.sof + r.fire - (GO_DELAY if r.msg_type else 0) - previous
                if r.msg_type:
                    deadline = poison_at(r.fire, lengths[r.flow]) - r.verdict - margin
            if r.reason in sent:
                previous = r.sof + busy_end(r.fire, lengths[r.flow], host=not r.msg_type)
            slacks[r] = busy, deadline
        pulses = iter(self.probe.orders)
        orders = iter(zip(self.starts, self.commits, strict=True))
        for r, decision in zip(decisions, want.decisions, strict=True):
            msg = None
            if r.msg_type:
                frame, at, index = offsets[r.sof, r.sequence]
                msg = (r.sequence, index)
            data = None
            outcome = golden.Outcome.SUPPRESS
            if r.reason in sent:
                start, committed = next(orders)
                if r.msg_type:
                    self.probe.check(
                        frame,
                        next(pulses),
                        r,
                        deciding_byte(r.msg_type, at, r.confirmed),
                        type_at=at,
                        cut_cycles=CUT_CYCLES if start in cuts else 0,
                    )
                order = self.wire(start)
                assert not order.error
                assert fcs_ok(order.data) == committed == (not decision.fcs_bad)
                data = order.data[:-4]
                outcome = golden.Outcome.COMMIT if committed else golden.Outcome.POISON
                if committed:
                    commits[r.flow].append((start, data))
            assert golden.Decision(msg, r.entry, outcome, r.reason, data, *slacks[r]) == decision
        assert next(orders, None) is None
        assert next(pulses, None) is None
        for f in image.flows:
            check_flow(
                [data for _, data in sorted(commits[f.flow])], Model(f.seq, f.ip_id, f.token)
            )


@cocotb.test(timeout_time=12, timeout_unit="ms")
@cocotb.parametrize(name=[cocotb.Param(s, name=s) for s in CASES])
async def feed_scenario(dut: Any, name: str) -> None:
    mode = os.environ["GOLDEN_MODE"]
    case = scenario(name, mode)
    if not FULL_WAITS:
        case = scale_waits(case)
    image = case.image
    for port in H_PORTS:
        getattr(dut, port).value = 0
    # A preceding test can leave any clock high. Pin the first rising edge
    # counted by reset. For the packed feed, count from the next host edge
    # so the speculative go from block 25 misses the TX gearbox pause.
    dut.clk.value = dut.rx_clk.value = 0
    dut.host_clk.value = int(name == "synth_packed")
    await Timer(1, unit="ps")
    feed = Feed(dut)
    bus = await start_nic_core(dut, rx_driver=feed.drive())
    for channel in (bus.master.write_if, bus.master.read_if):
        channel.log.setLevel(logging.WARNING)
    card = await bridge(golden.apply)(image, bus)
    capture = Capture(dut)
    monitor = cocotb.start_soon(capture.monitor())
    if image.preempt:
        cocotb.start_soon(capture.capture_slots())
    placed = await feed.play(case, card)
    monitor.cancel()
    want = golden.run(image, placed, feed_port=FEED_PORT, extra_delay=extra_delay)
    capture.compare(image, placed, want)
    assert await bridge(card.counters)() == want.counters
    assert [await bridge(card.credit)(i) for i in range(len(image.rules.rules))] == want.credits
    assert await bridge(card.regs.read)("log_head") == min(len(want.records), card.log_records)
    if case.feed is None:
        assert await bridge(card.read_log)() == want.records
    COVERAGE.dump(
        Slice(mode == "confirmed", LANE), build_dir_for("top_t2t", PARAMS, tag=build_tag(mode))
    )
    commits = want.counters[Reason.COMMITTED]
    orders = len(capture.starts)
    dut._log.info(
        "golden %s %s lane=%d port=%d synth_events=%s waits=%s "
        "orders=%d records=%d commits=%d poisons=%d",
        mode,
        name,
        LANE,
        FEED_PORT,
        os.environ.get("GOLDEN_SYNTH_EVENTS", "default"),
        "full" if FULL_WAITS else "scaled",
        orders,
        len(capture.records),
        commits,
        orders - commits,
    )


def test_lane4_head_registers_advance_during_a_gearbox_pause() -> None:
    # The type at 707 aligns from block 89. Its head is ready two cycles
    # later, even though a pause delays block 91. The ID ends in block 90.
    assert pauses(90) == 2 and pauses(91) == 3
    assert lane4_delay(707, 723, pauses=pauses) == 3


@pytest.mark.parametrize("name", ["token_bucket", "poison_limiter"])
@pytest.mark.parametrize("mode", ["speculative", "confirmed"])
def test_scaled_waits_preserve_reasons(name: str, mode: str) -> None:
    full = scenario(name, mode)
    scaled = scale_waits(full)
    assert golden.Wait(SHORT_PERIOD) in scaled.stream
    before = golden.run(full.image, full.stream, feed_port=FEED_PORT, extra_delay=extra_delay)
    after = golden.run(scaled.image, scaled.stream, feed_port=FEED_PORT, extra_delay=extra_delay)
    assert [r.reason for r in after.records] == [r.reason for r in before.records]


@pytest.mark.parametrize("mode", ["speculative", "confirmed"])
def test_top_t2t_golden(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOLDEN_MODE", mode)
    run("top_t2t", __file__, PARAMS, tag=build_tag(mode))
    results = build_dir_for("top_t2t", PARAMS, tag=build_tag(mode)) / "results.xml"
    tests = ET.parse(results).findall(".//testcase")
    assert all(t.find("skipped") is None for t in tests)
    assert [t.attrib["name"].removeprefix("feed_scenario/name=") for t in tests] == [
        s["name"] for s in golden_scenarios.specs() if s["tier"] == "T0"
    ]
