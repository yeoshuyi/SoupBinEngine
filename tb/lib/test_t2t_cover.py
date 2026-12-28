"""Exercise the trigger coverage gate against observed MockT2t records and hot frames."""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from sw.hal.mock_nic import MockNic
from sw.hal.mock_t2t import GO_DELAY, busy_end, feed_packet, poison_at
from sw.hal.t2t import (
    HEADER_BYTES,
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
from tb.l5_t2t.test_t2t_top import flow_table, frame
from tb.lib import trig_feed as feed
from tb.lib.t2t_cover import Coverage, ign_bins


class DirectedImage:
    """Program the same tables and gates for the model and the RTL runs."""

    def __init__(self, t: T2t, part: feed.Slice) -> None:
        self.t = t
        for i, length in enumerate(feed.ORDER_LENGTHS):
            if length:
                data = frame(i, length)
                t.write_row(Table.HEADERS, i, header_words(data[:HEADER_BYTES], length))
                t.write_row(Table.TEMPLATES, i, pack_bytes(data[HEADER_BYTES:], 48))
        for i, (book, mask) in enumerate(feed.TYPE_MASKS.items()):
            t.write_row(Table.CAM, i, CamEntry(book, i, i).words())
            t.write_row(Table.RULES, i, Rule(type_mask=mask, side_mask=1).words())
            t.regs.write("flow_mode", int(part.confirmed), index=i)
        t.swap()
        self.arm()
        self.gate(None)

    def arm(self) -> None:
        for i in (0, 1, 2, 4):
            self.t.set_credit(i, 200)

    def gate(self, gate: Reason | None) -> None:
        t = self.t
        if gate == Reason.KILL:
            t.kill()
        else:
            t.unkill()
        t.regs.write(
            "ctrl", word("ctrl", arm_all=int(gate != Reason.DISARMED), deadline_margin=feed.MARGIN)
        )
        # The previous commits are still outstanding. A zero burst has no tokens.
        t.regs.write(
            "limits",
            word("limits", max_outstanding=int(gate == Reason.OUTSTANDING), disarm_ports=1),
        )
        t.regs.write("bucket_period", 100_000 if gate == Reason.BUCKET else 0)
        t.regs.write("poison_period", 100_000 if gate == Reason.POISON_RATE else 0)
        # Allow the AXI kick to land before the first expiry.
        t.regs.write("hb_timeout", 16 if gate == Reason.WATCHDOG else 0)
        t.kick()

    def restore(self, case: feed.Case, records: list[LogRecord]) -> None:
        if case.gate:
            self.gate(None)
        if any(
            r.reason
            in (
                Reason.MOLD_GAP,
                Reason.MOLD_DUPLICATE,
                Reason.DISARM_STATE,
                Reason.DISARM_LINK,
                Reason.DISARM_SESSION,
                Reason.WATCHDOG,
            )
            for r in records
        ):
            self.arm()


class Run:
    def __init__(self, part: feed.Slice) -> None:
        self.part = part
        self.cover = Coverage()
        self.card = MockNic(flows=4, t2t=True)
        self.card.flow_table = flow_table(4)
        assert self.card.t2t is not None
        self.block = self.card.t2t
        self.block.extra_delay = feed.lane4_delay if part.lane else None
        self.records: list[LogRecord] = []
        self.block.observer = lambda r, sent: self.records.append(r)
        self.t = T2t(self.card)
        self.image = DirectedImage(self.t, part)

    def drive(self, case: feed.Case) -> None:
        self.records.clear()
        if case.gate:
            self.image.gate(case.gate)
        sof = self.card.cycles + 100
        if case.host_at is not None and case.host_at < 0:
            self.card.cycles = sof + case.host_at
            self.t.fire(case.entry)
        self.card.cycles = sof
        if case.data:
            self.block.on_frame(case.data, sof, case.bad)
        elif case.order_rx:
            self.card.arrive(0, case.order_rx)
        elif case.link_down:
            self.card.set_lock(0, False)
            self.card.set_lock(0, True)
        if case.host_at is not None and case.host_at >= 0:
            self.card.cycles = sof + case.host_at
            self.t.fire(case.entry)
        self.card.cycles += 256
        self.t.regs.read("log_head")  # settle even the last pending commit
        self.cover.sample(
            self.part,
            self.records,
            data=case.data,
            orders=len(self.card.wire[0]),
            host_at=case.host_at,
            order_rx=case.order_rx,
        )
        self.card.wire[0].clear()
        self.image.restore(case, self.records)


@pytest.mark.parametrize("part", feed.SLICES)
def test_directed_closure(part: feed.Slice, tmp_path: Path) -> None:
    run = Run(part)
    frames = 0
    for case in feed.directed(part):
        run.drive(case)
        frames += bool(case.data or case.order_rx)
    assert frames == (162 if part.confirmed else 200)
    run.cover.closed(part)
    hits = yaml.safe_load(run.cover.dump(part, tmp_path).read_text())
    assert {k: len(v) for k, v in hits.items()} == {
        "X1": 270,
        "X2": 10,
        "X3": 4,
        "X4": 18,
        "X5": 9,
        "X6": 3,
        "X7": 3,
    }
    assert all(min(cells.values()) > 0 for cells in hits.values())


def test_last_busy_cycle_requires_busy() -> None:
    part = feed.SLICES[0]
    run = Run(part)
    data = feed.frame(feed.payload(1, 1, [feed.trigger_message("A", 100)]))
    host_at = part.fire("A", 64) - GO_DELAY - busy_end(0, feed.ORDER_LENGTHS[2], host=True)
    run.drive(feed.Case(data, host_at=host_at))
    host, trigger = sorted(run.records, key=lambda r: r.msg_type)
    assert trigger.reason == Reason.BUSY
    with pytest.raises(AssertionError, match="BUSY"):
        run.cover.sample(
            part, [host, replace(trigger, reason=Reason.COMMITTED)], data=data, orders=2
        )


def test_late_verdict_requires_deadline() -> None:
    part = feed.SLICES[0]
    run = Run(part)
    data = feed.frame(feed.payload(1, 1, [feed.trigger_message("A", 100)]))
    run.drive(feed.Case(data))
    (trigger,) = run.records
    assert trigger.reason == Reason.COMMITTED
    limit = poison_at(trigger.fire, feed.ORDER_LENGTHS[0]) - feed.MARGIN
    with pytest.raises(AssertionError, match="DEADLINE"):
        run.cover.sample(part, [replace(trigger, verdict=limit + 1)], data=data, orders=1)


@pytest.mark.parametrize("host", [False, True])
def test_poisoned_template_keeps_the_line_busy(host: bool) -> None:
    part = feed.SLICES[0]
    run = Run(part)
    # Mismatched ports poison the send, even when its TCP sequence is zero.
    run.card.flow_table.flows[0].ports = 0
    run.card.flow_table.flows[0].seq = 0
    messages = [feed.trigger_message("A", 100)] * (1 if host else 2)
    data = feed.frame(feed.payload(1, len(messages), messages))
    run.drive(feed.Case(data, host_at=-1 if host else None, entry=0))
    assert [r.reason for r in run.records] == [Reason.BUSY, Reason.BAD_TEMPLATE]
    hits = run.cover.hits(part)
    assert hits["X3"]["spec lane0 <=-1"] == 1
    assert not any(hits["X4"].values())


def test_invalid_host_row_does_not_occupy_the_line() -> None:
    part = feed.SLICES[0]
    run = Run(part)
    run.t.set_credit(5, 1)  # The invalid row points at flow 0, which has a full header.
    data = feed.frame(feed.payload(1, 1, [feed.trigger_message("A", 100)]))
    run.drive(feed.Case(data, host_at=-1, entry=5))
    assert [r.reason for r in run.records] == [Reason.BAD_TEMPLATE, Reason.COMMITTED]
    hits = run.cover.hits(part)
    assert hits["X4"]["host/BAD_TEMPLATE"] == 1
    assert not any(hits["X3"].values())


def test_missing_stimulus_names_the_cell() -> None:
    part = feed.Slice(False, 4)
    run = Run(part)
    for case in feed.directed(part):
        packet = feed_packet(case.data)
        if case.bad and packet and case.data[64] == ord("D"):
            # Keep the sequence number, but remove this one bad first D.
            case = feed.Case(feed.frame(feed.payload(packet.sequence, 1, [b"T1234"])))
        run.drive(case)
    with pytest.raises(AssertionError) as exc:
        run.cover.closed(part)
    assert str(exc.value).splitlines()[1:] == ["X1 spec lane4 D first POISON_FCS"]


@pytest.mark.parametrize("part", feed.SLICES)
def test_random_messages_never_hit_an_ignored_cell(part: feed.Slice) -> None:
    rng = random.Random(5 + part.lane)
    run = Run(part)
    left = 5000
    while left:
        n = min(left, rng.choice((1, 1, 2, 3, 5)))
        messages = []
        for _ in range(n):
            kind = rng.choice("AAAECDP")
            book = rng.choice((100, 100, 100, 101, 102, 103, 999))
            messages.append(feed.trigger_message(kind, book, side=rng.choice("BBBBS")))
        if rng.random() < 0.1:
            messages[0] = feed.trigger_message("O", 100, length=rng.choice((9, 29)))
        seq, _ = feed.next_header(rng, run.block.mold_next or 1, n)
        run.drive(feed.Case(feed.frame(feed.payload(seq, n, messages)), bad=rng.random() < 0.1))
        left -= n
    hits = run.cover.hits(part)
    assert sum(hits["X1"].values()) > 1000
    for cross, cell, reason in ign_bins:
        assert reason and cell not in hits[cross]


def test_shared_cells_and_isolated_counts() -> None:
    cover = Coverage()
    cells = {
        name: set().union(*(cover.hits(part)[name] for part in feed.SLICES))
        for name in cover.hits(feed.SLICES[0])
    }
    assert {k: len(v) for k, v in cells.items()} == {
        "X1": 1080,
        "X2": 40,
        "X3": 16,
        "X4": 26,
        "X5": 14,
        "X6": 6,
        "X7": 3,
    }
    data = feed.frame(feed.payload(1, 1, [b"T1234"]))
    part = feed.SLICES[0]
    cover.sample(part, [], data=data, orders=1)
    assert not any(cover.hits(part)["X6"].values())
    cover.sample(part, [], data=data, orders=0)
    assert cover.hits(part)["X6"]["lane0 untapped"] == 1
    assert not any(cover.hits(feed.Slice(True, 0))["X6"].values())
    assert not any(Coverage().hits(part)["X6"].values())


@pytest.mark.parametrize("confirmed, fire", [(False, 33), (True, 34)])
def test_later_delete_waits_for_the_registered_head(confirmed: bool, fire: int) -> None:
    run = Run(feed.Slice(confirmed, 4))
    # The D at 210 has its deciding byte in block 28, but its head in cycle 29.
    messages = [b"T" + bytes(143), feed.trigger_message("D", 100)]
    run.drive(feed.Case(feed.frame(feed.payload(1, 2, messages))))
    (record,) = run.records
    assert (record.reason, record.fire) == (Reason.COMMITTED, fire)
