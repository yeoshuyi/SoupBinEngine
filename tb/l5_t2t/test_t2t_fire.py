"""cocotb tests for t2t_fire against the card model's host fire (MockT2t.fire), cycle by cycle.
t2t_fire runs on the t2t_inflight that holds its orders (t2t_fire_inflight.sv).

The bench stands in for the risk gate, the CAM and header rows, t2t_emit and the order port. The
model keeps the card's state and decides what each fire does. On a quiet port its commit and BUSY
times are the card's; where the emitter stalls or the port reports late, the bench moves them.
"""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from sw.hal.mock_t2t import FCS, PREAMBLE, TX_START, MockT2t, beat
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import HEADER_BYTES, MAX_FRAME, CamEntry, LogRecord, Reason, Table, word
from tb.runner import run

ENTRIES = 64
# len mod 8 of 0, 1, 4, 5 and 7, the two ends of the frame range, and rows a host should not write
LENGTHS = (HEADER_BYTES + 1, 56, 57, 60, 61, 171, 239, MAX_FRAME, MAX_FRAME + 1, 256, 1 << 31)
BAD_LENGTHS = (0, HEADER_BYTES)


def order_end(length: int) -> int:
    """The model's last beat of a host fire's frame, counted from the fire."""
    return TX_START + beat(PREAMBLE + min(length, MAX_FRAME) + FCS - 1)


def port_end(fire: int, length: int) -> int:
    """The hot_tx_end cycle on a quiet order port: go and beat 0 at fire + 1, a beat a cycle, and
    the port's report two cycles after the last (test_top_t2t measures it on the real MAC)."""
    return fire + 2 + (min(length, MAX_FRAME) + 7) // 8


class Bench:
    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.flows = int(dut.F.value)
        self.now = 0
        self.owned = set(range(self.flows))
        self.records: list[LogRecord] = []
        self.sent: list[tuple[int, bytes]] = []
        self.poison_next = False
        self.model = MockT2t(
            self.flows,
            owned=lambda flow: flow in self.owned,
            send=self._send,
            now=lambda: self.now,
            link=lambda: [True, True],
        )
        self.model._log = lambda record, sent=None: self.records.append(record)  # type: ignore[method-assign]
        for name, value in (("bucket_period", 0), ("poison_period", 0)):
            self.write(name, value)
        self.write("ctrl", word("ctrl", arm_all=1))
        self.go_at: int | None = None  # the cycle go must be high
        self.go_fields = (0, 0, 0)
        self.emit_end = -1  # the last cycle the emitter is busy
        self.end_at: int | None = None  # the hot_tx_end cycle of the order in flight
        self.end_poisoned = False
        self.in_flight: LogRecord | None = None

    def write(self, name: str, value: int) -> None:
        self.model.write32(BLOCK.register(name).address(0), value)

    def _send(self, flow: int, frame: bytes, poison: bool) -> tuple[bool, int]:
        self.sent.append((flow, frame))
        return self.poison_next, 0

    def bank(self, table: Table) -> list[list[int]]:
        return self.model.banks[self.model.active][table]

    def row(self, entry: int, flow: int, slot: int, valid: bool = True) -> None:
        self.bank(Table.CAM)[entry] = CamEntry(7, flow, slot, valid=valid).words()

    def length(self, flow: int, length: int) -> None:
        self.bank(Table.HEADERS)[flow][12] = length

    def cam(self, entry: int) -> CamEntry:
        return CamEntry.from_words(self.bank(Table.CAM)[entry])

    def header_length(self, flow: int) -> int:
        return self.bank(Table.HEADERS)[flow][12] if flow < self.flows else 0

    def gate(self, entry: int) -> Reason | None:
        """risk_gate's answer: the model's gates, without the CAM row's valid bit."""
        m, flow = self.model, self.cam(entry).flow
        limit = BLOCK.register("limits").field("max_outstanding").get(m._reg("limits"))
        burst = BLOCK.register("limits").field("bucket_burst").get(m._reg("limits"))
        period = m._reg("bucket_period")
        if m.killed:
            return Reason.KILL
        if m.expired:
            return Reason.WATCHDOG
        if not m._field("ctrl", "arm_all"):
            return Reason.DISARMED
        if not m.credits[entry]:
            return Reason.NO_CREDIT
        if flow >= self.flows or flow not in self.owned:
            return Reason.NOT_OWNED
        if self.header_length(flow) <= HEADER_BYTES:
            return Reason.BAD_TEMPLATE
        if limit and m.outstanding[flow] >= limit:
            return Reason.OUTSTANDING
        if period and m.buckets[flow].refill(self.now - 1, period, burst) == 0:
            return Reason.BUCKET
        poison_period = m._reg("poison_period")
        poison_burst = BLOCK.register("limits").field("poison_burst").get(m._reg("limits"))
        if poison_period and m.poisons.refill(self.now - 1, poison_period, poison_burst) == 0:
            return Reason.POISON_RATE
        return None

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6.2, unit="ns").start()
        for name in (
            "now", "fire_wr", "fire_entry", "allow", "reason", "cam_valid", "cam_flow",
            "cam_slot", "len", "header_ok", "hot_tx_end", "hot_tx_poisoned",
        ):  # fmt: skip
            getattr(dut, name).value = 0
        dut.emit_idle.value = 1
        dut.rst.value = 1
        await ClockCycles(dut.clk, 3)
        await FallingEdge(dut.clk)
        dut.rst.value = 0

    async def cycle(
        self,
        fire: int | None = None,
        stall: int = 0,
        drain: int = 0,
        poison: bool = False,
        early: bool = False,
    ) -> Reason | None:
        """One cycle, from a falling edge to the next, checking every output. `fire` strobes an
        entry. If it goes, the emitter runs `stall` cycles late and hot_tx_end comes `drain`
        cycles after its quiet-port time, poisoned or not; `early` puts hot_tx_end right after
        go, which no port does, to show BUSY holding to order_end. Returns a stopped fire's
        reason, or FIRED."""
        dut, now = self.dut, self.now
        go = now == self.go_at
        assert int(dut.go.value) == go, f"go in cycle {now}"
        if go:
            got = (int(dut.go_flow.value), int(dut.go_slot.value), int(dut.go_len.value))
            assert got == self.go_fields
        ending = now == self.end_at
        dut.now.value = now
        dut.emit_idle.value = int(now > self.emit_end)
        # the port only raises poisoned with end; a stray end is ignored with nothing in flight
        stray = self.in_flight is None and self.rng.random() < 0.05
        dut.hot_tx_end.value = int(ending or stray)
        dut.hot_tx_poisoned.value = int(ending and self.end_poisoned)

        self.model._catch_up(now - 1, before=True)  # the gate answers from the cycle before
        entry = self.rng.randrange(ENTRIES) if fire is None else fire
        cam = self.cam(entry)
        length = self.header_length(cam.flow)
        stop = self.gate(entry)
        dut.fire_wr.value = int(fire is not None)
        dut.fire_entry.value = entry
        dut.allow.value = int(stop is None)
        dut.reason.value = 0 if stop is None else int(stop)
        dut.cam_valid.value = int(cam.valid)
        dut.cam_flow.value = cam.flow
        dut.cam_slot.value = cam.slot
        dut.len.value = length
        dut.header_ok.value = int(length > HEADER_BYTES)
        await ReadOnly()

        ended = self._check_end(ending)
        result = None
        fired = False
        if fire is not None:
            result = self._fire(fire, poison, ended)
            fired = result is Reason.FIRED
        assert int(dut.stop.value) == (result is not None and not fired)
        assert int(dut.bucket_take.value) == fired
        if fired:
            assert int(dut.bucket_flow.value) == cam.flow
            self._launch(entry, stall, drain, poison, early)
        elif result is not None:
            record = self.records[-1]
            got_stop = (
                Reason(int(dut.stop_reason.value)),
                int(dut.stop_entry.value),
                int(dut.stop_flow.value),
                int(dut.stop_order_end.value),
            )
            assert got_stop == (record.reason, record.entry, record.flow, record.order_end)
            assert (record.sof, record.fire) == (now, 0)
        assert int(dut.swap_hold.value) == (fired or go or now <= self.emit_end), f"cycle {now}"
        await FallingEdge(dut.clk)
        self.now += 1
        return result

    def _check_end(self, ending: bool) -> LogRecord | None:
        """The commit or poison of this cycle. The model's gates see it two cycles on, when the
        card's risk gate has it."""
        dut = self.dut
        assert int(dut.commit.value) == (ending and not self.end_poisoned), f"cycle {self.now}"
        assert int(dut.poison.value) == (ending and self.end_poisoned), f"cycle {self.now}"
        if not ending:
            return None
        sent = self.in_flight
        assert sent is not None
        got = (
            Reason(int(dut.end_reason.value)),
            int(dut.end_entry.value),
            int(dut.end_flow.value),
            int(dut.end_sof.value),
            int(dut.end_order_end.value),
        )
        reason = Reason.BAD_TEMPLATE if self.end_poisoned else Reason.COMMITTED
        assert got == (reason, sent.entry, sent.flow, sent.sof, sent.order_end)
        self.in_flight, self.end_at = None, None
        return sent

    def _fire(self, entry: int, poison: bool, ended: LogRecord | None) -> Reason:
        model, fired = self.model, self.model.counts[Reason.FIRED]
        before = len(self.records)
        self.poison_next = poison
        model.fire(entry)
        if model.counts[Reason.FIRED] != fired:
            assert self.in_flight is None and ended is None, "one order at a time"
            return Reason.FIRED
        assert len(self.records) > before
        return self.records[-1].reason

    def _launch(self, entry: int, stall: int, drain: int, poison: bool, early: bool) -> None:
        cam = self.cam(entry)
        length = self.header_length(cam.flow)
        cut = min(length, MAX_FRAME)
        flow, frame = self.sent[-1]
        assert (flow, len(frame)) == (cam.flow, cut), "the model sends the length the card does"
        self.go_at = self.now + 1
        self.go_fields = (cam.flow, cam.slot, cut)
        if early:
            self.emit_end = self.go_at
            self.end_at = self.go_at + 1
        else:
            # t2t_emit's last beat: go, then the beats, one held a cycle for the preamble
            self.emit_end = self.go_at - 1 + (cut + 7) // 8 + stall
            self.end_at = port_end(self.now, length) + stall + drain
            assert self.end_at >= self.now + order_end(length)
        self.end_poisoned = poison
        self.in_flight = LogRecord(
            Reason.FIRED, entry, cam.flow, False, 0, 0, 0, self.now, 0, order_end(length),
            0, 0, 0, 0, 0,
        )  # fmt: skip
        model = self.model
        ((modelled, effect),) = model.pending
        if stall == drain == 0 and not early:
            assert (modelled, model.busy_until) == (self.end_at, self.end_at + 1), "the model's"
        model.pending = [(self.end_at, effect)]
        model.busy_until = max(self.end_at + 1, self.now + order_end(length))

    async def idle(self, limit: int = 100) -> None:
        """Until nothing is in flight and the next fire would not be BUSY."""
        for _ in range(limit):
            if self.in_flight is None and self.now > self.model.busy_until:
                self.model._catch_up(self.now - 1, before=True)
                return
            await self.cycle()
        raise AssertionError("the order never ended")

    def one_entry(self, length: int, credits: int, flow: int = 0, entry: int = 5) -> int:
        self.row(entry, flow, 9)
        self.length(flow, length)
        self.model.credits[entry] = credits
        return entry


@cocotb.test()
async def go_follows_the_strobe_and_the_order_ends_at_the_ports_last_beat(dut: Any) -> None:
    bench = Bench(dut, 1)
    await bench.start()
    for length in LENGTHS:
        entry = bench.one_entry(length, credits=1)
        strobe = bench.now
        assert await bench.cycle(entry) is Reason.FIRED
        assert bench.go_at == strobe + 1, "beat 0 is valid 2 cycles after the strobe"
        cut = min(length, MAX_FRAME)
        assert bench.end_at is not None
        assert bench.end_at - (strobe + order_end(length)) == (1 if 1 <= cut % 8 <= 4 else 0)
        await bench.idle()
        assert bench.model.credits[entry] == 0


@cocotb.test()
async def busy_lasts_until_a_cycle_after_the_last_beat(dut: Any) -> None:
    bench = Bench(dut, 2)
    await bench.start()
    for length, stall, drain, early in (
        (HEADER_BYTES + 1, 0, 0, False),
        (171, 0, 3, False),
        (171, 40, 0, False),
        (MAX_FRAME, 0, 0, True),
    ):
        entry = bench.one_entry(length, credits=250)
        strobe = bench.now
        assert await bench.cycle(entry, stall=stall, drain=drain, early=early) is Reason.FIRED
        assert bench.end_at is not None
        free = max(bench.end_at + 2, strobe + order_end(length) + 1)
        while bench.now < free:
            assert await bench.cycle(entry) is Reason.BUSY, f"cycle {bench.now}, free at {free}"
        assert await bench.cycle(entry) is Reason.FIRED
        await bench.idle()


@cocotb.test()
async def the_stop_order_is_the_models(dut: Any) -> None:
    bench = Bench(dut, 3)
    await bench.start()
    entry = bench.one_entry(100, credits=0)
    bench.row(entry, 0, 9, valid=False)
    model = bench.model
    model.outstanding[0] = 1
    bench.write("limits", word("limits", max_outstanding=1))
    model.killed, model.expired = True, True
    bench.write("ctrl", 0)
    bench.owned.clear()

    async def stopped(reason: Reason) -> None:
        assert await bench.cycle(entry) is reason

    await stopped(Reason.KILL)
    model.killed = False
    await stopped(Reason.WATCHDOG)
    model.expired = False
    await stopped(Reason.DISARMED)
    bench.write("ctrl", word("ctrl", arm_all=1))
    await stopped(Reason.NO_CREDIT)
    model.credits[entry] = 1
    await stopped(Reason.NOT_OWNED)
    bench.owned.add(0)
    await stopped(Reason.BAD_TEMPLATE)  # the CAM row, ahead of OUTSTANDING
    bench.row(entry, 0, 9)
    for length in BAD_LENGTHS:
        bench.length(0, length)
        await stopped(Reason.BAD_TEMPLATE)
    bench.length(0, 100)
    await stopped(Reason.OUTSTANDING)
    model.outstanding[0] = 0
    bench.write("poison_period", 1 << 30)  # with poison_burst 0, never a token
    bench.row(entry, 0, 9, valid=False)
    await stopped(Reason.BAD_TEMPLATE)  # the CAM row, ahead of POISON_RATE
    bench.row(entry, 0, 9)
    await stopped(Reason.POISON_RATE)
    bench.write("poison_period", 0)
    assert await bench.cycle(entry) is Reason.FIRED
    await bench.idle()


@cocotb.test()
async def a_stopped_fire_and_the_last_beat_share_a_cycle(dut: Any) -> None:
    bench = Bench(dut, 4)
    await bench.start()
    entry = bench.one_entry(100, credits=5)
    assert await bench.cycle(entry, poison=True) is Reason.FIRED
    while bench.now != bench.end_at:
        await bench.cycle()
    assert await bench.cycle(entry) is Reason.BUSY  # _check_end has seen the poison beside it
    assert bench.in_flight is None


@cocotb.test()
async def random_fires_match_the_model(dut: Any) -> None:
    bench = Bench(dut, 5)
    await bench.start()
    rng, model = bench.rng, bench.model
    entries = range(8)
    bench.write("limits", word("limits", max_outstanding=3, bucket_burst=2))
    bench.write("bucket_period", 90)
    seen: set[Reason] = set()
    for _ in range(20000):
        if rng.random() < 0.02:
            entry = rng.choice(entries)
            flow = rng.randrange(min(16, bench.flows + 1))  # one flow past those built
            bench.row(entry, flow, rng.randrange(64), valid=rng.random() < 0.9)
            model.credits[entry] = rng.choice((0, 1, 2, 250))
        if rng.random() < 0.02:
            flow = rng.randrange(bench.flows)
            bench.length(flow, rng.choice(LENGTHS + BAD_LENGTHS))
            model.outstanding[flow] = 0
        if rng.random() < 0.01:
            bench.owned = {f for f in range(bench.flows) if rng.random() < 0.9}
            model.killed = rng.random() < 0.05
            bench.write("ctrl", word("ctrl", arm_all=int(rng.random() < 0.95)))
        fire = rng.choice(entries) if rng.random() < 0.3 else None
        result = await bench.cycle(
            fire,
            stall=rng.choice((0, 0, 0, 1, 30)),
            drain=rng.choice((0, 0, 1, 2)),
            poison=rng.random() < 0.2,
            early=rng.random() < 0.05,
        )
        if result is not None:
            seen.add(result)
    assert seen >= {
        Reason.FIRED, Reason.BUSY, Reason.NO_CREDIT, Reason.KILL, Reason.DISARMED,
        Reason.NOT_OWNED, Reason.BAD_TEMPLATE, Reason.OUTSTANDING, Reason.BUCKET,
    }  # fmt: skip
    ends = {r.reason for r in bench.records} & {Reason.COMMITTED, Reason.BAD_TEMPLATE}
    assert ends == {Reason.COMMITTED, Reason.BAD_TEMPLATE}


@pytest.mark.parametrize("flows", [16, 3])
def test_t2t_fire(flows: int) -> None:
    harness = Path(__file__).with_name("t2t_fire_inflight.sv")
    run("t2t_fire_inflight", __file__, {"F": flows}, extra_sources=[harness])
