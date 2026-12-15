"""Tests of the players inside the lab exchange."""

from __future__ import annotations

import pytest

from sw.book.market import MarketBook
from tools.mock_titan.bots import MANUAL, Bot, MarketMaker, Noise, Players, Taker
from tools.mock_titan.engine import IOC, Accepted, Fill, InstrumentSpec
from tools.mock_titan.exchange import Exchange
from tools.mock_titan.publisher import NS_PER_SECOND

SPECS = [InstrumentSpec(7, "SIMA", round_lot=5), InstrumentSpec(9, "SIMB", partition=1)]
T0 = 1_798_675_200 * NS_PER_SECOND
MS = NS_PER_SECOND // 1000


def world(seed: int = 1, **rates: float) -> tuple[Exchange, Players]:
    ex = Exchange(SPECS, [])
    ex.start(T0)
    bots: list[Bot] = [
        MarketMaker("MM", SPECS, rate_hz=rates.get("mm", 50), seed=seed),
        Taker("TAKE", SPECS, rate_hz=rates.get("take", 5), seed=seed + 1),
        Noise("NOISE", SPECS, rate_hz=rates.get("noise", 20), seed=seed + 2),
    ]
    return ex, Players(ex, bots, T0)


def run(players: Players, seconds: float, step_ns: int) -> None:
    end = T0 + int(seconds * NS_PER_SECOND)
    now = T0
    while now < end:
        now = min(now + step_ns, end)
        players.step(now)


def feed_bytes(ex: Exchange) -> bytes:
    return b"".join(p.encode() for p in ex.publisher.flush())


def test_a_seeded_run_gives_the_same_feed_however_often_it_is_stepped() -> None:
    ex_a, a = world(seed=3)
    ex_b, b = world(seed=3)
    run(a, 5, MS)
    run(b, 5, 37 * MS)
    assert ex_a.publisher.history == ex_b.publisher.history
    assert feed_bytes(ex_a) == feed_bytes(ex_b)
    ex_c, c = world(seed=4)
    run(c, 5, MS)
    assert ex_c.publisher.history != ex_a.publisher.history


def test_bots_trade_and_the_feed_tracks_the_book() -> None:
    ex, players = world()
    book = MarketBook()
    now = T0
    for _ in range(200):
        now += 50 * MS
        players.step(now)
        for p in ex.publisher.flush():
            book.on_datagram(p.encode())
        for spec in SPECS:
            b = ex.engine.books[spec.order_book_id]
            bid, ask = b.best("B"), b.best("S")
            assert bid is None or ask is None or bid < ask
            for side in "BS":
                got = [
                    (lv.price, lv.quantity, lv.orders)
                    for lv in book.book(spec.order_book_id).depth(side)
                ]
                assert got == b.depth(side)
    stats = {n: b.stats for n, b in players.bots.items()}
    assert stats["TAKE"].fills > 10 and stats["MM"].fills > 10
    assert 40 <= stats["TAKE"].actions <= 60  # 5 per second for 10 s
    for spec in SPECS:
        assert sum(ex.engine.position(n, spec.order_book_id).quantity for n in players.bots) == 0
    assert not book.problems


def test_the_market_maker_requotes_after_a_fill_and_follows_its_mid() -> None:
    ex, players = world(take=1e-9, noise=1e-9)
    players.set_mid(7, 500)
    players.step(T0 + NS_PER_SECOND)
    quotes = {(o.order_book_id, o.side): o.price for o in ex.engine.live_orders("MM")}
    assert quotes[(7, "B")] in (497, 498, 499) and quotes[(7, "S")] - quotes[(7, "B")] == 4
    players.enter(T0 + NS_PER_SECOND, 7, "B", 25, quotes[(7, "S")] + 10, IOC)  # lifts the offer
    assert (7, "S") not in {(o.order_book_id, o.side) for o in ex.engine.live_orders("MM")}
    players.step(T0 + 2 * NS_PER_SECOND)
    assert {(o.order_book_id, o.side) for o in ex.engine.live_orders("MM")} >= {(7, "B"), (7, "S")}


def test_disabled_bots_do_nothing_and_manual_orders_trade() -> None:
    ex, players = world()
    for bot in players.bots.values():
        bot.enabled = False
    players.step(T0 + NS_PER_SECOND)
    assert ex.engine.orders == {} and all(b.stats.orders == 0 for b in players.bots.values())
    rest = players.enter(T0, 9, "S", 3, 100)
    assert isinstance(rest[0], Accepted) and rest[0].token == "MANUAL00000001"
    events = players.enter(T0, 9, "B", 2, 101)
    fills = [e for e in events if isinstance(e, Fill)]
    assert [(f.owner, f.quantity, f.price) for f in fills] == [(MANUAL, 2, 100), (MANUAL, 2, 100)]
    assert len(players.cancel(T0, "MANUAL00000001")) == 2
    assert ex.engine.orders == {}


def test_bad_players_are_refused() -> None:
    with pytest.raises(ValueError):
        Taker("TOOLONG", SPECS)
    with pytest.raises(ValueError):
        Taker("T", SPECS, rate_hz=0)
    ex = Exchange(SPECS, [])
    with pytest.raises(ValueError):
        Players(ex, [Taker("T", SPECS), Noise("T", SPECS)], T0)
    with pytest.raises(ValueError):
        Players(ex, [Taker(MANUAL, SPECS)], T0)


def test_the_market_maker_moves_its_quotes_with_the_mid() -> None:
    ex, players = world(take=1e-9, noise=1e-9)
    players.set_mid(7, 500)
    players.step(T0 + NS_PER_SECOND)
    players.set_mid(7, 600)
    players.step(T0 + 2 * NS_PER_SECOND)
    prices = sorted(o.price for o in ex.engine.live_orders("MM") if o.order_book_id == 7)
    assert len(prices) == 2 and 590 < prices[0] < prices[1] < 610
