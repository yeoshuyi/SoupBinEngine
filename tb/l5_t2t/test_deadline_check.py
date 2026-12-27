"""cocotb tests for deadline_check against the card model (sw/hal/mock_t2t.py): its cycle
constants and formulas, and the boundary a byte and a cycle either side in both send modes."""

from __future__ import annotations

import itertools
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from sw.hal.mock_t2t import (
    CONFIRMED_DELAY,
    FCS,
    FIRE_DELAY,
    MOLD_HEADER,
    UDP_PAYLOAD_AT,
    VERDICT_DELAY,
    beat,
    order_end,
    poison_at,
)
from sw.hal.t2t import HEADER_BYTES, MAX_FRAME, TAPS, Reason
from sw.hal.test_mock_t2t import Card, add, executed_with_price, order_frame
from tb.runner import run

MESSAGE_AT = UDP_PAYLOAD_AT + MOLD_HEADER + 2  # the first message's type byte


def verdict_of(total: int) -> int:
    return beat(14 + total + FCS - 1) + VERDICT_DELAY


def fire_of(msg_type: str, at: int, confirmed: bool) -> int:
    """The model's fire cycle for a message of that type at byte `at` of the feed frame."""
    tap = TAPS[ord(msg_type)]
    last = at + tap.side
    for offset, size in ((tap.quantity, 8), (tap.price, 4)):
        if offset is not None:
            last = max(last, at + offset + size - 1)
    if confirmed:
        return beat(last) + CONFIRMED_DELAY
    return beat(at + tap.order_book_id + 4 - 1) + FIRE_DELAY


class Bench:
    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.before: tuple[bool, int, int] | None = None
        self.seen = {True: 0, False: 0}
        Clock(dut.clk, 6206, unit="ps").start()

    def outputs(self) -> tuple[bool, int, int]:
        d = self.dut
        return bool(int(d.late.value)), int(d.verdict.value), int(d.order_end.value)

    async def check(self, total: int, fire: int, length: int, margin: int) -> bool:
        """One check, its answer exactly one cycle after the inputs."""
        d = self.dut
        await FallingEdge(d.clk)
        d.ip_total_len.value, d.fire.value = total, fire
        d.len.value, d.margin.value = length, margin
        await ReadOnly()
        if self.before is not None:
            assert self.outputs() == self.before
        await RisingEdge(d.clk)
        await ReadOnly()
        verdict, end = verdict_of(total), order_end(fire, length)
        late = verdict + margin > poison_at(fire, length)
        self.before = (late, verdict, end)
        assert self.outputs() == self.before, (total, fire, length, margin)
        self.seen[late] += 1
        return late


@cocotb.test()
async def the_boundary_is_the_models(dut: Any) -> None:
    """For each message type, mode, order length and margin: the longest ingress frame whose
    verdict comes in time, one byte more (a cycle late), and a margin one either side."""
    bench = Bench(dut)
    for msg_type in "AECDP":
        for confirmed in (False, True):
            for at in range(MESSAGE_AT, MESSAGE_AT + 8):
                for length in (HEADER_BYTES + 1, 56, 57, 60, 61, 171, MAX_FRAME):
                    for margin in (0, 2, 255):
                        fire = fire_of(msg_type, at, confirmed)
                        slack = poison_at(fire, length) - margin - VERDICT_DELAY
                        total = (slack + 1) * 8 - FCS - 14
                        if not 0 <= total < 0xFFFF:
                            continue
                        assert not await bench.check(total, fire, length, margin)
                        assert await bench.check(total + 1, fire, length, margin)
                        if margin:
                            assert not await bench.check(total + 1, fire, length, margin - 1)
                        if margin < 255:
                            assert await bench.check(total, fire, length, margin + 1)


@cocotb.test()
async def random_frames_and_orders_match_the_model(dut: Any) -> None:
    bench = Bench(dut)
    rng = random.Random(187)
    lengths = (0, HEADER_BYTES, MAX_FRAME, MAX_FRAME + 1, 256, 1 << 31, 0xFFFFFFFF)
    for i in range(6000):
        confirmed = bool(i & 1)
        at = rng.randrange(MESSAGE_AT, rng.choice([80, 1500, 9000]))
        fire = fire_of(rng.choice("AECDP"), at, confirmed)
        length = rng.choice([rng.randint(HEADER_BYTES + 1, MAX_FRAME), rng.choice(lengths)])
        margin = rng.choice([0, 1, 2, 255, rng.randrange(256)])
        near = 8 * (poison_at(fire, length) - margin - VERDICT_DELAY) - 16 + rng.randint(-24, 24)
        total = rng.choice([min(max(near, 0), 0xFFFF), rng.randrange(1 << 16), 0, 0xFFFF])
        await bench.check(total, fire, length, margin)
    top = (1 << int(dut.FIRE_W.value)) - 1
    for total in (0, 0xFFFF):
        for margin in (0, 255):
            await bench.check(total, top, MAX_FRAME, margin)
    assert min(bench.seen.values()) > 500, bench.seen


@cocotb.test()
async def fed_frames_get_the_models_decision_and_record(dut: Any) -> None:
    """Frames fed to the card model, the longest that commits and one byte more: its log record's
    fire drives the RTL, which must give the record's verdict, last beat and outcome."""
    bench = Bench(dut)
    length = len(order_frame())
    reached: set[tuple[int, bool, int]] = set()  # message type, send mode, margin
    for message in (add(), executed_with_price(100)):
        base = MESSAGE_AT + len(message)  # the ingress frame without padding
        for confirmed, margin in itertools.product((False, True), (0, 1, 2, 5, 20)):
            probe = Card(confirmed=confirmed)
            probe.feed(message)
            (first,) = probe.t2t.read_log()
            last_beat = poison_at(first.fire, length)
            limit = (last_beat - margin - VERDICT_DELAY + 1) * 8 - FCS
            if limit < base:  # no frame holding the message is late by so little
                continue
            reached.add((message[0], confirmed, margin))
            for size, reason in ((limit, Reason.COMMITTED), (limit + 1, Reason.DEADLINE)):
                card = Card(confirmed=confirmed)
                card.t2t.regs.update("ctrl", deadline_margin=margin)
                card.feed(message, pad=size - base)
                (rec,) = card.t2t.read_log()
                assert rec.reason is reason, (confirmed, margin, size)
                await bench.check(size - 14, rec.fire, length, margin)
                late = rec.reason is Reason.DEADLINE
                assert bench.outputs() == (late, rec.verdict, rec.order_end), rec
    # every message type and mode has its boundary at two margins or more
    for kind, confirmed in itertools.product({m for m, _, _ in reached}, (False, True)):
        assert sum((m, c) == (kind, confirmed) for m, c, _ in reached) >= 2, reached
    assert len({m for m, _, _ in reached}) == 2, reached


def test_deadline_check() -> None:
    run("deadline_check", __file__)
