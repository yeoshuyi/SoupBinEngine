"""Golden feed scenarios through the RX and TX MACs of top_t2t in each send mode.

Place the feed first and timestamp writes at the card's strobes. Replay those
times through golden, including RX gearbox gaps before a decision. The log's
verdict is predicted from IPv4 length, while Probe checks the actual verdict.
"""

from __future__ import annotations

import logging
import os
from dataclasses import replace
from typing import Any

import cocotb
import pytest
from cocotb.task import bridge
from cocotb.triggers import ClockCycles, Event, FallingEdge, RisingEdge, Timer, with_timeout

from sw.apps.t2tctl.image import enter_order
from sw.hal.mock_t2t import GO_DELAY, TCP_PAYLOAD_AT, busy_end, feed_packet, poison_at
from sw.hal.t2t import TAPS, LogRecord, Reason, T2t
from tb.lib import golden, golden_scenarios
from tb.lib.baser import MASK64, Scrambler, idle_block
from tb.lib.eth import LaneStream, fcs_ok, with_fcs
from tb.lib.fabric_probe import CLK_PS, Probe
from tb.lib.feed_log import H_PORTS
from tb.lib.nic_bench import start_nic_core
from tb.lib.t2t_cover import Coverage
from tb.lib.trig_feed import Slice, deciding_byte
from tb.runner import build_dir_for, run
from tb.top.test_latency_harness import decode_tx
from tb.top.test_top_flow import Model, check_flow
from tb.top.test_top_t2t_trigger import DATA_WORD, START_BLOCK, encode

HOST_EVENTS = {
    "preempted_host_frame",
    "disarm_session_rst",
    "disarm_session_fin",
    "disarm_session_end_of_session",
    "watchdog",
    "disarm_link_loss",
    "host_fire",
    "host_fire_busy",
    "host_fire_on_the_last_busy_cycle",
    "host_fire_after_busy",
}
CASES = {
    s["name"]: s
    for s in golden_scenarios.specs()
    if s["tier"] == "T0" and s["name"] not in HOST_EVENTS
}
BLOCKS = 32  # exactly 33 transceiver words
PARAMS = {"SYNC_STAGES": 1, "FEED_PORT": 0, "FLOWS": 2}


def pauses(_at: int, last: int) -> int:
    """Every group starts with the extra word needed to assemble 32 blocks."""
    return (START_BLOCK + 1 + last // 8) // BLOCKS


def build_tag(mode: str) -> str:
    return f"golden-{mode}" + os.environ.get("GOLDEN_SYNTH_EVENTS", "")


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
    """Keep both cages locked, placing each frame at the same gearbox phase."""

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.pending: golden.FeedFrame | None = None
        self.sent = Event()
        self.sof = 0

    async def drive(self) -> None:
        rx_clk = self.dut.u_nic.g_port[0].port_i.mac_i.rx_i.rx_clk
        feed, other = Scrambler(), Scrambler()
        idle = [idle_block()] * BLOCKS
        while True:
            frame = self.pending
            if frame:
                stream = LaneStream()
                stream.add(with_fcs(frame.data, good=not frame.bad), gap=8 * START_BLOCK)
                blocks = stream.blocks()
                blocks += idle[: -len(blocks) % BLOCKS]
                words = encode(blocks, feed)
                quiet = encode(idle * (len(blocks) // BLOCKS), other)
            else:
                words, quiet = idle_words(feed), idle_words(other)
            for j, (word, q) in enumerate(zip(words, quiet, strict=True)):
                await FallingEdge(rx_clk)
                self.dut.serdes_rx_data.value = word | q << 64
                if frame and not j:
                    self.sof = int(self.dut.u_t2t.now.value) + 1 + DATA_WORD
            if frame:
                self.pending = None
                self.sent.set()

    async def play(self, stream: list[golden.Event], card: T2t) -> list[golden.Event]:
        placed: list[golden.Event] = []
        cycle = 0
        for event in stream:
            if isinstance(event, golden.Wait):
                await Timer(event.cycles * CLK_PS, unit="ps")
            elif isinstance(event, golden.FeedFrame):
                self.sent.clear()
                self.pending = event
                await self.sent.wait()
                assert self.sof >= cycle
                placed.append(replace(event, at=self.sof))
                # MockNic advances through preamble, FCS and interframe gap.
                cycle = self.sof + (len(event.data) + 24 + 7) // 8
            else:
                strobe = await self.write(card, event)
                assert strobe >= cycle
                placed.extend((golden.Wait(strobe - cycle), event))
                cycle = strobe
        await ClockCycles(self.dut.clk, golden.SETTLE)
        return placed

    async def write(self, card: T2t, event: golden.Event) -> int:
        core = self.dut.u_t2t
        match event:
            case golden.Arm(entry, credits):
                signal = core.credit_cmd_wr
                write = bridge(card.set_credit)(entry, credits)
            case golden.Done(flow, orders):
                signal = core.outstanding_cmd_wr
                write = bridge(card.report_done)(flow, orders)
            case golden.Kill(on):
                signal = core.kill_wr
                write = bridge(card.kill if on else card.unkill)()
            case _:
                raise AssertionError(event)
        task = cocotb.start_soon(write)
        await with_timeout(RisingEdge(signal), 5, "us")
        await FallingEdge(core.clk)
        strobe = int(core.now.value)
        await task
        return strobe


COVERAGE = Coverage()


class Capture:
    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.records: list[LogRecord] = []
        self.tx: list[int] = []
        self.starts: list[int] = []
        self.probe = Probe(dut, CLK_PS)

    async def monitor(self) -> None:
        log = self.dut.u_t2t.u_log
        tx = self.dut.u_nic.g_port[0].port_i.mac_i.tx_i.frame_i
        while True:
            await FallingEdge(self.dut.clk)
            assert int(self.dut.block_lock.value) == 3
            # Capture before the log ring drops records past its 128 slots.
            if int(log.log_valid.value):
                bits = int(log.log_record.value)
                self.records.append(
                    LogRecord.from_words([(bits >> (32 * i)) & 0xFFFFFFFF for i in range(16)])
                )
            if int(tx.started.value):
                self.starts.append(len(self.tx))
            self.tx.append(int(self.dut.serdes_tx_data.value) & MASK64)

    def compare(
        self, image: golden.TableImage, placed: list[golden.Event], want: golden.Result
    ) -> None:
        frames = [f for f in placed if isinstance(f, golden.FeedFrame)]
        offsets = {}
        rules = image.rules.rules
        lengths = [0] * PARAMS["FLOWS"]
        for rule in rules:
            lengths[rule.flow] = TCP_PAYLOAD_AT + len(enter_order(rule.order_book_id, rule))
        margin = image.rules.globals.deadline_margin
        part = Slice(rules[0].mode == "confirmed", 0)
        COVERAGE.lengths, COVERAGE.margin = lengths, margin
        COVERAGE.masks = {
            r.order_book_id: sum(1 << TAPS[ord(kind)].bit for kind in r.types) for r in rules
        }
        for feed, frame in zip(frames, self.probe.frames, strict=True):
            assert frame.sof == feed.at and frame.lane == 0
            assert frame.verdict >= 0 and frame.bad == feed.bad
            for i, edge in enumerate(frame.blocks):
                assert edge == frame.blocks[0] + (i + pauses(0, i * 8)) * CLK_PS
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
        for got, expected in zip(self.records, want.records, strict=True):
            assert got == expected
        assert [r for r in self.records if not r.order_end] == want.events
        assert not want.host_frames
        commits: dict[int, list[bytes]] = {f.flow: [] for f in image.flows}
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
                    busy = r.sof + r.fire - GO_DELAY - previous
                deadline = poison_at(r.fire, lengths[r.flow]) - r.verdict - margin
            if r.reason in sent:
                previous = r.sof + busy_end(r.fire, lengths[r.flow], host=False)
            slacks[r] = busy, deadline
        orders = iter(zip(self.probe.orders, self.starts, strict=True))
        for r, decision in zip(decisions, want.decisions, strict=True):
            frame, at, index = offsets[r.sof, r.sequence]
            data = None
            outcome = golden.Outcome.SUPPRESS
            if r.reason in sent:
                pulse, start = next(orders)
                self.probe.check(frame, pulse, r, deciding_byte(r.msg_type, at, r.confirmed))
                # Six words of idle give the decoder sync. From the falling edge
                # with started to the wire takes two words, three with a TX pause.
                starts, wire = decode_tx(self.tx[start - 6 : start + 34])
                (order,) = wire
                assert starts in ([8], [9]), starts
                assert order.preamble_ok and not order.error
                assert fcs_ok(order.data) == pulse.committed == (not decision.fcs_bad)
                data = order.data[:-4]
                outcome = golden.Outcome.COMMIT if pulse.committed else golden.Outcome.POISON
                if pulse.committed:
                    commits[r.flow].append(data)
            assert (
                golden.Decision((r.sequence, index), r.entry, outcome, r.reason, data, *slacks[r])
                == decision
            )
        assert next(orders, None) is None
        for f in image.flows:
            check_flow(commits[f.flow], Model(f.seq, f.ip_id, f.token))


@cocotb.test(timeout_time=12, timeout_unit="ms")
@cocotb.parametrize(name=[cocotb.Param(s, name=s) for s in CASES])
async def feed_scenario(dut: Any, name: str) -> None:
    mode = os.environ["GOLDEN_MODE"]
    spec = CASES[name]
    if "synth" in spec and "GOLDEN_SYNTH_EVENTS" in os.environ:
        spec = dict(spec, synth=dict(spec["synth"], events=int(os.environ["GOLDEN_SYNTH_EVENTS"])))
    case = golden_scenarios.build(spec)
    rules = case.image.rules
    image = replace(
        case.image, rules=replace(rules, rules=tuple(replace(r, mode=mode) for r in rules.rules))
    )
    for port in H_PORTS:
        getattr(dut, port).value = 0
    feed = Feed(dut)
    bus = await start_nic_core(dut, rx_driver=feed.drive())
    for channel in (bus.master.write_if, bus.master.read_if):
        channel.log.setLevel(logging.WARNING)
    card = await bridge(golden.apply)(image, bus)
    capture = Capture(dut)
    monitor = cocotb.start_soon(capture.monitor())
    placed = await feed.play(case.stream, card)
    monitor.cancel()
    want = golden.run(image, placed, extra_delay=pauses)
    capture.compare(image, placed, want)
    assert await bridge(card.counters)() == want.counters
    assert [await bridge(card.credit)(i) for i in range(len(rules.rules))] == want.credits
    assert await bridge(card.regs.read)("log_head") == min(len(want.records), card.log_records)
    if case.feed is None:
        assert await bridge(card.read_log)() == want.records
    COVERAGE.dump(
        Slice(mode == "confirmed", 0), build_dir_for("top_t2t", PARAMS, tag=build_tag(mode))
    )
    commits = want.counters[Reason.COMMITTED]
    orders = len(capture.probe.orders)
    dut._log.info(
        "golden %s %s orders=%d records=%d commits=%d poisons=%d",
        mode,
        name,
        orders,
        len(capture.records),
        commits,
        orders - commits,
    )


@pytest.mark.parametrize("mode", ["speculative", "confirmed"])
def test_top_t2t_golden(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOLDEN_MODE", mode)
    run("top_t2t", __file__, PARAMS, tag=build_tag(mode))
