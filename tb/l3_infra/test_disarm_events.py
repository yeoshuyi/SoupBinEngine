"""cocotb tests for disarm_events against the card model's auto-disarm (MockT2t._disarm and
_entries): random watchdog expiries, link losses on masked and unmasked ports, session ends,
MoldUDP64 gaps and duplicates and Order Book State messages, often several in one cycle, over a
CAM with invalid entries and shared books and flows, with entries armed and re-armed at random.
In every cycle the cleared entries are the ones the model disarms, and the records, in order,
are the model's log records. A burst past the queue loses records but never a clear."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import MockT2t
from sw.hal.t2t import CamEntry, LogRecord, Reason, Table
from tb.runner import run

N = 64
BOOKS = [1001, 1002, 1003, 1004, 1005]


class Card:
    """The card model with a CAM, and the records it logs."""

    def __init__(self, rng: random.Random) -> None:
        self.model = MockT2t(4, lambda _: True, lambda *_: (False, 0), lambda: 0,
                             lambda: [True, True])  # fmt: skip
        self.cam = [
            CamEntry(rng.choice(BOOKS), rng.randrange(4), 0, rng.random() < 0.85) for _ in range(N)
        ]
        for e, c in enumerate(self.cam):
            self.model.banks[self.model.active][Table.CAM][e] = c.words()
        self.records: list[LogRecord] = []
        # mypy rejects assigning to a method
        setattr(self.model, "_log", lambda record, sent=None: self.records.append(record))  # noqa: B010

    def armed(self) -> int:
        return sum(1 << e for e, c in enumerate(self.model.credits[:N]) if c)


def of_flow(flow: int) -> Callable[[CamEntry], bool]:
    return lambda c: c.flow == flow


def of_book(book: int) -> Callable[[CamEntry], bool]:
    return lambda c: c.order_book_id == book


def rec(dut: Any) -> tuple[int, ...]:
    return tuple(int(getattr(dut, f"rec_{n}").value)
                 for n in ("reason", "entry", "flow", "type", "obid", "seq", "ts"))  # fmt: skip


def as_tuple(r: LogRecord) -> tuple[int, ...]:
    return (r.reason, r.entry, r.flow, r.msg_type, r.order_book_id, r.sequence, r.sof)


async def start(dut: Any, card: Card) -> None:
    Clock(dut.clk, 6206, unit="ps").start()
    for name in ("wd_expire", "sess_valid", "mold_valid", "state_valid", "state_book",
                 "armed", "disarm_ports"):  # fmt: skip
        getattr(dut, name).value = 0
    dut.lock.value = 0b11
    dut.cam_valid.value = sum(1 << e for e, c in enumerate(card.cam) if c.valid)
    dut.cam_flow.value = sum(c.flow << (4 * e) for e, c in enumerate(card.cam))
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    await FallingEdge(dut.clk)  # the lock is in place before any loss counts


async def collect(dut: Any, got: list[tuple[int, ...]], lost: list[int]) -> None:
    while True:
        await FallingEdge(dut.clk)
        if int(dut.rec_valid.value):
            got.append(rec(dut))
        if int(dut.lost.value):
            lost.append(1)


async def run_events(
    dut: Any, rng: random.Random, cycles: int, rate: float
) -> tuple[Card, list[tuple[int, ...]], list[int]]:
    card = Card(rng)
    await start(dut, card)
    got: list[tuple[int, ...]] = []
    lost: list[int] = []
    cocotb.start_soon(collect(dut, got, lost))
    lock, mask = 0b11, 0b01
    model = card.model
    for now in range(cycles):
        if rng.random() < 0.02:  # the host arms a few entries, or many
            for e in rng.sample(range(N), rng.choice([1, 1, 2, 12])):
                model.credits[e] = rng.randrange(1, 4)
        if rng.random() < 0.002:
            mask = rng.randrange(4)
        before = card.armed()
        wd = rng.random() < rate / 4
        new_lock = lock
        if rng.random() < rate / 2:
            new_lock = lock ^ (1 << rng.randrange(2))
        sess = rng.random() < rate
        mold = rng.random() < rate
        state = rng.random() < rate
        if rng.random() < rate:  # events that meet in one cycle, as a message's gap and state
            wd, sess, mold, state = (rng.random() < 0.3 for _ in range(4))
        flow, book = rng.randrange(4), rng.choice(BOOKS)
        dup, seq, msg = rng.random() < 0.5, rng.getrandbits(64), rng.choice(b"OO")
        ts = [rng.getrandbits(40) for _ in range(3)]

        dut.now.value, dut.armed.value, dut.disarm_ports.value = now, before, mask
        dut.wd_expire.value, dut.lock.value = wd, new_lock
        dut.sess_valid.value, dut.sess_flow.value, dut.sess_ts.value = sess, flow, ts[0]
        dut.mold_valid.value, dut.mold_dup.value = mold, dup
        dut.mold_seq.value, dut.mold_ts.value = seq, ts[1]
        dut.state_valid.value, dut.state_type.value, dut.state_obid.value = state, msg, book
        dut.state_seq.value, dut.state_ts.value = seq, ts[2]
        dut.state_book.value = sum(
            1 << e for e, c in enumerate(card.cam) if c.order_book_id == book
        )

        # The model, in its order within a cycle.
        if wd:
            model._disarm(Reason.WATCHDOG, now)
        for port in range(2):
            if mask >> port & 1 and lock >> port & 1 and not new_lock >> port & 1:
                model._disarm(Reason.DISARM_LINK, now, flow=port)
        if sess:
            entries = model._entries(of_flow(flow))
            if entries:
                model._disarm(Reason.DISARM_SESSION, ts[0], entries, flow=flow)
        if mold:
            reason = Reason.MOLD_DUPLICATE if dup else Reason.MOLD_GAP
            model._disarm(reason, ts[1], sequence=seq)
        if state:
            for e in model._entries(of_book(book)):
                model._disarm(Reason.DISARM_STATE, ts[2], [e], card.cam[e].flow, msg, book, seq)
        lock = new_lock

        await RisingEdge(dut.clk)
        cleared = before & ~card.armed()
        assert int(dut.clr_mask.value) & before == cleared if int(dut.clr.value) else cleared == 0
        await FallingEdge(dut.clk)
    dut.wd_expire.value = dut.sess_valid.value = dut.mold_valid.value = 0
    dut.state_valid.value = 0
    await ClockCycles(dut.clk, 2 * N)
    return card, got, lost


@cocotb.test()
async def clears_and_records_are_the_card_models(dut: Any) -> None:
    rng = random.Random(4503)
    card, got, lost = await run_events(dut, rng, 40000, 0.002)
    assert lost == []
    assert got == [as_tuple(r) for r in card.records]
    kinds = {r.reason for r in card.records}
    assert kinds == {Reason.WATCHDOG, Reason.DISARM_LINK, Reason.DISARM_SESSION,
                     Reason.MOLD_DUPLICATE, Reason.MOLD_GAP, Reason.DISARM_STATE}  # fmt: skip
    entries = {r.entry for r in card.records if r.reason is Reason.DISARM_SESSION}
    assert 0xFE in entries and len(entries) > 3, entries


@cocotb.test()
async def a_burst_past_the_queue_loses_records_not_clears(dut: Any) -> None:
    rng = random.Random(4504)
    card, got, lost = await run_events(dut, rng, 400, 0.5)
    assert lost, "the queue filled"
    want = [as_tuple(r) for r in card.records]
    it = iter(want)
    assert all(g in it for g in got), "the records given are the model's, in order"
    assert len(got) < len(want)


@cocotb.test()
async def the_first_record_comes_two_cycles_after_its_event(dut: Any) -> None:
    card = Card(random.Random(4505))
    await start(dut, card)
    dut.now.value = 77
    dut.wd_expire.value = 1
    await RisingEdge(dut.clk)
    assert int(dut.clr.value) and not int(dut.rec_valid.value)
    await FallingEdge(dut.clk)
    dut.wd_expire.value = 0
    assert not int(dut.rec_valid.value), "queued"
    await FallingEdge(dut.clk)
    assert int(dut.rec_valid.value), "the record, two cycles after the event"
    assert rec(dut)[:2] == (Reason.WATCHDOG, 0xFF) and rec(dut)[-1] == 77
    await FallingEdge(dut.clk)
    assert not int(dut.rec_valid.value)


def test_disarm_events() -> None:
    run("disarm_events", __file__, {"N": N, "D": 2})
