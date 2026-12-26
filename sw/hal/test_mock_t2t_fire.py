"""Tests of the tick-to-trade block's model: host fires, and commits that land on the order's
last beat."""

from __future__ import annotations

from sw.hal.mock_t2t import FCS, PREAMBLE, TX_START, beat
from sw.hal.t2t import CamEntry, Reason, Table
from sw.hal.test_mock_t2t import SETTLE, Card, add, order_frame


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


def test_a_commit_lands_on_the_orders_last_beat() -> None:
    card = Card(credits=1)
    card.t2t.fire(0)
    end = card.model.cycles + TX_START + beat(PREAMBLE + len(order_frame()) + FCS - 1)
    card.model.cycles = end - 1
    assert card.t2t.credit(0) == 1 and card.t2t.read_log() == []
    card.model.cycles = end
    assert card.t2t.credit(0) == 0 and outcomes(card) == [Reason.COMMITTED]


def test_a_trigger_before_the_last_beat_still_sees_the_credit() -> None:
    card = Card(credits=1)
    card.feed(add(), add())  # the second fires while the first order goes out, credit not yet taken
    assert outcomes(card) == [Reason.BUSY, Reason.COMMITTED]
    assert card.t2t.credit(0) == 0
