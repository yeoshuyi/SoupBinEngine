"""cocotb tests for t2t_log against the card model's log and counters (MockT2t._log, _count,
_disarm).

The bench stands in for t2t_risk, t2t_fire, the order port and the host, with their timing: an
event of cycle t clears or takes credits from t + 1, its disarm records come from t + 2, and fire
stops and ends come in their own cycle. The model handles the events of a cycle in its own order.
"""

from __future__ import annotations

import random
from collections import deque
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge

from sw.hal.mock_t2t import LOG_SIZE, MockT2t
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import ALL_ENTRIES, SEVERAL_ENTRIES, LogRecord, Reason, word
from tb.runner import run

ENTRIES = 64
RECORD_WORDS = 16
# cycles from an event to log_head moving past its record, with nothing in the way
DISARM_LATENCY, STOP_LATENCY, END_LATENCY, BUSY_LATENCY = 5, 6, 7, 7
BUSY_AFTER_END_LATENCY = 8
STOPS = (
    Reason.KILL,
    Reason.WATCHDOG,  # also a disarm reason: a stop and a record can share a cycle
    Reason.NO_CREDIT,
    Reason.DISARMED,
    Reason.BAD_TEMPLATE,
    Reason.BUCKET,
    Reason.BUSY,
    Reason.BUSY,
    Reason.BUSY,
)
ENDS = (Reason.COMMITTED, Reason.COMMITTED, Reason.BAD_TEMPLATE)
DISARMS = (
    Reason.WATCHDOG,
    Reason.DISARM_LINK,
    Reason.DISARM_SESSION,
    Reason.MOLD_GAP,
    Reason.MOLD_DUPLICATE,
    Reason.DISARM_STATE,
)
INPUTS = (
    "rec_valid",
    "rec_reason",
    "rec_entry",
    "rec_flow",
    "rec_type",
    "rec_obid",
    "rec_seq",
    "rec_ts",
    "count_up",
    "bucket_take",
    "stop",
    "stop_reason",
    "stop_entry",
    "stop_flow",
    "stop_order_end",
    "commit",
    "poison",
    "end_reason",
    "end_entry",
    "end_flow",
    "end_sof",
    "end_order_end",
    "credits",
    "tx_seq_valid",
    "tx_seq",
    "log_tail",
    "log_rd_en",
    "log_rd_row",
    "log_rd_word",
    "now",
    "end_feed",
    "trig_stop",
    "trig_stop_reason",
    "trec_valid",
    *(f"trec_{n}" for n in ("entry", "flow", "credit", "confirmed", "type", "obid", "seq", "sof")),
    *(f"trec_{n}" for n in ("fire", "order_end", "verdict", "price", "quantity")),
    *(f"ord_{n}" for n in ("confirmed", "type", "obid", "seq", "fire", "order_end")),
    *(f"ord_{n}" for n in ("verdict", "price", "quantity")),
)


class Bench:
    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.now = 0
        self.model = MockT2t(
            16,
            owned=lambda flow: True,
            send=lambda flow, frame, poison: (poison, 0),
            now=lambda: self.now,
            link=lambda: [True, True],
        )
        self.card_credits = [0] * ENTRIES
        self.tail = 0
        self.checked = 0  # the head up to which records have been read back
        self.records: dict[int, deque[dict[str, int]]] = {}  # disarm records, by cycle

    async def start(self) -> None:
        Clock(self.dut.clk, 6, unit="ns").start()
        for name in INPUTS:
            getattr(self.dut, name).value = 0
        self.dut.rst.value = 1
        await ClockCycles(self.dut.clk, 4)
        self.dut.rst.value = 0
        await ClockCycles(self.dut.clk, 8)
        await FallingEdge(self.dut.clk)

    def drive(self, **values: int) -> None:
        for name, value in values.items():
            getattr(self.dut, name).value = value

    async def step(self, **values: int) -> None:
        """One cycle with these inputs; strobes not named are 0. Pending disarm records and the
        card's credits are driven too."""
        record = self.records.pop(self.now, deque([{}]))[0]
        strobes = dict.fromkeys(
            ("rec_valid", "count_up", "bucket_take", "stop", "commit", "poison", "tx_seq_valid",
             "trig_stop", "trec_valid", "end_feed"), 0
        )  # fmt: skip
        packed = sum(c << 8 * e for e, c in enumerate(self.card_credits))
        self.drive(**{**strobes, "now": self.now, "credits": packed, **record, **values})
        await FallingEdge(self.dut.clk)
        self.now += 1

    async def idle(self, cycles: int) -> None:
        for _ in range(cycles):
            await self.step()

    # events of the current cycle, in the model

    def arm(self) -> None:
        """A host credit write; the card's credits show it from the next cycle."""
        for _ in range(self.rng.randrange(1, 8)):
            entry, value = self.rng.randrange(ENTRIES), self.rng.choice([0, 1, 2, 5, 255])
            self.model.credits[entry] = value

    def entry(self) -> int:
        return self.rng.choice([0, 1, 2, 3, ENTRIES - 1, self.rng.randrange(ENTRIES)])

    def disarm(self) -> int:
        """A disarm event: its records go to the cycles from now + 2. The count of records."""
        reason = self.rng.choice(DISARMS)
        flow = self.rng.randrange(16)
        msg_type, obid, seq = 0, 0, 0
        entries: list[int] | None = None
        if reason is Reason.DISARM_SESSION:
            entries = self.rng.sample(range(ENTRIES), self.rng.choice([1, 1, 3]))
        if reason is Reason.DISARM_STATE:
            entries, msg_type, obid = [self.entry()], ord("O"), self.rng.getrandbits(32)
        if reason in (Reason.MOLD_GAP, Reason.MOLD_DUPLICATE, Reason.DISARM_STATE):
            seq = self.rng.getrandbits(64)
        events = self.rng.choice([1, 1, 1, 2, 4]) if reason is Reason.DISARM_LINK else 1
        for i in range(events):
            ts = self.now - self.rng.choice([0, 0, 3])
            self.model._disarm(reason, ts, entries, flow, msg_type, obid, seq)
            entry = ALL_ENTRIES
            if entries is not None:
                entry = entries[0] if len(entries) == 1 else SEVERAL_ENTRIES
            self.records[self.now + 2 + i] = deque(
                [
                    {
                        "rec_valid": 1,
                        "rec_reason": reason,
                        "rec_entry": entry,
                        "rec_flow": flow,
                        "rec_type": msg_type,
                        "rec_obid": obid,
                        "rec_seq": seq,
                        "rec_ts": ts,
                        "count_up": 1 << reason,
                    }
                ]
            )
        return events

    def outcome(
        self, reason: Reason, entry: int, flow: int, sof: int, order_end: int, tcp_seq: int
    ) -> None:
        credit = self.model.credits[entry]
        self.model._count(reason)
        self.model._log(
            LogRecord(
                reason, entry, flow, False, 0, 0, 0, sof, 0, order_end, 0, 0, 0, tcp_seq, credit
            )
        )

    def stop(self, reason: Reason) -> dict[str, int]:
        entry, flow, order_end = self.entry(), self.rng.randrange(16), self.rng.randrange(64)
        self.outcome(reason, entry, flow, self.now, order_end, 0)
        return {
            "stop": 1,
            "stop_reason": reason,
            "stop_entry": entry,
            "stop_flow": flow,
            "stop_order_end": order_end,
        }

    def end(self, reason: Reason, order: dict[str, int], tcp_seq: int) -> dict[str, int]:
        entry = order["end_entry"]
        if reason is Reason.COMMITTED:
            self.model.credits[entry] = max(0, self.model.credits[entry] - 1)
        self.outcome(
            reason,
            entry,
            order["end_flow"],
            order["end_sof"],
            order["end_order_end"],
            tcp_seq,
        )
        poisoned = reason is not Reason.COMMITTED
        return {"commit": not poisoned, "poison": poisoned, "end_reason": reason, **order}

    def order(self) -> dict[str, int]:
        return {
            "end_entry": self.entry(),
            "end_flow": self.rng.randrange(16),
            "end_sof": self.now,
            "end_order_end": self.rng.randrange(64),
        }

    # the host

    def head(self) -> int:
        return int(self.dut.log_head.value)

    async def read(self, row: int) -> list[int]:
        words = []
        for k in range(RECORD_WORDS):
            await self.step(log_rd_en=1, log_rd_row=row, log_rd_word=k)
            words.append(int(self.dut.log_rd_data.value))  # 1 cycle after log_rd_en
            await self.step()
        return words

    async def check(self) -> None:
        """Head, counters and the records written since the last check, once all is quiet."""
        assert self.head() == self.model.log_head
        counts = self.dut.count.value.to_unsigned()
        got = [counts >> 32 * i & 0xFFFFFFFF for i in range(32)]
        assert got == self.model.counts
        while self.checked != self.model.log_head:
            row = self.checked % LOG_SIZE
            words = await self.read(row)
            assert LogRecord.from_words(words) == LogRecord.from_words(self.model.log[row])
            assert words == self.model.log[row]
            self.checked = (self.checked + 1) % (2 * LOG_SIZE)

    async def drain_host(self, records: int) -> None:
        """The host moves log_tail past `records` records and waits until the card has seen it."""
        self.tail = (self.tail + records) % (2 * LOG_SIZE)
        self.model.write32(BLOCK.register("log_tail").address(), word("log_tail", value=self.tail))
        self.drive(log_tail=self.tail)
        await self.idle(records + 8)

    def unread(self) -> int:
        return (self.model.log_head - self.tail) % (2 * LOG_SIZE)


async def burst(bench: Bench, cycles: int) -> None:
    """Random events. Fires are at least 4 cycles apart, as register writes are. A disarm event
    waits until the last one's records are out, and does not come right after a cycle with both
    a BUSY stop and an end (the header's case of another order)."""
    rng = bench.rng
    order: dict[str, int] | None = None
    seq, ends_in, next_fire, next_disarm, ended_at = 0, 0, 0, 0, -2
    for _ in range(cycles):
        values: dict[str, int] = {}
        ending = order is not None and ends_in == 0
        busy = order is not None
        stop_now = bench.now >= next_fire and rng.random() < (0.9 if ending else 0.15)
        # in the cycle after an end the fire logic is still busy
        after_end = bench.now == ended_at + 1
        reason = Reason.BUSY if after_end else rng.choice(STOPS)
        if stop_now and reason is not Reason.BUSY:
            values.update(bench.stop(reason))
            next_fire = bench.now + 4
        if bench.now >= next_disarm and rng.random() < (0.5 if ending or stop_now else 0.05):
            next_disarm = bench.now + bench.disarm() + 3
        if order is not None and ending:
            end_reason = rng.choice(ENDS)
            late_seq = rng.random() < 0.2  # in the end's own cycle
            if late_seq:
                seq = rng.getrandbits(32)
                values.update(tx_seq_valid=1, tx_seq=seq)
            values.update(bench.end(end_reason, order, seq))
            order, ended_at = None, bench.now
        if stop_now and reason is Reason.BUSY:
            values.update(bench.stop(reason))
            next_fire = bench.now + 4
            if ending:
                next_disarm = max(next_disarm, bench.now + 2)
        may_fire = not busy and not stop_now and not after_end and bench.now >= next_fire
        if may_fire and rng.random() < 0.2:
            bench.model._count(Reason.FIRED)
            order, ends_in, seq = bench.order(), rng.randrange(4, 30), 0
            values["bucket_take"] = 1
            next_fire = bench.now + 4
        elif order is not None:
            ends_in -= 1
            if ends_in == 2 and rng.random() < 0.8:  # else the frame is never stamped
                seq = rng.getrandbits(32)
                values.update(tx_seq_valid=1, tx_seq=seq)
        quiet = "commit" not in values and "poison" not in values and "stop" not in values
        if quiet and rng.random() < 0.05:
            bench.arm()
        credits_next = list(bench.model.credits)
        await bench.step(**values)
        bench.card_credits = credits_next  # seen from the next cycle
    if order is not None:
        await bench.step(**bench.end(Reason.COMMITTED, order, seq))
        bench.card_credits = list(bench.model.credits)


@cocotb.test()
async def records_and_counters_match_the_model(dut: Any) -> None:
    bench = Bench(dut, seed=170)
    await bench.start()
    full_rounds = 0
    for round_no in range(60):
        await burst(bench, bench.rng.choice([60, 200, 500]))
        await bench.idle(20)
        await bench.check()
        full_rounds += bench.unread() == LOG_SIZE
        # the host is away for some rounds, so the ring stays full
        if round_no % 10 not in (6, 7):
            unread = bench.unread()
            await bench.drain_host(bench.rng.choice([unread, unread, bench.rng.randint(0, unread)]))
    assert bench.model.counts[Reason.LOG_DROP] > 100 and full_rounds > 5
    assert bench.model.counts[Reason.COMMITTED] > 200 and bench.model.counts[Reason.BUSY] > 100


async def cycles_to_head(bench: Bench, records: int = 1) -> list[int]:
    """The cycles, counted from the cycle just driven, at which log_head has moved past each of
    the next `records` records."""
    seen: list[int] = []
    cycle, head = 0, bench.checked
    while len(seen) < records:
        await bench.step()
        cycle += 1
        assert cycle < 40, "no record"
        if bench.head() != head:
            assert bench.head() == (head + 1) % (2 * LOG_SIZE)
            head = bench.head()
            seen.append(cycle + 1)
    return seen


@cocotb.test()
async def records_show_after_the_stated_latency(dut: Any) -> None:
    bench = Bench(dut, seed=1)
    await bench.start()
    bench.arm()
    bench.card_credits = list(bench.model.credits)

    bench.disarm()
    record = bench.records.pop(bench.now + 2)
    bench.records = {bench.now: record}
    await bench.step()
    assert await cycles_to_head(bench) == [DISARM_LATENCY]
    await bench.check()

    await bench.step(**bench.stop(Reason.KILL))
    assert await cycles_to_head(bench) == [STOP_LATENCY]
    await bench.check()

    await bench.step(**bench.end(Reason.COMMITTED, bench.order(), 0))
    assert await cycles_to_head(bench) == [END_LATENCY]
    await bench.check()

    await bench.step(**bench.stop(Reason.BUSY))
    assert await cycles_to_head(bench) == [BUSY_LATENCY]
    await bench.check()

    # the same reason from a stop and an end in one cycle: counted twice
    order = bench.order()
    values = bench.stop(Reason.BAD_TEMPLATE)  # the model logs it before the end
    values.update(bench.end(Reason.BAD_TEMPLATE, order, 0))
    await bench.step(**values)
    await bench.idle(20)
    await bench.check()

    values = bench.end(Reason.COMMITTED, bench.order(), 0)
    values.update(bench.stop(Reason.BUSY))
    await bench.step(**values)
    assert await cycles_to_head(bench, 2) == [END_LATENCY, BUSY_AFTER_END_LATENCY]
    await bench.check()


@cocotb.test()
async def reports_that_overflow_the_queue_count_as_log_drops(dut: Any) -> None:
    bench = Bench(dut, seed=2)
    await bench.start()
    queue, sent = int(dut.Q.value), 12
    disarm = {"rec_valid": 1, "rec_reason": Reason.WATCHDOG, "count_up": 1 << Reason.WATCHDOG}
    for _ in range(sent):
        await bench.step(**disarm, stop=1, stop_reason=Reason.KILL)
    for _ in range(3):
        await bench.step(**disarm)
    await bench.idle(30)
    counts = dut.count.value.to_unsigned()
    assert counts >> 32 * Reason.KILL & 0xFFFFFFFF == sent
    assert counts >> 32 * Reason.LOG_DROP & 0xFFFFFFFF == sent - queue
    assert bench.head() == sent + 3 + queue


def message(rng: random.Random, reason: Reason, sof: int) -> LogRecord:
    """A record of a feed message's trigger, every field its own."""
    return LogRecord(
        reason, rng.randrange(ENTRIES), rng.randrange(16), rng.random() < 0.5,
        rng.choice(b"AECDP"), rng.getrandbits(32), rng.getrandbits(64), sof,
        rng.getrandbits(14), rng.getrandbits(15), rng.getrandbits(14),
        rng.getrandbits(31) - (1 << 30), rng.getrandbits(64), 0, rng.randrange(256),
    )  # fmt: skip


def fields(prefix: str, r: LogRecord) -> dict[str, int]:
    """The record's message fields, as t2t_trig_record gives them (trec_* or ord_*)."""
    out = {
        "confirmed": int(r.confirmed), "type": r.msg_type, "obid": r.order_book_id,
        "seq": r.sequence, "fire": r.fire, "order_end": r.order_end, "verdict": r.verdict,
        "price": r.price & 0xFFFFFFFF, "quantity": r.quantity,
    }  # fmt: skip
    return {f"{prefix}_{name}": value for name, value in out.items()}


def trec(r: LogRecord) -> dict[str, int]:
    return {
        "trec_valid": 1, "trec_entry": r.entry, "trec_flow": r.flow, "trec_credit": r.credit,
        "trec_sof": r.sof, **fields("trec", r),
    }  # fmt: skip


def trig(r: LogRecord) -> dict[str, int]:
    return {"trig_stop": 1, "trig_stop_reason": r.reason}


def expect(bench: Bench, *records: LogRecord) -> None:
    """The model counts and logs them, in this order."""
    for r in records:
        bench.model._count(r.reason)
        bench.model._log(r)


def feed_end(bench: Bench, r: LogRecord) -> dict[str, int]:
    """The commit of a trigger's order with r's fields; ord_* hold them in its cycle."""
    bench.card_credits[r.entry] = r.credit
    return {
        "commit": 1, "end_feed": 1, "end_reason": r.reason, "end_entry": r.entry,
        "end_flow": r.flow, "end_sof": r.sof, **fields("ord", r),
    }  # fmt: skip


@cocotb.test()
async def a_triggers_records_keep_their_place_and_carry_the_message(dut: Any) -> None:
    bench = Bench(dut, seed=3)
    await bench.start()
    rng = bench.rng

    # its fields a few cycles after the stop, a commit between: the stop was first
    stopped = message(rng, Reason.BUSY, 100)
    order = message(rng, Reason.COMMITTED, 90)
    expect(bench, stopped, order)
    await bench.step(**trig(stopped))
    await bench.step(**feed_end(bench, order))
    await bench.idle(3)
    assert bench.head() == 0, "the commit waits for the stop's record"
    await bench.step(**trec(stopped))
    await bench.idle(20)
    await bench.check()

    # in one cycle with a commit: a line gate's stop after it, another gate's before it
    for reason in (Reason.BUSY, Reason.DEADLINE, Reason.RULE_MISS, Reason.NO_CREDIT, Reason.KILL):
        stopped = message(rng, reason, 200)
        order = message(rng, Reason.COMMITTED, 190)
        first, second = (stopped, order) if reason in (Reason.KILL, Reason.NO_CREDIT) else (
            order, stopped)  # fmt: skip
        expect(bench, first, second)
        await bench.step(**trig(stopped), **feed_end(bench, order))
        await bench.step(**trec(stopped))
        await bench.idle(20)
        await bench.check()

    # a host fire's stop behind a waiting one, then a host order's end: none of its fields
    stopped = message(rng, Reason.NO_CREDIT, 300)
    expect(bench, stopped)
    await bench.step(**trig(stopped))
    host = bench.stop(Reason.KILL)
    await bench.step(**host)
    await bench.idle(5)
    await bench.step(**trec(stopped))
    await bench.idle(20)
    await bench.check()
    await bench.step(**bench.end(Reason.COMMITTED, bench.order(), 7), tx_seq_valid=1, tx_seq=7)
    await bench.idle(20)
    await bench.check()


@cocotb.test()
async def a_disarm_passes_a_waiting_stop_and_a_lost_stop_takes_its_record(dut: Any) -> None:
    bench = Bench(dut, seed=4)
    await bench.start()
    rng, queue = bench.rng, int(dut.Q.value)
    disarm = {"rec_valid": 1, "rec_reason": Reason.WATCHDOG, "count_up": 1 << Reason.WATCHDOG}
    watchdog = LogRecord(Reason.WATCHDOG, 0, 0, False, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)

    # disarm records without a gap fill the queue with stops; the last two find no place
    stops = [message(rng, Reason.NO_CREDIT, 100 + i) for i in range(queue + 2)]
    for r in stops:
        expect(bench, watchdog)
        await bench.step(**disarm, **trig(r))
        expect(bench, watchdog)
        await bench.step(**disarm, **trec(r))
    for r in stops[:queue]:
        expect(bench, r)
    bench.model.counts[Reason.NO_CREDIT] += 2
    bench.model.counts[Reason.LOG_DROP] += 2
    await bench.idle(30)
    await bench.check()

    # a stop after that has its own record
    stopped = message(rng, Reason.BUSY, 400)
    expect(bench, watchdog, stopped)
    await bench.step(**trig(stopped))
    await bench.step(**disarm)
    await bench.idle(4)
    await bench.step(**trec(stopped))
    await bench.idle(20)
    await bench.check()


@pytest.mark.parametrize("parameters", [{"N": ENTRIES, "SLOTS": LOG_SIZE}])
def test_t2t_log(parameters: dict[str, object]) -> None:
    run("t2t_log", __file__, parameters)
