"""cocotb tests for t2t_top against the card model: the host driver (sw.hal.t2t.T2t) runs over
AXI-Lite in the block's clock, and a stub stands in for the order port, stamping the card's frames
with the model's flow table. The stub reports each frame's start (hot_tx_started) some cycles after
its beat 0 shows, and takes no later beat before that, as the MAC does.

Every transaction the driver makes is also given to a MockT2t in the card's cycle, and every read
(registers, table words, log records) must give the model's answer. The one difference in time:
the card commits or poisons an order when the port reports its last beat (hot_tx_end), not at the
model's order_end, so the model's effect and its BUSY are moved there, and the outcome is compared.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly
from cocotbext.axi import AxiLiteBus, AxiLiteMaster

from sw.flow.packet import PSH, RST, Segment, build_segment
from sw.hal.csr import BusError
from sw.hal.mock_flows import MockFlowTable
from sw.hal.mock_t2t import FCS, LOG_SIZE, PREAMBLE, TX_START, MockT2t, beat
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.sim import SimBus
from sw.hal.t2t import (
    HEADER_BYTES,
    KILL_KEY,
    MAX_FRAME,
    ROW_WORDS,
    T2T_BASE,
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
from sw.hal.test_mock_t2t import EXCHANGE_MAC, TOKEN, P, ip
from tb.runner import run

FAR = 1 << 62  # an order's effect in the model until the port reports its end
ENTRIES = 8  # CAM rows the tests use
TBL_RDATA = BLOCK.register("tbl_rdata").address(0)
FIRE = BLOCK.register("fire").address(0)
# The banks and the log RAM keep their contents through rst, so the simulation's tests share them.
kept: list[tuple[Any, Any]] = []


def cut_end(length: int) -> int:
    """A host fire's order_end for a header row of this length, as the card cuts it."""
    return TX_START + beat(PREAMBLE + min(length, MAX_FRAME) + FCS - 1)


def frame(flow: int, length: int, kind: int = ord("O")) -> bytes:
    """An order frame as the host builds it for the card (stamped fields zero). A `kind` other
    than the flow counter's message type makes the stamper poison it."""
    assert TOKEN.type_off is not None
    payload = bytearray((flow + i) & 0xFF for i in range(length - 54))
    if len(payload) > TOKEN.type_off:
        payload[TOKEN.type_off] = kind
    payload[TOKEN.offset : TOKEN.offset + TOKEN.width] = bytes(
        len(payload[TOKEN.offset : TOKEN.offset + TOKEN.width])
    )
    return build_segment(
        Segment(
            P.card_mac, EXCHANGE_MAC, P.card_ip, P.exchange_ip, 40000 + flow, 50000 + flow,
            0, 0, PSH | 0x10, bytes(payload),
        )
    )  # fmt: skip


def flow_table(flows: int) -> MockFlowTable:
    table = MockFlowTable(flows)
    for i, f in enumerate(table.flows):
        f.enable = f.fpga = True
        f.local_ip, f.remote_ip = ip(P.card_ip), ip(P.exchange_ip)
        f.ports = (40000 + i) << 16 | (50000 + i)
        f.seq, f.ack, f.ip_id = 1000 * i + 1, 5000 + i, i
        f.ctr, f.cfg = TOKEN.encode(100 * i + 1), TOKEN.cfg()
    return table


class HeldBus(SimBus):
    """The driver's bus: each access waits while the block is busy, as axil_cdc's dst_hold makes
    it, and the window's offset is taken off the address, as nic_core's demux does."""

    def __init__(self, dut: Any, master: Any) -> None:
        super().__init__(master)
        self.dut = dut

    async def _wait(self) -> None:
        await FallingEdge(self.dut.clk)
        while int(self.dut.busy.value):
            await FallingEdge(self.dut.clk)

    async def _read_async(self, address: int) -> int:
        await self._wait()
        return await super()._read_async(address - T2T_BASE)

    async def _write_async(self, address: int, value: int) -> None:
        await self._wait()
        await super()._write_async(address - T2T_BASE, value)


class Bench:
    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.flows = int(dut.FLOWS.value)
        self.cycle = 0
        self.time = 0  # the model's clock
        self.lock = [True, True]  # each port's block lock
        self.seen_lock = [True, True]
        self.card_flows = flow_table(self.flows)  # the order port's, behind the block
        self.model_flows = flow_table(self.flows)  # the model's own
        self.model = MockT2t(
            self.flows,
            owned=lambda flow: self.model_flows.owned(flow) is not None,
            send=self._model_send,
            now=lambda: self.time,
            link=lambda: list(self.lock),
            feed_port=int(dut.FEED_PORT.value),
        )
        if kept:
            self.model.banks, self.model.log = kept[0]
        kept[:] = [(self.model.banks, self.model.log)]
        self.session_end: int | None = None  # a flow whose session ends in the next cycle
        self.model_sent: list[tuple[int, bytes, bool]] = []
        self.sent = 0
        self.beats: list[bytes] = []
        self.seq_pulse: int | None = None
        self.fired_at = -1  # the strobe's cycle of the order in flight
        self.order_end = 0
        self.flight = False  # the model has sent an order the port has not ended
        self.effect: Callable[[], None] | None = None
        self.end_at: int | None = None
        self.effect_at: int | None = None
        self.poisoned = False
        self.gap: int | None = None  # cycles from an order's last beat to its end, else random
        self.pause = 0.05  # the chance the port takes no beat in a cycle
        self.skip_words: set[int] = set()  # log record words left out of the comparison
        self.reasons: set[Reason] = set()
        self.records = 0
        self.write_cycle = 0  # the later of the last write's AW and W handshakes
        self.first_beat_cycle = 0
        self.start_at: int | None = None  # when the port starts the frame it is being offered

    # ------------------------------------------------------------------ the model's side

    def _model_send(self, flow: int, data: bytes, poison: bool) -> tuple[bool, int]:
        f = self.model_flows.owned(flow)
        seq = f.seq if f is not None else 0
        out, poisoned = self.model_flows.send(data, True, True, flow, poison, hot=True)
        self.model_sent.append((flow, out, poisoned))
        return poisoned, seq

    def _model_write(self, address: int, value: int) -> None:
        self.time = self.cycle
        before = [effect for _, effect in self.model.pending]
        self.model.write32(address, value)
        # not by count: the same write may apply a commit left pending by a stop in its cycle
        if any(effect not in before for _, effect in self.model.pending):
            assert not self.flight, "one order at a time"
            ((_, self.effect),) = self.model.pending
            self.model.pending = [(FAR, self.effect)]
            bank = self.model.banks[self.model.active]
            flow = CamEntry.from_words(bank[Table.CAM][value & 0x3F]).flow
            self.fired_at, self.order_end = self.cycle, cut_end(bank[Table.HEADERS][flow][12])
            self.flight = True
            self.model.busy_until = FAR

    def _commit_ahead_of_stop(self, cycle: int, head: int) -> None:
        self.model._last_beats(cycle)
        if self.model.log_head == (head + 2) % (2 * LOG_SIZE):  # both logged, none dropped
            log, a, b = self.model.log, head % LOG_SIZE, (head + 1) % LOG_SIZE
            # the card reads the stop's credit in its own cycle, after the commit
            stop = LogRecord.from_words(log[a])
            log[a] = replace(stop, credit=self.model.credits[stop.entry]).words()
            log[a], log[b] = log[b], log[a]

    def _end_in_model(self) -> None:
        assert self.effect is not None
        self.time = self.cycle
        self.model.pending = [(self.cycle, self.effect)]
        self.model._last_beats(self.cycle)
        self.effect, self.effect_at, self.flight = None, None, False

    def _expect(self, address: int) -> tuple[int, int]:
        """The model's answer (response, data) to a read sampled this cycle: the state up to
        the cycle before."""
        self.time = self.cycle - 1
        at_log = None
        if address == TBL_RDATA:
            cursor = BLOCK.register("tbl_cursor")
            if cursor.field("table").get(self.model.cursor) == Table.LOG:
                at_log = cursor.field("word").get(self.model.cursor)
        try:
            data = self.model.read32(address)
        except BusError:
            return 2, 0
        if at_log in self.skip_words:
            return 0, -1
        return 0, data

    # ------------------------------------------------------------------ cycle by cycle

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6.2, unit="ns").start()
        for name in (
            "now", "hot_tx_tready", "hot_tx_started", "tx_seq_valid", "tx_seq", "hot_tx_end",
            "hot_tx_poisoned",
            "flow_end_valid", "flow_end_flow", "flow_end_ts",
        ):  # fmt: skip
            getattr(dut, name).value = 0
        dut.block_lock.value = 3
        dut.flow_owned.value = self._owned_bits()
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

    def _owned_bits(self) -> int:
        return sum(1 << f for f in range(self.flows) if self.card_flows.owned(f) is not None)

    async def _run(self) -> None:
        dut = self.dut
        prev_bvalid, prev_ar, read_address, expected = False, None, 0, (0, 0)
        aw, w = None, None
        while True:
            await FallingEdge(dut.clk)
            self.cycle += 1
            cycle = self.cycle
            dut.now.value = cycle
            starting = self.start_at is not None and cycle <= self.start_at
            held = starting and bool(self.beats)  # no beat past 0 before the start
            dut.hot_tx_tready.value = int(not held and self.rng.random() >= self.pause)
            dut.hot_tx_started.value = int(cycle == self.start_at)
            dut.tx_seq_valid.value = int(self.seq_pulse is not None)
            dut.tx_seq.value = self.seq_pulse or 0
            self.seq_pulse = None
            ending = cycle == self.end_at
            dut.hot_tx_end.value = int(ending)
            dut.hot_tx_poisoned.value = int(ending and self.poisoned)
            session_end, self.session_end = self.session_end, None
            dut.flow_end_valid.value = int(session_end is not None)
            dut.flow_end_flow.value = session_end or 0
            dut.flow_end_ts.value = cycle
            dut.block_lock.value = self.lock[0] | self.lock[1] << 1
            dut.flow_owned.value = self._owned_bits()
            await ReadOnly()

            self._take_beat()
            if ending:
                self.end_at = None
                self.effect_at = cycle + 1
                self.model.busy_until = max(cycle + 1, self.fired_at + self.order_end)

            if int(dut.s_axil_awvalid.value) and int(dut.s_axil_awready.value):
                aw = int(dut.s_axil_awaddr.value)
                self.write_cycle = cycle
            if int(dut.s_axil_wvalid.value) and int(dut.s_axil_wready.value):
                w = int(dut.s_axil_wdata.value)
                self.write_cycle = cycle
            bvalid = bool(int(dut.s_axil_bvalid.value))
            strobe = None
            if bvalid and not prev_bvalid:  # the cycle of the register block's strobes
                assert aw is not None and w is not None
                strobe, aw, w = (aw, w), None, None
            prev_bvalid = bvalid

            # A fire sees the gates of the cycle before, so it goes ahead of an order's effect.
            # In the effect's cycle or the one before (hot_tx_end's), the card stops it as BUSY
            # and logs that after the commit: the model does both when the commit is due in the
            # fire's own cycle. A gate's stop (any but BUSY) leaves the commit pending in the
            # model; in the effect's cycle the card has already logged the commit, at hot_tx_end,
            # so the model applies it now and its record goes ahead of the stop's.
            if strobe is not None and strobe[0] == FIRE:
                after_end = cycle == self.effect_at
                if self.effect_at is not None and cycle in (self.effect_at - 1, self.effect_at):
                    assert self.effect is not None
                    self.model.pending = [(cycle, self.effect)]
                    self.effect, self.effect_at, self.flight = None, None, False
                head = self.model.log_head
                self._write(*strobe)
                if after_end and self.model.pending:
                    self._commit_ahead_of_stop(cycle, head)
            if cycle == self.effect_at:
                self._end_in_model()
            if prev_ar is not None:
                read_address, expected = prev_ar, self._expect(prev_ar)
                prev_ar = None
            if int(dut.s_axil_arvalid.value) and int(dut.s_axil_arready.value):
                prev_ar = int(dut.s_axil_araddr.value)
            if int(dut.s_axil_rvalid.value) and int(dut.s_axil_rready.value):
                got = (int(dut.s_axil_rresp.value), int(dut.s_axil_rdata.value))
                if expected[1] != -1:
                    assert got == expected, (
                        f"cycle {cycle}, read {read_address:#x}: card {got}, model {expected},"
                        f" cursor {self.model.cursor:#x}"
                    )
            if strobe is not None and strobe[0] != FIRE:
                self._write(*strobe)

            if session_end is not None:
                self.time = cycle
                reset = bytes(47) + bytes([RST]) + bytes(20)
                self.model.on_order_rx(reset, session_end, cycle)
            if self.lock != self.seen_lock:
                self.seen_lock = list(self.lock)
                self.model.link_changed(cycle)

    def _write(self, address: int, value: int) -> None:
        if int(self.dut.s_axil_bresp.value) == 0:
            self._model_write(address, value)
        else:
            with pytest.raises(BusError):
                self.model.write32(address, value)

    def _take_beat(self) -> None:
        dut = self.dut
        valid = bool(int(dut.hot_tx_tvalid.value))
        assert valid or not self.beats, "tvalid fell inside a frame"
        tstart = bool(int(dut.hot_tx_tstart.value))
        if not valid:
            assert not tstart, "tstart without a frame"
            return
        if not self.beats and self.start_at is None:
            self.start_at = self.cycle + self.rng.choice((1, 2, 3, 40))
        assert self.start_at is not None
        assert tstart == (self.cycle <= self.start_at), "tstart is held until the start"
        if not self.beats and not self.first_beat_cycle:
            self.first_beat_cycle = self.cycle
        if not int(dut.hot_tx_tready.value):
            return
        flow = int(dut.hot_tx_flow.value)
        tags = [int(getattr(dut, f"hot_tx_{n}").value) for n in ("ctr", "stamp", "tuser")]
        assert tags == [1, 1, 0]
        if not self.beats:
            f = self.card_flows.owned(flow)
            if f is not None:
                self.seq_pulse = f.seq
        keep = int(dut.hot_tx_tkeep.value)
        data = int(dut.hot_tx_tdata.value).to_bytes(8, "little")
        last = bool(int(dut.hot_tx_tlast.value))
        assert keep == 0xFF or (last and keep & (keep + 1) == 0)
        self.beats.append(data[: keep.bit_count()])
        if not last:
            return
        out, poisoned = self.card_flows.send(b"".join(self.beats), True, True, flow, False, True)
        self.beats, self.start_at = [], None
        assert self.model_sent, "the model sent no order"
        assert (flow, out, poisoned) == self.model_sent.pop(0)
        self.sent += 1
        self.poisoned = poisoned
        gap = self.gap
        if gap is None:
            gap = self.rng.choice((1, 2, 3, 4, 60))
        self.end_at = self.cycle + gap

    async def wait(self, cycles: int) -> None:
        await ClockCycles(self.dut.clk, cycles)

    async def quiet(self) -> None:
        """Until no order is in flight, the next fire would not be BUSY and the records of the
        last events are in the log."""
        while self.flight or self.cycle <= self.model.busy_until:
            await ClockCycles(self.dut.clk, 1)
        await ClockCycles(self.dut.clk, 20)

    def check_done(self) -> None:
        assert not self.model_sent and not self.beats and not self.flight


class Host:
    """The driver's side of a test: blocking calls, run in a bridge thread."""

    def __init__(self, bench: Bench) -> None:
        self.bench = bench
        self.rng = bench.rng
        self.t2t = T2t(bench.bus)
        self.regs = self.t2t.regs
        self.wait = resume(bench.wait)
        self.quiet = resume(bench.quiet)
        flows = bench.flows
        self.lengths = [self.rng.choice((58, 59, 60, 61, 66, 171, 240)) for _ in range(flows)]

    def row(self, table: Table, row: int, words: list[int]) -> None:
        self.t2t.write_row(table, row, words)

    def swap(self) -> None:
        self.t2t.swap()

    def fire(self, entry: int) -> None:
        self.t2t.fire(entry)
        self.wait(12)  # a stop's record takes up to 8 cycles

    def image(self) -> None:
        """One image in both banks: entry e on flow e mod 2 (entry 3 not valid, entry 6 on the
        last flow, entry 7 past the flows built), slot e; entries 4 and 5 get templates that the
        stamper poisons."""
        last = self.bench.flows - 1
        flows = [0, 1, 0, 1, 0, 1, last, 15]
        for _ in range(2):
            for f in range(self.bench.flows):
                data = frame(f, self.lengths[f])
                self.row(Table.HEADERS, f, header_words(data[:HEADER_BYTES], len(data)))
            for e in range(ENTRIES):
                flow = min(flows[e], last)
                length = self.lengths[flow]
                kind = ord("X") if e in (4, 5) else ord("O")
                template = frame(flow, length, kind)[HEADER_BYTES:]
                self.row(Table.TEMPLATES, e, pack_bytes(template, 48))
                self.row(Table.CAM, e, CamEntry(100 + e, flows[e], e, valid=e != 3).words())
                self.row(Table.RULES, e, Rule().words())
            self.swap()

    def arm(self) -> None:
        for e in range(ENTRIES):
            self.t2t.set_credit(e, 100)
        self.regs.write("ctrl", word("ctrl", arm_all=1, deadline_margin=2))
        for period in ("bucket_period", "poison_period"):
            self.regs.write(period, 0)

    def drain_log(self) -> list[LogRecord]:
        records = self.t2t.read_log()
        self.bench.records += len(records)
        self.bench.reasons.update(r.reason for r in records)
        return records

    def check_state(self) -> None:
        """Every register, the entries' credits and the log; the bench compares each read."""
        self.quiet()
        for register in BLOCK.registers:
            if register.name == "tbl_rdata":
                continue
            for i in range(register.count):
                self.regs.read(register.name, index=i)
        for e in range(ENTRIES):
            self.t2t.credit(e)
        self.drain_log()

    def check_tables(self) -> None:
        for table, rows in (
            (Table.CAM, ENTRIES), (Table.RULES, ENTRIES), (Table.TEMPLATES, ENTRIES),
            (Table.HEADERS, self.bench.flows),
        ):  # fmt: skip
            for row in range(rows):
                for active in (False, True):
                    self.t2t.read_row(table, row, active)

    # ------------------------------------------------------------------ random operations

    def op_fire(self) -> None:
        entry = self.rng.randrange(ENTRIES)
        if self.rng.random() < 0.05:
            entry = self.rng.randrange(64)
        self.fire(entry)
        if self.rng.random() < 0.7:
            self.quiet()

    def op_burst(self) -> None:
        for _ in range(self.rng.randrange(2, 5)):
            self.t2t.fire(self.rng.randrange(3))
        self.wait(12)

    def op_credit(self) -> None:
        entry = self.rng.randrange(ENTRIES)
        value = self.rng.choice((0, 1, 1, 3, 200, 255))
        if self.rng.random() < 0.3:
            self.t2t.add_credit(entry, value)
        else:
            self.t2t.set_credit(entry, value)
        self.t2t.credit(entry)

    def op_kill(self) -> None:
        self.t2t.kill()
        self.fire(0)
        assert self.t2t.killed
        if self.rng.random() < 0.3:
            self.regs.write("kill", word("kill", clear=1, key=KILL_KEY ^ 1))
            assert self.t2t.killed
        self.t2t.unkill()
        assert not self.t2t.killed

    def op_heartbeat(self) -> None:
        self.quiet()
        timeout = self.rng.choice((0, 2000))
        self.regs.write("hb_timeout", timeout)
        for _ in range(3):
            self.wait(self.rng.choice((50, 700)))
            self.t2t.kick()
        if timeout and self.rng.random() < 0.6:
            self.wait(timeout + 40)
            assert self.t2t.watchdog_expired
            self.fire(0)
            self.t2t.kick()
            assert not self.t2t.watchdog_expired
        self.regs.write("hb_timeout", 0)

    def op_limits(self) -> None:
        self.quiet()
        self.regs.write(
            "limits",
            word(
                "limits",
                bucket_burst=self.rng.choice((1, 2, 8)),
                poison_burst=self.rng.choice((1, 4)),
                max_outstanding=self.rng.choice((0, 0, 1, 3)),
                disarm_ports=self.rng.randrange(4),
            ),
        )
        # off, or far longer than a test: a token's cycle is not compared
        self.regs.write("bucket_period", self.rng.choice((0, 0, 3_000_000)))
        self.regs.write("poison_period", self.rng.choice((0, 3_000_000)))
        self.wait(20)

    def op_poison(self) -> None:
        """The limiter runs dry: a poisoned order, then a fire it stops."""
        self.quiet()
        self.regs.write("limits", word("limits", bucket_burst=8, poison_burst=1))
        self.regs.write("poison_period", 0)
        self.regs.write("poison_period", 3_000_000)
        self.fire(4)
        self.quiet()
        self.fire(0)
        self.quiet()
        self.regs.read("risk_status")
        self.regs.write("poison_period", 0)

    def op_refill(self) -> None:
        """Buckets and limiter fill at once (a period of 0 fills them), then run as before."""
        self.quiet()
        periods = [self.regs.read(r) for r in ("bucket_period", "poison_period")]
        self.regs.write("bucket_period", 0)
        self.regs.write("poison_period", 0)
        self.wait(20)
        self.regs.write("bucket_period", periods[0])
        self.regs.write("poison_period", periods[1])
        self.wait(20)

    def op_status(self) -> None:
        self.quiet()
        flow = self.rng.randrange(self.bench.flows)
        self.t2t.outstanding(flow)
        self.t2t.bucket_level(flow)
        self.regs.read("risk_status")
        if self.rng.random() < 0.5:
            self.regs.write("risk_status", word("risk_status", poison_limited=1))
            assert not self.regs.read("risk_status")
        self.t2t.counters()

    def op_done(self) -> None:
        self.quiet()
        flow = self.rng.randrange(self.bench.flows)
        self.t2t.report_done(flow, self.rng.choice((1, 2, 300)))
        self.t2t.outstanding(flow)

    def op_arm(self) -> None:
        arm = self.rng.random() < 0.75
        self.regs.write("ctrl", word("ctrl", arm_all=int(arm), deadline_margin=2))
        self.regs.write("flow_mode", self.rng.randrange(2), index=self.rng.randrange(16))
        self.fire(self.rng.randrange(3))
        self.regs.write("ctrl", word("ctrl", arm_all=1, deadline_margin=2))

    def op_owner(self) -> None:
        self.quiet()
        flow = self.rng.randrange(self.bench.flows)
        for table in (self.bench.card_flows, self.bench.model_flows):
            table.flows[flow].fpga = False
        self.wait(10)
        self.fire(flow)
        for table in (self.bench.card_flows, self.bench.model_flows):
            table.flows[flow].fpga = True
        self.wait(10)

    def op_session_end(self) -> None:
        self.bench.session_end = self.rng.randrange(self.bench.flows)
        self.wait(30)

    def op_link(self) -> None:
        port = self.rng.randrange(2)
        self.bench.lock[port] = False
        self.wait(30)
        self.bench.lock[port] = True
        self.wait(10)

    def op_table(self) -> None:
        """A row written to the shadow bank, read back, and sometimes swapped in, also with an
        order going out."""
        e = self.rng.randrange(ENTRIES)
        flow = self.rng.randrange(self.bench.flows)
        choice = self.rng.randrange(4)
        if choice == 0:
            entry = CamEntry(self.rng.getrandbits(32), self.rng.choice((0, 1, flow)), e)
            table, row, words = Table.CAM, e, entry.words()
            if self.rng.random() < 0.2:
                words[1] &= 0x7FFFFFFF  # not valid
        elif choice == 1:
            table, row = Table.RULES, self.rng.randrange(64)
            words = [self.rng.getrandbits(32) for _ in range(ROW_WORDS[table])]
        elif choice == 2:
            table, row = Table.TEMPLATES, e
            words = pack_bytes(frame(flow, self.lengths[flow])[HEADER_BYTES:], 48)
        else:
            table, row = Table.HEADERS, flow
            data = frame(flow, self.lengths[flow])
            words = header_words(data[:HEADER_BYTES], len(data))
            if self.rng.random() < 0.2:
                words = [0] * ROW_WORDS[table]
        if self.rng.random() < 0.4:
            self.t2t.fire(self.rng.randrange(3))
        self.row(table, row, words)
        self.t2t.read_row(table, row)
        if self.rng.random() < 0.6:
            self.swap()
            self.t2t.read_row(table, row, active=True)
            self.regs.read("bank")
        self.wait(12)

    def op_stray(self) -> None:
        """Anywhere through the table port, outside the tables too."""
        at = word(
            "tbl_addr",
            table=self.rng.randrange(8),
            row=self.rng.choice((0, 1, 15, 64, 127, 128, 1023)),
            word=self.rng.choice((0, 1, 2, 12, 13, 16, 47, 48, 255)),
            autoinc=self.rng.randrange(2),
            from_active=self.rng.randrange(2),
        )
        self.regs.write("tbl_addr", at)
        self.regs.read("tbl_cursor")
        if self.rng.random() < 0.5:
            self.regs.read("tbl_rdata")
        else:
            self.regs.write("tbl_wdata", self.rng.getrandbits(32))
            self.regs.read("tbl_cursor")
        self.regs.read("tbl_status")
        self.regs.write("tbl_status", word("tbl_status", range_error=1))
        self.regs.read("tbl_status")

    def op_log(self) -> None:
        self.quiet()
        self.drain_log()

    def random_ops(self, count: int) -> None:
        ops = {
            self.op_fire: 30, self.op_burst: 4, self.op_credit: 10, self.op_kill: 3,
            self.op_heartbeat: 3, self.op_limits: 4, self.op_refill: 4, self.op_status: 6,
            self.op_done: 4, self.op_arm: 3, self.op_owner: 3, self.op_session_end: 3,
            self.op_link: 3, self.op_table: 8, self.op_stray: 3, self.op_log: 5, self.op_poison: 3,
        }  # fmt: skip
        for i in range(count):
            self.rng.choices(list(ops), list(ops.values()))[0]()
            if i % 25 == 24:
                self.check_state()
                # a fresh image and credits, so that orders keep going out
                self.image()
                self.arm()


async def host(dut: Any, seed: int, body: Callable[[Host], None]) -> Bench:
    bench = Bench(dut, seed)
    await bench.start()
    await bridge(lambda: body(Host(bench)))()
    await bench.wait(20)
    bench.check_done()
    return bench


@cocotb.test()
async def the_driver_reads_the_blocks_identity_and_geometry(dut: Any) -> None:
    def body(h: Host) -> None:
        t = h.t2t
        assert h.regs.read("id") == 0x54325431
        assert h.regs.read("version") == 0x00030000
        assert (t.cam_entries, t.slots, t.flows, t.log_records) == (64, 64, h.bench.flows, 128)
        assert t.feed_port == int(dut.FEED_PORT.value)
        assert t.mold_next() == 0
        for address in (0x84, 0xEC):  # no register: SLVERR in both
            with pytest.raises(BusError):
                h.bench.bus.read32(T2T_BASE + address)
        h.check_state()

    await host(dut, 1, body)


@cocotb.test()
async def a_fire_goes_out_stamped_and_commits_at_the_ports_end(dut: Any) -> None:
    def body(h: Host) -> None:
        bench = h.bench
        h.image()
        h.arm()
        bench.pause = 0.0
        bench.gap = 200
        bench.first_beat_cycle = 0
        h.t2t.fire(0)
        h.wait(20)
        assert bench.first_beat_cycle - bench.write_cycle == 3
        # sent, not yet ended: no credit taken, and the next fire is BUSY
        assert h.t2t.credit(0) == 100 and h.drain_log() == []
        h.fire(0)
        assert [r.reason for r in h.drain_log()] == [Reason.BUSY]
        h.quiet()
        assert h.t2t.credit(0) == 99 and h.t2t.outstanding(0) == 1
        (record,) = h.drain_log()
        assert record.reason == Reason.COMMITTED and record.tcp_seq == 1
        assert bench.sent == 1
        bench.gap = None
        for e in range(ENTRIES):
            h.fire(e)
            h.quiet()
        reasons = [r.reason for r in h.drain_log()]
        assert reasons[3] == Reason.BAD_TEMPLATE and reasons[7] == (
            Reason.NOT_OWNED if bench.flows < 16 else Reason.COMMITTED
        )
        h.check_state()
        h.check_tables()

    await host(dut, 2, body)


@cocotb.test()
async def random_host_and_port_events_match_the_model(dut: Any) -> None:
    count = 500 if int(dut.FLOWS.value) == 2 else 120

    def body(h: Host) -> None:
        h.image()
        h.arm()
        h.random_ops(count)
        h.check_state()
        h.check_tables()

    bench = await host(dut, 3, body)
    dut._log.info(
        f"{bench.cycle} cycles, {bench.sent} orders, {bench.records} records,"
        f" reasons {sorted(r.name for r in bench.reasons)}"
    )
    if count == 500:
        missing = {
            Reason.COMMITTED, Reason.BUSY, Reason.NO_CREDIT, Reason.KILL, Reason.DISARMED,
            Reason.NOT_OWNED, Reason.BAD_TEMPLATE, Reason.WATCHDOG, Reason.BUCKET,
            Reason.OUTSTANDING, Reason.POISON_RATE, Reason.DISARM_LINK, Reason.DISARM_SESSION,
        } - bench.reasons  # fmt: skip
        assert not missing, missing


@cocotb.test()
async def a_full_log_ring_drops_and_counts(dut: Any) -> None:
    def body(h: Host) -> None:
        h.quiet()
        h.drain_log()
        for _ in range(140):  # arm_all clear: each fire is a record
            h.t2t.fire(0)
            h.wait(12)
        assert h.t2t.counters()[Reason.LOG_DROP] == 12
        assert len(h.drain_log()) == 128
        h.fire(0)
        assert len(h.drain_log()) == 1

    await host(dut, 4, body)


@cocotb.test()
async def a_header_length_past_a_slot_sends_the_cut_frame(dut: Any) -> None:
    def body(h: Host) -> None:
        h.lengths[0] = MAX_FRAME
        h.image()
        h.arm()
        row = header_words(frame(0, MAX_FRAME)[:HEADER_BYTES], MAX_FRAME)
        row[12] = 1000
        h.row(Table.HEADERS, 0, row)
        h.swap()
        h.bench.skip_words = {7}  # order_end: the model counts 1000 bytes, the card the 240 sent
        h.fire(0)
        h.quiet()
        (record,) = h.drain_log()
        assert (record.reason, record.order_end) == (Reason.COMMITTED, cut_end(MAX_FRAME))

    await host(dut, 5, body)


@cocotb.test()
async def a_poison_in_the_cycle_of_the_hosts_clear_keeps_the_flag(dut: Any) -> None:
    """The limiter's rise wins over the clear (docs/t2t.md), and the register shows it."""

    def body(h: Host) -> None:
        bench = h.bench
        h.image()
        h.arm()
        h.regs.write("limits", word("limits", bucket_burst=8, poison_burst=1))
        h.regs.write("bucket_period", 0)
        h.regs.write("poison_period", 3_000_000)
        h.fire(4)  # takes the only poison token: the flag rises
        h.quiet()
        assert h.regs.read("risk_status") == 1
        h.regs.write("poison_period", 0)  # the limiter fills, the flag stays
        h.wait(20)
        h.regs.write("poison_period", 3_000_000)
        bench.gap = 1000
        h.t2t.fire(4)
        h.wait(100)
        assert bench.end_at is not None
        # the write's handshakes are 2 cycles after this call; the register block takes it the next
        bench.end_at = bench.cycle + 3
        ends_at = bench.end_at
        h.regs.write("risk_status", word("risk_status", poison_limited=1))
        assert ends_at == bench.write_cycle + 1, "the poison and the clear in one cycle"
        h.quiet()
        bench.model.poison_limited = True  # the model takes the poison first, then the clear
        assert h.regs.read("risk_status") == 1
        h.regs.write("risk_status", word("risk_status", poison_limited=1))
        assert h.regs.read("risk_status") == 0
        h.check_state()

    await host(dut, 6, body)


@cocotb.test()
async def a_fire_in_the_cycles_of_an_orders_end_is_busy(dut: Any) -> None:
    """In hot_tx_end's cycle and the next, the gates still see the credit, so BUSY stops the
    fire; its record follows the commit's and holds the credit left."""

    def body(h: Host) -> None:
        bench = h.bench
        h.image()
        h.arm()
        for after in (0, 1):
            h.t2t.set_credit(0, 1)
            h.quiet()
            h.drain_log()
            bench.gap = 1000
            h.t2t.fire(0)
            h.wait(100)
            # the write's handshakes are 2 cycles after this call, its strobe 2 after them
            bench.end_at = ends_at = bench.cycle + 4 - after
            h.t2t.fire(0)
            assert ends_at + after == bench.write_cycle + 2, "the fire strobes at the end"
            h.quiet()
            records = h.drain_log()
            assert [(r.reason, r.credit) for r in records] == [
                (Reason.COMMITTED, 0),
                (Reason.BUSY, 0),
            ]
        h.check_state()

    await host(dut, 7, body)


@cocotb.test()
async def a_gate_stop_in_the_cycles_of_an_orders_end_logs_in_time_order(dut: Any) -> None:
    """A fire another gate stops, in hot_tx_end's cycle, logs ahead of the commit; in the next
    cycle the commit is logged already, so the stop's record follows it."""

    def body(h: Host) -> None:
        bench = h.bench
        h.image()
        h.arm()
        for after, order in (
            (0, (Reason.NO_CREDIT, Reason.COMMITTED)),
            (1, (Reason.COMMITTED, Reason.NO_CREDIT)),
        ):
            h.t2t.set_credit(0, 1)
            h.t2t.set_credit(1, 0)
            h.quiet()
            h.drain_log()
            bench.gap = 1000
            h.t2t.fire(0)
            h.wait(100)
            bench.end_at = ends_at = bench.cycle + 4 - after
            h.t2t.fire(1)
            assert ends_at + after == bench.write_cycle + 2, "the fire strobes at the end"
            h.quiet()
            assert tuple(r.reason for r in h.drain_log()) == order
        h.check_state()

    await host(dut, 8, body)


@cocotb.test()
async def a_bucket_stop_after_its_own_entrys_end_logs_the_credit_left(dut: Any) -> None:
    """In the cycle after hot_tx_end the gates still see the entry's credit, so the fire reaches
    the bucket; its record, read in its own cycle, shows the credit the commit left."""

    def body(h: Host) -> None:
        bench = h.bench
        h.image()
        h.arm()
        h.regs.write("bucket_period", 1 << 30)
        h.regs.update("limits", bucket_burst=1)
        h.t2t.set_credit(0, 1)
        h.quiet()
        h.drain_log()
        bench.gap = 1000
        h.t2t.fire(0)
        h.wait(100)
        bench.end_at = bench.cycle + 3
        h.t2t.fire(0)
        h.quiet()
        records = h.drain_log()
        assert [(r.reason, r.credit) for r in records] == [
            (Reason.COMMITTED, 0),
            (Reason.BUCKET, 0),
        ]
        h.check_state()

    await host(dut, 9, body)


@pytest.mark.parametrize("flows, feed_port", [(2, 0), (16, 1)])
def test_t2t_top(flows: int, feed_port: int) -> None:
    run("t2t_top", __file__, parameters={"FLOWS": flows, "FEED_PORT": feed_port})
