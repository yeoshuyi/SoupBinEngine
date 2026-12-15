"""Tests of the exchange's matching engine."""

from __future__ import annotations

import random

import pytest

from tools.mock_titan.engine import (
    DAY,
    IOC,
    Accepted,
    Added,
    Canceled,
    CancelReason,
    Deleted,
    Engine,
    Event,
    Executed,
    Fill,
    InstrumentSpec,
    RejectCode,
    Rejected,
)

A, B = InstrumentSpec(7, "SIMA", round_lot=5, partition=0), InstrumentSpec(9, "SIMB", partition=1)


def engine() -> Engine:
    return Engine([A, B])


def code(events: list[Event]) -> RejectCode:
    assert isinstance(events[0], Rejected), events
    return events[0].code


def test_price_time_priority_and_the_resting_price() -> None:
    e = engine()
    e.enter(1, "mm", "S1", 7, "S", 10, 101)
    e.enter(2, "mm", "S2", 7, "S", 10, 100)
    e.enter(3, "x", "S3", 7, "S", 10, 100)  # same price, later
    events = e.enter(4, "taker", "B1", 7, "B", 25, 105)
    assert isinstance(events[0], Accepted) and events[0].order_id == 4
    fills = [f for f in events if isinstance(f, Fill) and not f.aggressor]
    assert [(f.owner, f.token, f.quantity, f.price) for f in fills] == [
        ("mm", "S2", 10, 100),
        ("x", "S3", 10, 100),
        ("mm", "S1", 5, 101),
    ]
    execs = [ev for ev in events if isinstance(ev, Executed)]
    assert [(x.order_id, x.quantity) for x in execs] == [(2, 10), (3, 10), (1, 5)]
    assert len({x.match_id for x in execs}) == 3
    assert e.books[7].depth("S") == [(101, 5, 1)] and e.books[7].depth("B") == []
    assert e.position("taker", 7).quantity == 25 and e.position("taker", 7).cash == -2505
    assert e.position("mm", 7).quantity == -15 and e.position("x", 7).quantity == -10


def test_the_rest_of_a_day_order_rests_and_ioc_is_canceled() -> None:
    e = engine()
    e.enter(1, "mm", "S1", 7, "S", 10, 100)
    events = e.enter(2, "t", "B1", 7, "B", 20, 100)
    assert isinstance(events[-1], Added)
    assert (events[-1].quantity, events[-1].position, events[-1].price) == (10, 1, 100)
    assert e.books[7].depth("B") == [(100, 10, 1)]
    events = e.enter(3, "t2", "S2", 7, "S", 15, 100, IOC)
    assert isinstance(events[-1], Canceled)
    assert (events[-1].quantity, events[-1].reason) == (5, CancelReason.NOT_FILLED)
    assert not any(isinstance(x, Added) for x in events)
    assert e.books[7].depth("B") == [] and e.books[7].depth("S") == []
    assert e.enter(4, "t3", "B3", 7, "B", 5, 1, IOC)[-1] == Canceled(
        4, "t3", "B3", 7, "B", 4, 5, CancelReason.NOT_FILLED
    )


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (("T", 8, "B", 5, 100), RejectCode.UNKNOWN_BOOK),
        (("T", 7, "B", 7, 100), RejectCode.BAD_QUANTITY),
        (("T", 7, "B", 0, 100), RejectCode.BAD_QUANTITY),
        (("T", 7, "X", 5, 100), RejectCode.BAD_SIDE),
        (("T", 7, "B", 5, -(1 << 31)), RejectCode.BAD_PRICE),
        (("T", 7, "B", 5, 1 << 31), RejectCode.BAD_PRICE),
        (("", 7, "B", 5, 100), RejectCode.BAD_TOKEN),
    ],
)
def test_rejects(args: tuple[str, int, str, int, int], code: RejectCode) -> None:
    assert engine().enter(1, "o", *args) == [Rejected(1, "o", args[0], code)]


def test_tokens_never_repeat_and_partitions_are_checked() -> None:
    e = engine()
    e.enter(1, "o", "T1", 9, "B", 1, 50)
    e.cancel(2, "o", "T1")
    assert code(e.enter(3, "o", "T1", 9, "B", 1, 50)) == RejectCode.DUPLICATE_TOKEN
    assert isinstance(e.enter(3, "p", "T1", 9, "B", 1, 50)[0], Accepted)  # another owner may
    assert code(e.enter(4, "o", "T2", 9, "B", 1, 50, partition=0)) == RejectCode.WRONG_PARTITION
    assert isinstance(e.enter(4, "o", "T3", 9, "B", 1, 50, partition=1)[0], Accepted)
    tif4 = e.enter(5, "o", "T4", 9, "B", 1, 50, time_in_force=4)
    assert code(tif4) == RejectCode.BAD_TIME_IN_FORCE


def test_cancel_replace_and_cancel_all() -> None:
    e = engine()
    e.enter(1, "o", "T1", 7, "B", 10, 100)
    e.enter(2, "p", "P1", 7, "B", 10, 100)
    assert e.cancel(3, "o", "nope") == []
    events = e.replace(4, "o", "T1", "T2", 20, 100)
    assert [type(x) for x in events] == [Deleted, Canceled, Accepted, Added]
    assert isinstance(events[1], Canceled) and events[1].reason == CancelReason.REPLACED
    assert isinstance(events[3], Added) and events[3].position == 2  # behind P1 now
    assert e.replace(5, "o", "T1", "T3", 5, 100) == [
        Rejected(5, "o", "T3", RejectCode.UNKNOWN_ORDER)
    ]
    assert code(e.replace(5, "o", "T2", "T2", 5, 100)) == RejectCode.DUPLICATE_TOKEN
    e.enter(6, "o", "T4", 9, "S", 3, 70)
    events = e.cancel_all(7, "o")
    assert sorted(x.token for x in events if isinstance(x, Canceled)) == ["T2", "T4"]
    assert e.live_orders("o") == [] and e.books[7].depth("B") == [(100, 10, 1)]


def test_random_trading_keeps_the_books_and_positions_consistent() -> None:
    rng = random.Random(11)
    e = engine()
    owners = ["mm", "a", "b", "c"]
    live: list[tuple[str, str]] = []
    for n in range(4000):
        owner = rng.choice(owners)
        if live and rng.random() < 0.25:
            who, token = live.pop(rng.randrange(len(live)))
            e.cancel(n, who, token)
            continue
        spec = rng.choice([A, B])
        token = f"T{n}"
        events = e.enter(
            n, owner, token, spec.order_book_id, rng.choice("BS"),
            spec.round_lot * rng.randrange(1, 6), 100 + rng.randrange(-5, 6),
            rng.choice([DAY, DAY, IOC]),
        )  # fmt: skip
        if any(isinstance(x, Added) for x in events):
            live.append((owner, token))
        execs = [x for x in events if isinstance(x, Executed)]
        fills = [x for x in events if isinstance(x, Fill)]
        assert len(fills) == 2 * len(execs)
        for book in e.books.values():
            bid, ask = book.best("B"), book.best("S")
            assert bid is None or ask is None or bid < ask
    for obid in e.books:
        assert sum(e.position(o, obid).quantity for o in owners) == 0
        assert sum(e.position(o, obid).cash for o in owners) == 0
    resting = sum(q for b in e.books.values() for s in "BS" for _, q, _ in b.depth(s))
    assert resting == sum(o.quantity for o in e.orders.values())


def test_a_partly_filled_order_keeps_its_place_and_a_replace_can_trade() -> None:
    e = engine()
    e.enter(1, "a", "S1", 7, "S", 20, 100)
    e.enter(2, "b", "S2", 7, "S", 10, 100)
    e.enter(3, "t", "B1", 7, "B", 5, 100)  # takes 5 of S1, which stays first
    fills = [x for x in e.enter(4, "t", "B2", 7, "B", 20, 100) if isinstance(x, Fill)]
    assert [(f.token, f.quantity) for f in fills if not f.aggressor] == [("S1", 15), ("S2", 5)]
    e.enter(5, "c", "B3", 7, "B", 5, 90)
    events = e.replace(6, "c", "B3", "B4", 10, 100)  # now crosses S2's last 5
    assert [type(x) for x in events] == [
        Deleted, Canceled, Accepted, Executed, Fill, Fill, Added
    ]  # fmt: skip
    assert e.books[7].depth("B") == [(100, 5, 1)] and e.books[7].depth("S") == []
    assert code(e.replace(7, "c", "B4", "B5", 3, 100)) == RejectCode.BAD_QUANTITY  # round lot 5
    assert code(e.replace(7, "c", "B4", "B6", 5, 100, partition=1)) == RejectCode.WRONG_PARTITION
