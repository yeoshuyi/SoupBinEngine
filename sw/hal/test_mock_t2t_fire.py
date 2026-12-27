"""Tests of the tick-to-trade block's model: host fires, and commits that land when the order port
reports the last beat taken."""

from __future__ import annotations

from dataclasses import replace

import pytest

from sw.flow.packet import RST, build_segment, parse_segment
from sw.hal.flows import RETX_MAX, RETX_SLOTS, FlowTag
from sw.hal.mock_t2t import FCS, PREAMBLE, TX_START, beat, hot_tx_end
from sw.hal.nic import NicError
from sw.hal.t2t import CamEntry, Reason, Table, word
from sw.hal.test_mock_t2t import OBID, SETTLE, Card, add, order_frame
from sw.hal.test_mock_t2t_risk import inbound


def outcomes(card: Card) -> list[Reason]:
    return [r.reason for r in card.t2t.read_log()]


def test_a_host_fire_sends_the_entrys_order_stamped_for_its_flow() -> None:
    card = Card(credits=2)
    card.t2t.fire(0)
    card.model.cycles += SETTLE
    ((segment, poisoned),) = card.sent()
    triggered = Card(credits=2)
    triggered.feed(add())
    ((want, _),) = triggered.sent()
    assert not poisoned and segment == want, "stamped as a trigger's order is"
    (record,) = card.t2t.read_log()
    assert (record.reason, record.entry, record.msg_type, record.fire) == (
        Reason.COMMITTED,
        0,
        0,
        0,
    )
    assert record.order_end == TX_START + beat(PREAMBLE + len(order_frame()) + FCS - 1)
    assert card.t2t.credit(0) == 1 and card.t2t.regs.read("outstanding", index=0) == 1
    assert card.t2t.counters()[Reason.FIRED] == 1


def test_a_host_fire_meets_the_risk_gates_and_busy() -> None:
    card = Card(credits=1)
    card.t2t.regs.update("ctrl", arm_all=0)
    card.t2t.fire(0)
    card.t2t.regs.update("ctrl", arm_all=1)
    card.t2t.fire(0)
    card.t2t.fire(0)  # the same cycle's order is still going out
    card.model.cycles += SETTLE
    card.t2t.fire(0)  # its credit went with the commit
    assert outcomes(card) == [Reason.DISARMED, Reason.BUSY, Reason.COMMITTED, Reason.NO_CREDIT]
    assert len(card.sent()) == 1


def test_a_host_fire_of_an_empty_cam_row_is_a_bad_template() -> None:
    card = Card(credits=1)
    card.t2t.write_row(Table.CAM, 0, CamEntry(7, 0, 3, valid=False).words())
    card.t2t.swap()
    card.t2t.set_credit(0, 1)
    card.t2t.fire(0)
    assert outcomes(card) == [Reason.BAD_TEMPLATE] and card.sent() == []


def test_a_commit_lands_when_the_port_reports_the_last_beat() -> None:
    card = Card(credits=1)
    end = port_report(card)
    card.t2t.fire(0)
    card.model.cycles = end - 1
    assert card.t2t.credit(0) == 1 and card.t2t.read_log() == []
    card.model.cycles = end
    assert card.t2t.credit(0) == 0 and outcomes(card) == [Reason.COMMITTED]


def port_report(card: Card) -> int:
    """The hot_tx_end cycle of a host fire made now."""
    return card.model.cycles + hot_tx_end(0, len(order_frame()), host=True)


def test_a_disarm_in_the_reports_cycle_comes_before_the_commit() -> None:
    def watchdog(card: Card, end: int) -> None:
        card.t2t.regs.write("hb_timeout", end - card.model.cycles)
        card.t2t.kick()

    def link(card: Card, end: int) -> None:
        card.model.cycles = end
        card.model.set_lock(0, False)

    def session(card: Card, end: int) -> None:
        card.model.cycles = end
        card.model.arrive(0, inbound(RST))

    def mold_gap(card: Card, end: int) -> None:
        card.feed(add(obid=OBID + 1), idle=0, settle=0, sequence=card.sequence + 5)

    for disarm, reason in (
        (watchdog, Reason.WATCHDOG),
        (link, Reason.DISARM_LINK),
        (session, Reason.DISARM_SESSION),
        (mold_gap, Reason.MOLD_GAP),
    ):
        card = Card(credits=2)
        card.feed(add(obid=OBID + 1))  # sets the expected Mold sequence, fires nothing
        end = port_report(card)
        card.t2t.fire(0)
        if disarm is mold_gap:
            card.model.cycles = end
        disarm(card, end)
        card.model.cycles = end + SETTLE
        records = card.t2t.read_log()
        assert [(r.reason, r.credit) for r in records] == [(reason, 0), (Reason.COMMITTED, 0)], (
            disarm.__name__
        )
        assert card.t2t.credit(0) == 0


def test_a_header_row_past_the_flows_is_out_of_range() -> None:
    card = Card()  # two flows: header rows 0 and 1
    t = card.t2t
    t.regs.write("tbl_status", word("tbl_status", range_error=1))
    t.regs.write("tbl_addr", word("tbl_addr", row=t.flows, table=Table.HEADERS, autoinc=1))
    t.regs.write("tbl_wdata", 1)
    assert t.regs.read_field("tbl_status", "range_error")


def test_a_trigger_before_the_last_beat_still_sees_the_credit() -> None:
    card = Card(credits=1)
    card.feed(add(), add())  # the second fires while the first order goes out, credit not yet taken
    assert outcomes(card) == [Reason.BUSY, Reason.COMMITTED]
    assert card.t2t.credit(0) == 0


def test_the_retransmit_ring_keeps_what_the_card_sent_on_its_flows() -> None:
    card = Card(credits=1)
    card.t2t.fire(0)
    card.model.cycles += SETTLE
    ((fired, _),) = card.sent()
    host = order_frame(price=7)
    ack = build_segment(replace(parse_segment(host), flags=0x10, payload=b""))
    long = build_segment(replace(parse_segment(host), payload=bytes(RETX_MAX)))
    card.nic.send(0, [host, ack, long], tags=[FlowTag(0, ctr=True), FlowTag(0), FlowTag(0)])
    on_wire = [s for s, _ in card.sent()]
    head, frames = card.nic.retx_frames()
    assert head == 2 and card.nic.regs.read("retx_oversize") == 1, "no pure ACK, no long frame"
    assert [(f.flow, f.hot) for f in frames] == [(0, True), (0, False)]
    assert parse_segment(frames[0].data) == fired and parse_segment(frames[1].data) == on_wire[0]
    assert card.nic.retx_frames(since=1)[1] == frames[1:]


def test_the_retransmit_ring_overwrites_its_oldest_frame() -> None:
    card = Card()
    frames = [order_frame(price=p) for p in range(RETX_SLOTS + 2)]
    for frame in frames:
        card.nic.send(0, [frame], tags=[FlowTag(0, ctr=True)])
    sent = [s for s, _ in card.sent()]
    head, kept = card.nic.retx_frames()
    assert head == RETX_SLOTS + 2 and len(kept) == RETX_SLOTS - 1, "the slot next written is out"
    assert [parse_segment(f.data) for f in kept] == sent[3:]


def test_the_retransmit_ring_skips_a_host_flow_and_refuses_a_count_past_its_head() -> None:
    card = Card()
    card.nic.send(0, [order_frame(flow=1)], tags=[FlowTag(1)])  # flow 1 is not the card's
    assert len(card.sent()) == 1 and card.nic.retx_frames() == (0, [])
    with pytest.raises(NicError, match="reset"):
        card.nic.retx_frames(since=1)


def test_a_cam_entry_keeps_only_valid_flow_and_slot_of_word_1() -> None:
    card = Card()
    t = card.t2t
    t.write_row(Table.CAM, 5, [7, 0xFFFFFFFF])
    assert t.read_row(Table.CAM, 5) == [7, 0x80000F3F], "as the card's CAM rows hold it"
