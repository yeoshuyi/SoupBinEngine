"""cocotb tests for t2t_top's feed trigger against the card model: the host driver and MockT2t are
programmed with one image, frames go through the receive MAC's deframer and FCS check into the
block's trigger taps (lanes 0 and 4), and a stub stands in for the order port on a quiet line: the
MAC takes a beat a cycle from the fire's, and reports the last one 2 cycles later.

The model sees each frame at its earliest possible decision and its original sof,
and each host write in the cycle of the register block's strobe. The log records and the orders
must then be the model's, cycle for cycle. On lane 4 the bench accounts for the deciding byte
and the registered message head (docs/t2t.md)."""

from __future__ import annotations

import logging
import os
import random
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly
from cocotbext.axi import AxiLiteBus, AxiLiteMaster

from sw.hal.mock_t2t import (
    CONFIRMED_DELAY,
    FIRE_DELAY,
    GO_DELAY,
    PORT_REPORT,
    MockT2t,
    beat,
    hot_tx_end,
)
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import (
    HEADER_BYTES,
    TAPS,
    CamEntry,
    LogRecord,
    Reason,
    Rule,
    T2t,
    Table,
    header_words,
    pack_bytes,
    word,
)
from tb.l5_t2t.test_t2t_top import HeldBus, flow_table, frame
from tb.lib import trig_feed as feed
from tb.lib.eth import LaneStream, with_fcs
from tb.lib.t2t_cover import Coverage
from tb.lib.trig_feed import trigger_message as message
from tb.runner import ROOT, build_dir_for, run

EARLY = 2  # from a frame's sof to the early view's block 0
FIRE = BLOCK.register("fire").address(0)
TBL_RDATA = BLOCK.register("tbl_rdata").address(0)
# order lengths by flow: flow 1's order is too short to be poisoned after a short packet's verdict
LENGTHS = (171, 58, 240, 171)
# entry: (Order Book ID, flow, the types its rule takes)
ENTRIES = ((100, 0, 0x1F), (101, 1, 0x1F), (102, 2, 0x01), (103, 3, 0x1F))
PRICE_MAX = 1000
PRICED = "ACP"  # the types with a price, which a price above PRICE_MAX fails


@dataclass
class Frame:
    data: bytes  # without the FCS
    lane: int
    bad: bool
    start: int  # index of its start block in the stimulus


class Bench:
    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.flows = int(dut.FLOWS.value)
        self.cycle = 0
        self.time = 0  # the model's clock
        self.card_flows = flow_table(self.flows)  # the order port's, behind the block
        self.model_flows = flow_table(self.flows)  # the model's own
        self.link_up = True
        self.order_rx = b""
        self.model = MockT2t(
            self.flows,
            owned=lambda flow: self.model_flows.owned(flow) is not None,
            send=self._model_send,
            now=lambda: self.time,
            link=lambda: [self.link_up, True],
            feed_port=int(dut.FEED_PORT.value),
        )
        self.records: list[LogRecord] = []  # the model's
        self.model.observer = lambda record, sent: self.records.append(record)
        self.checked = 0
        self.received: dict[int, bytes] = {}  # frame by sof since the last check
        self.order_cycles: set[int] = set()  # first beats
        self.pending_frames: deque[tuple[int, Frame]] = deque()
        self.closed_at = 0
        self.frame_open = False
        self.swap_blocked = False
        self.blocks: deque[tuple[int, int]] = deque()
        self.frames: deque[Frame] = deque()  # not yet in the early view
        self.on_block0: Callable[[int], None] | None = None
        self.aligned_beats = 0
        self.class_due = False
        self.awaiting_fcs: deque[int] = deque()  # sof of each frame still owed a verdict
        self.model_sent: list[tuple[int, bytes, bool]] = []
        self.sent: Counter[bool] = Counter()  # orders out, by poisoned
        self.beats: list[bytes] = []
        self.start_at: int | None = None
        self.seq_pulse: int | None = None
        self.end_at: int | None = None
        self.poisoned = False
        self.mold_cycles: list[int] = []
        self.decisions: list[tuple[int, bool]] = []  # (cycle, go) of the trigger
        self.strobes: list[tuple[int, int]] = []  # (cycle, address) of the register writes
        self.writes: dict[int, tuple[int, int]] = {}  # cycle: a write the bench starts then
        self.swaps: list[int] = []  # cycles in which the tables swapped
        self.active = 0

    def _model_send(self, flow: int, data: bytes, poison: bool) -> tuple[bool, int]:
        f = self.model_flows.owned(flow)
        seq = f.seq if f is not None else 0
        out, poisoned = self.model_flows.send(data, True, True, flow, poison, hot=True)
        self.model_sent.append((flow, out, poisoned))
        return poisoned, seq

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6.2, unit="ns").start()
        for name in (
            "now", "hot_tx_tready", "hot_tx_started", "tx_seq_valid", "tx_seq", "hot_tx_end",
            "hot_tx_poisoned", "flow_end_valid", "flow_end_flow", "flow_end_ts", "in_blk_valid",
            "in_header", "in_payload", "trig_class_valid", "trig_class_hot",
        ):  # fmt: skip
            getattr(dut, name).value = 0
        dut.block_lock.value = 3
        dut.flow_owned.value = sum(1 << f for f in range(self.flows))
        dut.rst.value = 1
        self.master = AxiLiteMaster(AxiLiteBus.from_prefix(dut, "s_axil"), dut.clk, dut.rst)
        for channel in (self.master.write_if, self.master.read_if):
            channel.log.setLevel(logging.WARNING)
        await ClockCycles(dut.clk, 4)
        await FallingEdge(dut.clk)
        dut.rst.value = 0
        cocotb.start_soon(self._run())
        await ClockCycles(dut.clk, 4)
        self.bus = HeldBus(dut, self.master)

    # ------------------------------------------------------------------ the stimulus

    def send(self, frames: list[tuple[bytes, int, bool]], gap: int = 12) -> None:
        """Frames (data, start lane, bad FCS) in one stream of blocks, `gap` idles or more apart."""
        stream = LaneStream()
        for data, lane, bad in frames:
            stream.add(with_fcs(data, not bad), lane, gap=gap)
        at = len(self.blocks)
        for (data, lane, bad), placed in zip(frames, stream.frames, strict=True):
            self.frames.append(Frame(data, lane, bad, at + placed.start_char // 8))
        self.blocks.extend(stream.blocks())

    async def _run(self) -> None:
        dut = self.dut
        prev_bvalid, prev_ar, read, expected = False, None, 0, (0, 0)
        aw, w = None, None
        while True:
            await FallingEdge(dut.clk)
            self.cycle += 1
            cycle = self.cycle
            dut.now.value = cycle
            block = self.blocks.popleft() if self.blocks else None
            dut.in_blk_valid.value = int(block is not None)
            if block is not None:
                dut.in_header.value, dut.in_payload.value = block
            dut.trig_class_valid.value = dut.trig_class_hot.value = int(self.class_due)
            self.class_due = False
            dut.block_lock.value = 2 | self.link_up
            dut.flow_end_valid.value = int(bool(self.order_rx))
            if self.order_rx:
                # The L5 harness stubs out flow_watch. All three session ends are on flow 0.
                dut.flow_end_ts.value = cycle
                self.model.on_order_rx(self.order_rx, 0, cycle)
                self.order_rx = b""
            if self.model.locked[0] != self.link_up:
                self.model.link_changed(cycle)
            dut.hot_tx_tready.value = 1
            dut.hot_tx_started.value = int(cycle == self.start_at)
            dut.tx_seq_valid.value = int(self.seq_pulse is not None)
            dut.tx_seq.value = self.seq_pulse or 0
            self.seq_pulse = None
            ending = cycle == self.end_at
            dut.hot_tx_end.value = int(ending)
            dut.hot_tx_poisoned.value = int(ending and self.poisoned)
            if ending:
                self.end_at = None
            if cycle in self.writes:
                cocotb.start_soon(self.master.write_dword(*self.writes.pop(cycle)))
            await ReadOnly()

            self._watch_feed()
            self._watch_trigger()
            if int(dut.trig_fcs_valid.value):
                self.awaiting_fcs.popleft()
            self._take_beat()

            if int(dut.s_axil_awvalid.value) and int(dut.s_axil_awready.value):
                aw = int(dut.s_axil_awaddr.value)
            if int(dut.s_axil_wvalid.value) and int(dut.s_axil_wready.value):
                w = int(dut.s_axil_wdata.value)
            bvalid = bool(int(dut.s_axil_bvalid.value))
            if bvalid and not prev_bvalid:  # the cycle of the register block's strobes
                assert aw is not None and w is not None
                assert int(dut.s_axil_bresp.value) == 0
                self.strobes.append((cycle, aw))
                self.time = cycle
                self.model.write32(aw, w, wait_for_swap=False)
                aw, w = None, None
            prev_bvalid = bvalid
            # reads are made with the feed and the order port quiet, so the model's answer is
            # that of any cycle around them; the log's words are compared record by record
            if prev_ar is not None:
                self.time = cycle
                expected = (0, -1) if prev_ar == TBL_RDATA else (0, self.model.read32(prev_ar))
                read, prev_ar = prev_ar, None
            if int(dut.s_axil_arvalid.value) and int(dut.s_axil_arready.value):
                prev_ar = int(dut.s_axil_araddr.value)
            if int(dut.s_axil_rvalid.value) and int(dut.s_axil_rready.value):
                got = (int(dut.s_axil_rresp.value), int(dut.s_axil_rdata.value))
                if expected[1] != -1:
                    where = f"cycle {cycle}, {read:#x}"
                    assert got == expected, f"{where}: card {got}, model {expected}"
            active = int(dut.u_t2t.bank_active.value)
            if active != self.active:
                assert not self.swap_blocked, f"swap during feed frame at {cycle - 1}"
                self.active = active
                self.swaps.append(cycle - 1)  # the edge that changed the bank
            assert active == self.model.active, f"wrong active bank at cycle {cycle}"
            self.swap_blocked = self.frame_open or cycle < self.closed_at
            self.model.advance_swap(cycle, feed_open=self.swap_blocked)

    def _watch_feed(self) -> None:
        dut = self.dut
        if int(dut.trig_early_valid.value) and int(dut.trig_early_blk.value) == 0:
            f = self.frames.popleft()
            sof = self.cycle - EARLY
            self.pending_frames.append((sof, f))
            self.awaiting_fcs.append(sof)
            self.received[sof] = f.data
            if self.on_block0 is not None:
                self.on_block0(self.cycle)
        if int(dut.trig_early_valid.value) and int(dut.trig_early_blk.value) == 6:
            self.frame_open = True
        if self.pending_frames:
            sof, f = self.pending_frames[0]
            # The first possible ID ends at byte 80. Let earlier host writes reach the model
            # before it decides the packet, and give a simultaneous decision priority.
            if self.cycle == sof + beat(80) + FIRE_DELAY - GO_DELAY:
                self.model.extra_delay = feed.lane4_delay if f.lane == 4 else None
                self.model.on_frame(f.data, sof, f.bad)
                self.pending_frames.popleft()
        if int(dut.trig_rx_tvalid.value):
            self.aligned_beats += 1
            self.class_due = self.aligned_beats == 5  # the beat with byte 37
            if int(dut.trig_rx_tlast.value):
                self.aligned_beats = 0
                self.frame_open = False
                self.closed_at = self.cycle + 4

        if int(dut.u_t2t.mold_valid.value):
            self.mold_cycles.append(self.cycle)

    def _watch_trigger(self) -> None:
        t2t = self.dut.u_t2t
        expected = bool(self.decisions and self.decisions[-1] == (self.cycle - 1, True))
        assert bool(int(t2t.trig_go.value)) == expected
        if not int(t2t.decide.value):
            return
        go = bool(int(t2t.trig_take.value))
        self.decisions.append((self.cycle, go))
        if go:
            # The next frame may already have started. The first verdict from
            # this cycle on must belong to the frame that triggered the order.
            assert self.awaiting_fcs[0] == int(t2t.trig_sof_at.value)

    def _take_beat(self) -> None:
        dut = self.dut
        if not int(dut.hot_tx_tvalid.value):
            assert not self.beats, "tvalid fell inside a frame"
            return
        flow = int(dut.hot_tx_flow.value)
        if not self.beats:
            self.order_cycles.add(self.cycle)
            self.start_at = self.cycle + 1
            f = self.card_flows.owned(flow)
            assert f is not None
            self.seq_pulse = f.seq
        keep = int(dut.hot_tx_tkeep.value)
        self.beats.append(int(dut.hot_tx_tdata.value).to_bytes(8, "little")[: keep.bit_count()])
        tuser = bool(int(dut.hot_tx_tuser.value))
        if not int(dut.hot_tx_tlast.value):
            assert not tuser
            return
        data = b"".join(self.beats)
        out, poisoned = self.card_flows.send(data, True, True, flow, tuser, True)
        self.beats = []
        assert self.model_sent, "the model sent no order"
        assert (flow, out, poisoned) == self.model_sent.pop(0)
        self.sent[poisoned] += 1
        self.poisoned = poisoned
        self.end_at = self.cycle + PORT_REPORT

    async def quiet(self) -> None:
        """Until the stimulus is out, no order is in flight, the next would not be BUSY, and the
        records of the last events are in the log."""
        while self.blocks or self.frames:
            await ClockCycles(self.dut.clk, 1)
        await ClockCycles(self.dut.clk, 30)
        while self.beats or self.end_at is not None or self.cycle <= self.model.busy_until:
            await ClockCycles(self.dut.clk, 1)
        await ClockCycles(self.dut.clk, 40)
        assert not self.awaiting_fcs, "missing FCS verdict"
        assert not self.model_sent, "the card sent fewer orders than the model"


class Host:
    """The test's side: the driver's blocking calls, run in a bridge thread."""

    def __init__(self, bench: Bench, lane: int, confirmed: bool) -> None:
        self.bench = bench
        self.rng = bench.rng
        self.lane = lane
        self.confirmed = confirmed
        self.t2t = T2t(bench.bus)
        self.regs = self.t2t.regs
        self.quiet = resume(bench.quiet)
        self.wait = resume(self._wait)
        self.sequence = 1
        self.reasons: Counter[Reason] = Counter()
        self.part = feed.Slice(confirmed, lane)
        self.cover: Coverage | None = None

    async def _wait(self, cycles: int) -> None:
        await ClockCycles(self.bench.dut.clk, cycles)

    def image(self) -> None:
        """The image in both banks, every flow in the test's send mode, and the risk settings."""
        for _ in range(2):
            for f, length in enumerate(LENGTHS):
                data = frame(f, length)
                self.t2t.write_row(Table.HEADERS, f, header_words(data[:HEADER_BYTES], length))
            for e, (book, flow, types) in enumerate(ENTRIES):
                template = frame(flow, LENGTHS[flow])[HEADER_BYTES:]
                self.t2t.write_row(Table.TEMPLATES, e, pack_bytes(template, 48))
                self.t2t.write_row(Table.CAM, e, CamEntry(book, flow, e).words())
                rule = Rule(type_mask=types, price_max=PRICE_MAX)
                self.t2t.write_row(Table.RULES, e, rule.words())
            self.t2t.swap()
        for f in range(16):
            self.regs.write("flow_mode", int(self.confirmed), index=f)
        self.margin(2)
        self.regs.write("limits", word("limits", bucket_burst=8, poison_burst=4))
        self.regs.write("bucket_period", 0)
        self.regs.write("poison_period", 0)
        self.arm()

    def margin(self, cycles: int) -> None:
        self.regs.write("ctrl", word("ctrl", arm_all=1, deadline_margin=cycles))

    def arm(self) -> None:
        for e in range(len(ENTRIES)):
            self.t2t.set_credit(e, 100)

    def packet(self, *messages: bytes, sequence: int = 0, count: int = -1) -> bytes:
        """The next feed frame, or one with the given MoldUDP64 sequence number."""
        seq = sequence or self.sequence
        n = len(messages) if count < 0 else count
        self.sequence = max(self.sequence, seq + n)
        return feed.frame(feed.payload(seq, n, list(messages)))

    def feed(self, *messages: bytes, bad: bool = False, sequence: int = 0) -> None:
        self.bench.send([(self.packet(*messages, sequence=sequence), self.lane, bad)])
        self.quiet()

    def checked_log(self) -> list[LogRecord]:
        """Compare the log once the feed and the order port are quiet."""
        card = self.t2t.read_log()
        bench = self.bench
        bench.time = bench.cycle
        model = bench.records[bench.checked :]
        bench.checked = len(bench.records)
        assert card == model, (card, model)
        return card

    def check(self) -> list[Reason]:
        """Check the registers, credits and log, sampling each random frame by its sof."""
        self.quiet()
        card = self.checked_log()
        bench = self.bench
        if self.cover is not None:
            matched = 0
            for sof, data in bench.received.items():
                records = [r for r in card if r.sof == sof]
                orders = sum(r.sof + r.fire in bench.order_cycles for r in records if r.fire)
                matched += orders
                self.cover.sample(self.part, records, data=data, orders=orders)
            assert matched == len(bench.order_cycles), "unmatched order in random burst"
        bench.received.clear()
        bench.order_cycles.clear()
        for name in ("log_head", "mold_next_lo", "mold_next_hi", "bank"):
            self.regs.read(name)
        for i in range(BLOCK.register("count").count):
            self.regs.read("count", index=i)
        for e in range(len(ENTRIES)):
            self.t2t.credit(e)
        self.reasons.update(r.reason for r in card)
        return [r.reason for r in card]

    # ------------------------------------------------------------------ the scenarios

    def outcomes(self) -> None:
        """Every outcome of a trigger, one case at a time."""
        miss = Reason.RULE_MISS if self.confirmed else Reason.POISON_RULE
        self.feed(message("A", 100))
        assert self.check() == [Reason.COMMITTED]
        for kind in "ECDP":
            self.feed(message(kind, 100))
            assert self.check() == [Reason.COMMITTED], kind
        self.feed(message("A", 100, price=PRICE_MAX + 1))
        assert self.check() == [miss]
        self.feed(message("A", 100), bad=True)
        assert self.check() == [Reason.POISON_FCS]
        self.margin(5)  # flow 1's order is too short even for a confirmed fire's later last beat
        self.feed(message("A", 101))
        assert self.check() == [Reason.DEADLINE]
        self.margin(2)
        self.t2t.set_credit(3, 0)
        self.feed(message("A", 103))
        assert self.check() == [Reason.NO_CREDIT]
        self.t2t.set_credit(3, 100)
        # entry 2's rule takes A only: an E for its book is no trigger
        self.feed(message("E", 102), message("A", 999))
        assert self.check() == []
        self.feed(message("A", 102), message("A", 100), message("P", 100), message("D", 100))
        assert self.check() == [Reason.BUSY] * 3 + [Reason.COMMITTED]
        self.margin(4)
        self.feed(message("A", 101), message("E", 100), message("C", 100), message("A", 100))
        assert self.check()[:1] == [Reason.DEADLINE]
        self.margin(2)

    def mold(self) -> None:
        self.feed(message("A", 999))  # the sequence number to expect
        assert self.check() == []
        self.feed(message("A", 100), sequence=self.sequence + 5)
        assert self.check() == [Reason.MOLD_GAP, Reason.NO_CREDIT]
        self.arm()
        self.feed(message("A", 100), message("A", 102), sequence=self.sequence + 2)
        assert self.check() == [Reason.MOLD_GAP] + [Reason.NO_CREDIT] * 2
        self.arm()
        self.feed(message("A", 100))
        assert self.check() == [Reason.COMMITTED]
        self.feed(message("A", 100), sequence=self.sequence - 1)
        assert self.check() == [Reason.MOLD_DUPLICATE]
        self.arm()
        # a duplicate, then a new message behind it in the same packet
        self.feed(message("A", 100), message("A", 100), sequence=self.sequence - 1)
        assert self.check() == [Reason.MOLD_DUPLICATE, Reason.NO_CREDIT]
        self.arm()
        self.sequence += 7  # a heartbeat ahead
        self.bench.send([(self.packet(), self.lane, False)])
        assert self.check() == [Reason.MOLD_GAP]
        self.arm()

    def state(self) -> None:
        """Order Book State messages, also just ahead of an order message on their book."""
        state = [Reason.DISARM_STATE]
        self.feed(message("O", 100))
        assert self.check() == state
        self.arm()
        for length in (9, 29):
            for book in (100, 101):
                self.feed(message("O", book, length=length), message("A", book))
                assert self.check() == [*state, Reason.NO_CREDIT], (length, book)
                self.arm()
        self.feed(message("O", 103), message("A", 100))  # another book stays armed
        assert self.check() == [*state, Reason.COMMITTED]
        self.arm()
        self.feed(message("A", 100), message("O", 100))  # it fired before the book's state
        assert self.check() == [*state, Reason.COMMITTED]
        self.arm()

    def host_fire_meets_trigger(self) -> None:
        """A fire write whose strobe lands in the cycle of the trigger's decision, or the next."""
        bench = self.bench
        # the cycles from the bench's start of a write to the register block's strobe
        start = bench.cycle + 5
        bench.writes[start] = (FIRE, 63)
        self.wait(30)
        delay = bench.strobes[-1][0] - start
        assert self.check() == [Reason.NO_CREDIT]

        shift = self.lane // 4
        obid_end = 64 + TAPS[ord("A")].order_book_id + 4  # the first message's type byte is 64
        price = TAPS[ord("A")].price
        assert price is not None
        last = 64 + price + 3
        if self.confirmed:
            offset = (last + 4 * shift) // 8 + CONFIRMED_DELAY
        else:
            offset = (obid_end - 1 + 4 * shift) // 8 + FIRE_DELAY

        def collide(book: int, entry: int, after: int) -> tuple[list[Reason], list[int]]:
            """The reasons, and the cycles from the decision to the records' sof."""
            cycles: list[int] = []

            def at_block0(t0: int) -> None:
                cycles.append(t0 - EARLY + offset - GO_DELAY)
                bench.writes[cycles[0] + after - delay] = (FIRE, entry)

            bench.on_block0 = at_block0
            decided = len(bench.decisions)
            first = len(bench.records)
            self.feed(message("A", book))
            bench.on_block0 = None
            (cycle,) = cycles
            assert [c for c, _ in bench.decisions[decided:]] == [cycle]
            assert bench.strobes[-1] == (cycle + after, FIRE)
            reasons = self.check()
            return reasons, [r.sof - cycle for r in bench.records[first:] if not r.msg_type]

        for after in (0, 1):
            # the trigger's order goes: the host's waits for it, and is BUSY
            reasons, sofs = collide(100, 2, after)
            assert (reasons, sofs) == ([Reason.BUSY, Reason.COMMITTED], [1])
            # the trigger stops: the host's order goes, a cycle late if it met the decision
            self.t2t.set_credit(3, 0)
            reasons, sofs = collide(103, 0, after)
            assert (reasons, sofs) == ([Reason.NO_CREDIT, Reason.COMMITTED], [1])
            # both stop, in order
            self.t2t.set_credit(0, 0)
            reasons, sofs = collide(103, 0, after)
            assert (reasons, sofs) == ([Reason.NO_CREDIT] * 2, [1])
            self.arm()

        if not self.confirmed and self.lane == 0:
            # The other requester decides one cycle after the last token goes. Only BUSY
            # is visible then. Two cycles later the bucket gate takes priority.
            self.regs.write("limits", word("limits", bucket_burst=1, poison_burst=4))
            self.regs.write("bucket_period", 100_000)
            for book, entry, after in ((100, 0, -1), (102, 2, 1), (103, 3, 2)):
                reasons, _ = collide(book, entry, after)
                stop = Reason.BUCKET if after == 2 else Reason.BUSY
                assert reasons == [stop, Reason.COMMITTED]

    def trigger_buckets(self) -> None:
        """Each trigger spends its own flow's token, regardless of the host fire selector."""
        self.regs.write("limits", word("limits", bucket_burst=1, poison_burst=4))
        self.regs.write("bucket_period", 100_000)
        for book in (102, 100):
            self.feed(message("A", book))
            assert self.check() == [Reason.COMMITTED]
            self.feed(message("A", book))
            assert self.check() == [Reason.BUCKET]

    def swap_in_traffic(self) -> None:
        """An order spans the swap. The next frame uses a different image."""
        bench = self.bench
        # Change the rule and the order bytes. An old order must finish from its own slot.
        template = frame(2, LENGTHS[2])[HEADER_BYTES:-16] + bytes(16)
        self.t2t.write_row(Table.TEMPLATES, 2, pack_bytes(template, 48))
        self.t2t.write_row(Table.RULES, 2, Rule(type_mask=1, price_max=400).words())
        frames = [(self.packet(message("A", 102)), self.lane, False) for _ in range(80)]
        bench.send(frames, gap=8)
        frame_cycles = bench.frames[1].start - bench.frames[0].start
        swapped, sent = len(bench.swaps), len(bench.strobes)
        self.wait(60)
        self.t2t.swap()
        strobe = next(c for c, a in bench.strobes[sent:] if a == BLOCK.register("bank").address(0))
        assert len(bench.swaps) == swapped + 1
        assert bench.swaps[-1] - strobe <= frame_cycles + 4
        assert bench.blocks, "the burst ended before the swap"
        reasons = self.check()
        assert Reason.COMMITTED in reasons and Reason.POISON_RULE in reasons

    def directed(self) -> None:
        bench = self.bench
        image = feed.DirectedImage(self.t2t, self.part, frame)
        cover = Coverage()
        # Calibrate the AXI write latency before placing fires on exact cycles.
        start = bench.cycle + 5
        bench.writes[start] = (BLOCK.register("hb").address(0), word("hb", kick=1))
        self.wait(20)
        delay = bench.strobes[-1][0] - start
        frames = 0
        for case in feed.directed(self.part):
            if case.gate:
                image.gate(case.gate)
                if case.gate == Reason.WATCHDOG:
                    self.wait(20)  # expire before the host fire as well as the trigger
            if case.data:
                # Leave space for a host order already in flight at the frame's sof.
                gap = 8 * (delay + 5 + max(0, -(case.host_at or 0)))
                bench.send([(case.data, self.lane, case.bad)], gap=gap)
                if case.host_at is not None:
                    sof = bench.cycle + bench.frames[0].start
                    bench.writes[sof + case.host_at - delay] = (FIRE, case.entry)
            elif case.order_rx:
                bench.order_rx = case.order_rx
            elif case.link_down:
                bench.link_up = False
                self.wait(4)
                bench.link_up = True
            frames += bool(case.data or case.order_rx)
            self.quiet()
            if case.host_at is not None:
                (actual_sof,) = bench.received
                assert bench.strobes[-1] == (actual_sof + case.host_at, FIRE)
            card = self.checked_log()
            cover.sample(
                self.part,
                card,
                data=case.data,
                orders=len(bench.order_cycles),
                host_at=case.host_at,
                order_rx=case.order_rx,
            )
            bench.received.clear()
            bench.order_cycles.clear()
            image.restore(case, card)
        path = cover.dump(self.part, build_dir_for(TOP, PARAMS, tag(self.part)))
        bench.dut._log.info(f"{frames} frames, coverage in {path}")
        cover.closed(self.part)

    def random_packets(self, packets: int | None) -> None:
        """Random packets: all outcomes mixed, orders in flight across packets."""
        self.cover = Coverage(LENGTHS, masks={book: mask for book, _, mask in ENTRIES})
        rng = self.rng
        books = (100, 100, 100, 101, 102, 103, 999)

        def body() -> list[bytes]:
            return [
                message(
                    kind := rng.choice("AAAECDP"),
                    rng.choice(books),
                    price=PRICE_MAX + 1 if rng.random() < 0.2 and kind in PRICED else 500,
                )
                for _ in range(rng.choice((1, 1, 2, 3, 5)))
            ]

        # CI keeps its original 150 draws. A packet budget counts individual
        # frames, including those sent in bursts.
        sent = 0
        for i in range(150 if packets is None else packets):
            burst = 1
            roll = rng.random()
            if roll < 0.24:
                # the card disarms as it reads the packet, the model at its sof: an order that
                # ends in between is logged the other way round (docs/t2t.md).
                self.quiet()
            if roll < 0.08:
                self.feed(*body(), sequence=self.sequence + rng.randrange(1, 4))
                self.arm()
            elif roll < 0.14:
                self.feed(*body(), sequence=max(1, self.sequence - rng.randrange(1, 4)))
                self.arm()
            elif roll < 0.24:
                state = message("O", rng.choice(books), length=rng.choice((9, 29)))
                self.feed(state, *body())
                self.arm()
            else:
                burst = rng.choice((1, 1, 2, 3))
                if packets is not None:
                    burst = min(burst, packets - sent)
                frames = [
                    (self.packet(*body()), self.lane, rng.random() < 0.1) for _ in range(burst)
                ]
                self.bench.send(frames, gap=rng.choice((5, 12, 40)))
            if i % 8 == 7 or rng.random() < 0.5:
                self.check()
            if i % 20 == 19:
                self.check()
                self.t2t.set_credit(rng.randrange(4), rng.choice((0, 1, 2)))
                for f in range(self.bench.flows):
                    self.t2t.report_done(f, 200)
            sent += burst
            if sent == packets:
                break
        self.check()
        assert packets is None or sent == packets


async def host(
    dut: Any, seed: int, lane: int, confirmed: bool, body: Callable[[Host], None]
) -> Host:
    bench = Bench(dut, seed)
    await bench.start()
    out: list[Host] = []

    def run_body() -> None:
        h = Host(bench, lane, confirmed)
        out.append(h)
        h.image()
        h.check()
        body(h)

    await bridge(run_body)()
    await bench.quiet()
    return out[0]


@cocotb.test()
@cocotb.parametrize(lane=[0, 4], confirmed=[False, True])
async def every_outcome_matches_the_model(dut: Any, lane: int, confirmed: bool) -> None:
    await host(dut, 1, lane, confirmed, Host.outcomes)


@cocotb.test()
@cocotb.parametrize(lane=[0, 4], confirmed=[False, True])
async def mold_and_state_disarms_match_the_model(dut: Any, lane: int, confirmed: bool) -> None:
    def body(h: Host) -> None:
        h.mold()
        h.state()

    await host(dut, 2, lane, confirmed, body)


@cocotb.test()
@cocotb.parametrize(lane=[0, 4], confirmed=[False, True])
async def a_host_fire_meets_a_trigger_decision(dut: Any, lane: int, confirmed: bool) -> None:
    await host(dut, 3, lane, confirmed, Host.host_fire_meets_trigger)


@cocotb.test()
async def udp_length_bounds_the_header_and_messages(dut: Any) -> None:
    def body(h: Host) -> None:
        # Both frames have enough bytes for the model. The UDP payload ends
        # inside the header, then exactly after the first message.
        h.t2t.set_credit(0, 0)
        first = b"T1234"
        for size, expected in ((19, 0), (20 + 2 + len(first), 4)):
            data = h.packet(first, message("A", 100))
            data = data[:38] + (8 + size).to_bytes(2, "big") + data[40:]
            h.bench.send([(data, 0, False)])
            h.quiet()
            assert int(dut.u_t2t.mold_next.value) == expected
            assert not h.bench.decisions and int(dut.u_t2t.log_head.value) == 0
        assert [r.reason for r in h.bench.records] == [Reason.NO_CREDIT] * 2

    await host(dut, 0, 0, False, body)


@cocotb.test()
async def short_and_empty_messages_count_but_never_trigger(dut: Any) -> None:
    def body(h: Host) -> None:
        for prefix in ((b"", b"", b""), (b"A", b"OO", b"PPP", b"", b"")):
            h.feed(*prefix, message("A", 100))
            (record,) = h.checked_log()
            assert (record.sequence, record.reason) == (h.sequence - 1, Reason.COMMITTED)
            assert h.t2t.mold_next() == h.sequence

    await host(dut, 0, 0, False, body)


@cocotb.test()
async def hot_vlan_and_fragment_frames_are_not_feed(dut: Any) -> None:
    def body(h: Host) -> None:
        data = h.packet(message("A", 100))
        vlan = data[:12] + b"\x81\x00\x00\x01" + data[12:]
        for other in (
            vlan,
            data[:20] + b"\x20\x00" + data[22:],
            data[:20] + b"\x00\x01" + data[22:],
        ):
            h.bench.send([(other, 0, False)])
            assert h.check() == []
            assert h.t2t.mold_next() == 0
        h.bench.send([(data, 0, False)])
        assert h.check() == [Reason.COMMITTED]

    await host(dut, 0, 0, False, body)


@cocotb.test()
async def a_mode_write_before_the_match_changes_this_frame(dut: Any) -> None:
    def body(h: Host) -> None:
        addr = BLOCK.register("flow_mode").address(0)
        bench = h.bench
        for mode, reason in ((1, Reason.RULE_MISS), (0, Reason.POISON_RULE)):

            def write(t0: int, value: int = mode) -> None:
                bench.writes[t0 + 1] = (addr, value)

            bench.on_block0 = write
            h.feed(message("A", 100, price=PRICE_MAX + 1))
            strobe, reg = bench.strobes[-1]
            (record,) = h.checked_log()
            assert reg == addr and record.sof < strobe < record.sof + EARLY + beat(80)
            assert (record.confirmed, record.reason) == (bool(mode), reason)

    await host(dut, 0, 0, False, body)


@cocotb.test()
async def the_next_frame_cuts_off_a_burst_of_duplicates(dut: Any) -> None:
    def body(h: Host) -> None:
        bench = h.bench
        h.feed(sequence=65)  # heartbeat establishes the next expected sequence
        assert h.check() == []
        replay = h.packet(*([b""] * 64), sequence=1)
        follow = h.packet(message("A", 100))
        bench.send([(replay, 0, False), (follow, 0, False)])
        h.quiet()
        sof, next_sof = bench.received
        # From the first length on the header beat until the next aligned frame resets msgs.
        assert bench.mold_cycles == list(range(sof + 11, next_sof + 4))
        n = len(bench.mold_cycles)
        assert 0 < n < 64
        assert int(dut.u_t2t.log_head.value) == n + 1
        card = [LogRecord.from_words(h.t2t.read_row(Table.LOG, i)) for i in range(n + 1)]
        assert [r.reason for r in bench.records] == [Reason.MOLD_DUPLICATE] * 64 + [
            Reason.NO_CREDIT
        ]
        assert card == [*bench.records[:n], bench.records[-1]]
        assert all(h.t2t.credit(i) == 0 for i in range(len(ENTRIES)))

    await host(dut, 0, 0, False, body)


@cocotb.test()
async def a_commit_before_the_gap_header_keeps_its_credit(dut: Any) -> None:
    def body(h: Host) -> None:
        bench = h.bench
        order = h.packet(message("A", 100))
        gap = h.packet(b"T1234", sequence=h.sequence + 1)
        # Put the next sof just before the order ends and its header just after.
        bench.send([(order, 0, False), (gap, 0, False)], gap=128)
        h.quiet()
        card = h.t2t.read_log()
        disarm, commit = bench.records
        assert (disarm.reason, commit.reason, commit.credit) == (
            Reason.MOLD_GAP,
            Reason.COMMITTED,
            0,
        )
        end = commit.sof + hot_tx_end(commit.fire, LENGTHS[0], host=False)
        (event,) = bench.mold_cycles
        assert disarm.sof < end < event == disarm.sof + 11
        assert card == [replace(commit, credit=99), disarm]
        assert h.t2t.credit(0) == 0

    await host(dut, 0, 0, False, body)


@cocotb.test()
async def triggers_spend_their_own_flows_bucket(dut: Any) -> None:
    await host(dut, 9, 0, False, Host.trigger_buckets)


@cocotb.test()
@cocotb.parametrize(lane=[0, 4])
async def a_swap_lands_between_back_to_back_frames(dut: Any, lane: int) -> None:
    await host(dut, 4, lane, False, Host.swap_in_traffic)


@cocotb.test()
@cocotb.parametrize(lane=[0, 4], confirmed=[False, True])
async def random_packets_match_the_model(dut: Any, lane: int, confirmed: bool) -> None:
    seed = int(os.environ.get("T2T_RANDOM_SEED", "5")) + lane
    packets = int(os.environ["T2T_RANDOM_PACKETS"]) if "T2T_RANDOM_PACKETS" in os.environ else None
    dut._log.info("random seed=%d lane=%d confirmed=%s packets=%s", seed, lane, confirmed, packets)
    h = await host(dut, seed, lane, confirmed, lambda h: h.random_packets(packets))
    assert h.cover is not None
    h.cover.dump(h.part, build_dir_for(TOP, PARAMS))
    covered = sum(n > 0 for n in h.cover.hits(h.part)["X1"].values())
    dut._log.info(f"orders {dict(h.bench.sent)}, {covered} X1 cells, {h.reasons}")
    missing = {
        Reason.COMMITTED, Reason.POISON_FCS, Reason.DEADLINE, Reason.BUSY, Reason.NO_CREDIT,
        Reason.RULE_MISS if confirmed else Reason.POISON_RULE, Reason.MOLD_GAP,
        Reason.MOLD_DUPLICATE, Reason.DISARM_STATE,
    } - set(h.reasons)  # fmt: skip
    assert not missing, missing


TOP = "t2t_top_trigger_harness"
PARAMS = {"FLOWS": 4, "FEED_PORT": 0}
HARNESS = ROOT / "tb" / "l5_t2t" / f"{TOP}.sv"


def tag(part: feed.Slice) -> str:
    return f"{part.mode}-lane{part.lane}"


@cocotb.test()
async def every_cell_matches_the_model(dut: Any) -> None:
    part = next(p for p in feed.SLICES if tag(p) == cocotb.plusargs["slice"])
    bench = Bench(dut, 0)
    await bench.start()
    await bridge(lambda: Host(bench, part.lane, part.confirmed).directed())()
    await bench.quiet()


@pytest.mark.parametrize("part", feed.SLICES, ids=tag)
def test_every_cell_matches_the_model(part: feed.Slice) -> None:
    run(
        TOP,
        __file__,
        parameters=PARAMS,
        extra_sources=[HARNESS],
        tag=tag(part),
        plusargs=[f"+slice={tag(part)}"],
        test_filter="every_cell_matches_the_model",
    )


def test_t2t_top_trigger() -> None:
    run(
        TOP,
        __file__,
        parameters=PARAMS,
        extra_sources=[HARNESS],
        test_filter="^(?!.*every_cell_matches_the_model)",
    )
