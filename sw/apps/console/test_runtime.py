"""Tests of the console runtime, headless: the whole loop in mock mode, with the bots on."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from sw.apps.console.runtime import (
    STEP_PHASES,
    UNKILL_CONFIRM,
    ApplyRules,
    Config,
    ConsoleError,
    DisarmAll,
    ExecutorKind,
    Kill,
    Mode,
    PlayerOrder,
    Runtime,
    SessionOrder,
    SetBot,
    SetHeartbeat,
    SetStrategy,
    Unkill,
    _Share,
)
from sw.apps.console.venue import LabVenue
from sw.apps.t2tctl.image import Card
from sw.apps.t2tctl.ruleset import Globals, Order, Rule, RuleSet
from sw.apps.t2tsession.session import OrderSession
from sw.hal.csr import BusError
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.hal.t2t import Reason
from sw.hal.xdma import XdmaBus
from tools.mock_titan.engine import IOC


def lab(rt: Runtime) -> LabVenue:
    assert isinstance(rt.venue, LabVenue)
    return rt.venue


def committed(rt: Runtime) -> int:
    return rt.counters[Reason.COMMITTED]


def cheap_offers(rt: Runtime, n: int, book: int = 7) -> int:
    """Offers the strategy's rule would lift: a tick over the best bid, at or under its limit.
    Returns the commits they came to."""
    before = committed(rt)
    for _ in range(n):
        bid, offer = rt.market.top(book)
        assert bid is not None and offer is not None
        price = min(rt.lifter.limits[book], offer.price - 1)
        assert price > bid.price
        rt.submit(PlayerOrder(book, "S", 1, price))
        rt.run(0.1)
        venue = lab(rt)
        for o in venue.lab.exchange.engine.live_orders("MANUAL"):  # not lifted: out of the way
            venue.players.cancel(venue.t, o.token)
        rt.run(0.01)
    return committed(rt) - before


def quiet(seed: int = 3, executor: ExecutorKind = ExecutorKind.MODEL, **config: float) -> Runtime:
    """A runtime with only the market maker on, so the only cheap offers are the test's."""
    rt = Runtime(Config(executor=executor, seed=seed, **config))  # type: ignore[arg-type]
    for bot in ("SELLER", "NOISE", "TAKER"):
        rt.submit(SetBot(bot, enabled=False))
    rt.run(2)
    return rt


def check_the_loop(rt: Runtime) -> None:
    """Tokens unique, the throttle never exceeded, every fill matched to a commit, and the
    host's books equal to the exchange's."""
    stats = lab(rt).lab.exchange.stats
    assert (stats.duplicate_tokens, stats.throttle_breaches, stats.malformed) == (0, 0, 0)
    tokens = [t for s in rt.sessions for t in s.orders]
    assert len(tokens) == len(set(tokens))
    ours = Counter((f.token, f.quantity, f.price, f.match) for s in rt.sessions for f in s.fills)
    theirs = Counter((f.token, f.quantity, f.price, f.match_id) for f in rt.exchange_fills)
    assert ours == theirs and ours
    for s in rt.sessions:
        for f in s.fills:
            assert s.orders[f.token].status.value in ("done", "live")
    fired = [o for s in rt.sessions for o in s.orders.values()]
    if rt.config.executor is ExecutorKind.MODEL:
        fired = [o for o in fired if o.by_trigger]
        for s in rt.sessions:  # no orders were typed: every fill is a fire's
            assert all(s.orders[f.token].by_trigger for f in s.fills)
    assert len(fired) == committed(rt)  # each order the rules sent is a committed fire
    snap = rt.snapshot()
    assert all(b.match for b in snap.books)
    for spec in rt.config.instruments:
        engine = lab(rt).lab.exchange.engine.books[spec.order_book_id]
        host = rt.market.book(spec.order_book_id)
        for side in "BS":
            levels = [(lv.price, lv.quantity, lv.orders) for lv in host.depth(side)]
            assert levels == engine.depth(side)
    assert snap.errors == ()


def test_sixty_seconds_with_the_bots_on_the_card_model() -> None:
    rt = Runtime(Config(seed=3))
    for _ in range(600):  # every snapshot's books match, not only the last
        rt.run(0.1)
        assert all(b.match for b in rt.snapshot().books)
    check_the_loop(rt)
    snap = rt.snapshot()
    assert (snap.mode, snap.executor, snap.killed, snap.watchdog_expired) == (
        "mock",
        "model",
        False,
        False,
    )
    assert all(s.on_card and s.state == "open" for s in snap.sessions)
    assert committed(rt) >= 10 and snap.heartbeats >= 600
    assert {b.name for b in snap.bots} == {"MM", "TAKER", "NOISE", "SELLER"}


def test_the_host_executor_trades_the_same_loop() -> None:
    rt = Runtime(Config(executor=ExecutorKind.HOST, seed=3))
    rt.run(20)
    check_the_loop(rt)
    assert committed(rt) > 0 and rt.host is not None and rt.host.sent == committed(rt)
    assert not any(s.on_card for s in rt.sessions)


@pytest.mark.parametrize("executor", [ExecutorKind.MODEL, ExecutorKind.HOST])
def test_kill_stops_every_fire_within_one_step(executor: ExecutorKind) -> None:
    rt = quiet(executor=executor)
    assert cheap_offers(rt, 3) == 3  # lifted while the triggers run
    kill = rt.submit(Kill())  # runs at the start of the next step
    rt.step()
    kill.wait()
    held = committed(rt)  # a fire already on the wire may still be committed in this step
    assert cheap_offers(rt, 10) == 0 and rt.controller.t2t.killed
    assert committed(rt) == held and rt.snapshot().killed
    wrong = rt.submit(Unkill("yes"))
    rt.step()
    with pytest.raises(ConsoleError, match=UNKILL_CONFIRM):
        wrong.wait()
    assert rt.controller.t2t.killed
    rt.submit(Unkill(UNKILL_CONFIRM))
    rt.step()
    assert cheap_offers(rt, 3) == 3  # trading resumes
    texts = [t for _, t in rt.snapshot().actions]
    assert "KILL set" in texts and "KILL cleared" in texts
    assert any(t.startswith("refused Unkill") for t in texts)


def test_without_its_heartbeat_the_watchdog_stops_the_triggers() -> None:
    rt = quiet()
    assert cheap_offers(rt, 2) == 2
    rt.submit(SetHeartbeat(False))
    rt.run(1)
    assert rt.controller.t2t.watchdog_expired and rt.counters[Reason.WATCHDOG] > 0
    assert cheap_offers(rt, 5) == 0
    rt.submit(SetHeartbeat(True))
    rt.run(0.2)
    assert not rt.controller.t2t.watchdog_expired


def test_the_strategy_off_disarms_its_rules_and_on_brings_them_back() -> None:
    rt = quiet()
    assert cheap_offers(rt, 2) == 2
    rt.submit(SetStrategy(False))
    rt.step()
    assert cheap_offers(rt, 5) == 0  # nothing trades at a limit no one moves
    assert all(r.credits == 0 for r in rt.snapshot().rules)
    rt.submit(SetStrategy(True))
    rt.step()
    assert {r.credits for r in rt.controller.rule_stats()} == {rt.config.orders_per_book}
    assert cheap_offers(rt, 2) == 2
    assert rt.lifter.filled[7] == 4


def test_the_strategy_takes_over_from_a_fixed_rule_set_at_once() -> None:
    rt = quiet()
    lift = Rule("fixed", 7, Order("B", 1, 1, IOC), types="A", sides="S", price_max=1, credits=1)
    rt.submit(ApplyRules(RuleSet((lift,), Globals(arm_all=True))))
    rt.step()
    assert [r.name for r in rt.controller.rule_stats()] == ["fixed"]
    rt.submit(SetStrategy(True))
    rt.step()
    assert [r.name for r in rt.controller.rule_stats()] == ["lift-7", "lift-9"]


def test_a_fixed_rule_set_replaces_the_strategy_and_a_bad_one_changes_nothing() -> None:
    rt = Runtime(Config(seed=3))
    rt.submit(SetBot("SELLER", enabled=False))
    rt.run(1)
    bad = Rule("nowhere", 7, Order("B", 1, 999, IOC), flow=5, types="A", sides="S")
    ticket = rt.submit(ApplyRules(RuleSet((bad,), Globals(arm_all=True))))
    rt.step()
    assert ticket.wait() and rt.strategy_on
    lift = Rule("lift", 7, Order("B", 1, 999, IOC), types="A", sides="S", price_max=999, credits=1)
    ticket = rt.submit(ApplyRules(RuleSet((lift,), Globals(arm_all=True))))
    rt.step()
    assert ticket.wait() == [] and not rt.strategy_on
    assert rt.controller.t2t.regs.read("hb_timeout") == rt.watchdog
    for _ in range(3):
        rt.submit(PlayerOrder(7, "S", 1, 999))
        rt.run(0.1)
    (stats,) = rt.snapshot().rules
    assert (stats.name, stats.committed, stats.credits) == ("lift", 1, 0)
    rt.submit(DisarmAll())
    rt.step()
    assert "disarmed all" in [t for _, t in rt.actions]


def test_commands_from_another_thread_while_it_runs() -> None:
    rt = Runtime(Config(seed=3))
    rt.start(speed=20)
    try:
        with pytest.raises(ConsoleError):
            rt.run(1)
        token = rt.submit(SessionOrder(0, 7, "B", 1, 990)).wait()
        assert isinstance(token, str)
        bot = rt.submit(SetBot("NOISE", enabled=False, rate_hz=0))
        with pytest.raises(ConsoleError, match="positive"):
            bot.wait()
        assert lab(rt).players.bots["NOISE"].enabled  # a refused command changes nothing
        with pytest.raises(ConsoleError, match="no bot"):
            rt.submit(SetBot("NOBODY", enabled=False)).wait()
        with pytest.raises(ConsoleError, match="partition"):
            rt.submit(SessionOrder(5, 7, "B", 1, 990)).wait()
        seen = rt.snapshot().version
        later = rt.wait_snapshot(seen, timeout=2)
        assert later.version > seen and later.t_ns > 0
        with pytest.raises(ConsoleError, match="already"):
            rt.start()
    finally:
        rt.stop()
    order = rt.sessions[0].orders[token]
    assert order.price == 990 and order.status.value == "live"
    assert later.to_dict()["mode"] == "mock"


def test_a_runtime_whose_loop_fails_says_so() -> None:
    rt = Runtime(Config(seed=3, snapshot_every=1000))
    assert rt.snapshot().version == 1  # published at the start, however rarely after

    def broken(marks: list[int]) -> None:
        raise ValueError("bad frame")

    rt._advance = broken  # type: ignore[method-assign]
    rt.start(speed=20)
    for _ in range(200):  # the loop dies at its first step
        if rt._thread is None:
            break
        time.sleep(0.01)
    assert rt._thread is None
    with pytest.raises(ConsoleError, match="stopped"):
        rt.submit(Kill()).wait(1)
    assert any("bad frame" in e for e in rt.snapshot().errors)
    rt.start(speed=20)  # it can be started again
    rt.stop()


def test_a_watchdog_shorter_than_the_heartbeat_is_refused() -> None:
    with pytest.raises(ConsoleError, match="longer"):
        Runtime(Config(watchdog_ms=100, heartbeat_ms=100))
    rt = Runtime(Config(seed=3))
    lift = Rule("lift", 7, Order("B", 1, 999, IOC), types="A", sides="S", price_max=999)
    ticket = rt.submit(ApplyRules(RuleSet((lift,), Globals(arm_all=True, hb_timeout=1000))))
    rt.step()
    problems = ticket.wait()
    assert isinstance(problems, list)
    assert [p.message for p in problems] == ["globals: hb_timeout is not longer than the heartbeat"]


def test_modes_and_executors_it_cannot_run() -> None:
    with pytest.raises(ConsoleError, match="control socket"):
        Runtime(Config(mode=Mode.NETNS))
    with pytest.raises(ConsoleError, match="control socket"):
        Runtime(Config(mode=Mode.HW, executor=ExecutorKind.HOST))
    with pytest.raises(ConsoleError, match="trigger RTL"):
        Runtime(Config(mode=Mode.HW, executor=ExecutorKind.CARD, exchange="/x"))
    with pytest.raises(ConsoleError, match="card model"):
        Runtime(Config(mode=Mode.HW, executor=ExecutorKind.MODEL, exchange="/x"))
    with pytest.raises(ConsoleError, match="hw mode"):
        Runtime(Config(executor=ExecutorKind.CARD))


def test_the_strategy_stays_off_if_its_rules_are_refused() -> None:
    rt = quiet()
    fixed = Rule("fixed", 7, Order("B", 1, 1, IOC), types="A", sides="S", price_max=1, credits=2)
    rt.submit(ApplyRules(RuleSet((fixed,), Globals(arm_all=True))))
    rt.step()
    rt.controller.t2t.set_credit(0, 1)  # one spent
    real = rt.runner.card
    rt.runner.card = lambda: Card.of(rt.controller.t2t, frozenset(), rt.market.instruments)
    ticket = rt.submit(SetStrategy(True))  # every flow down: the lifter's set is refused
    rt.step()
    with pytest.raises(ConsoleError, match="not up on the card"):
        ticket.wait()
    assert not rt.strategy_on
    assert [(r.name, r.credits) for r in rt.controller.rule_stats()] == [("fixed", 1)]  # as it was
    rt.runner.card = real
    rt.submit(SetStrategy(True))
    rt.step()
    assert rt.strategy_on and cheap_offers(rt, 1) == 1


def test_turning_the_strategy_on_arms_only_books_that_trade() -> None:
    rt = quiet()
    rt.submit(SetStrategy(False))
    rt.step()
    rt.market.instruments[9] = replace(rt.market.instruments[9], state="HALTED")
    rt.submit(SetStrategy(True))
    rt.step()
    credits = {r.name: r.credits for r in rt.controller.rule_stats()}
    assert credits == {"lift-7": rt.config.orders_per_book, "lift-9": 0}


def test_snapshots_carry_each_trade_once_with_both_sides() -> None:
    rt = Runtime(Config(seed=3))
    rt.run(10)
    snap = rt.snapshot()
    trades = snap.trades
    assert 0 < len(trades) <= 100
    assert len({t.match for t in trades}) == len(trades)  # one per match, from its two fills
    owners = {"MM", "TAKER", "NOISE", "SELLER", "MANUAL", "CARD01", "CARD02"}
    for t in trades:
        assert {t.buyer, t.seller} <= owners and t.quantity > 0
        assert t.order_book_id in {7, 9} and 900 < t.price < 1100
    ours = [t for t in trades if t.buyer.startswith("CARD")]
    assert ours and all(t.seller != t.buyer for t in ours)
    assert [t.t_ns for t in trades] == sorted(t.t_ns for t in trades)
    assert {(b.order_book_id, b.partition) for b in snap.books} == {(7, 0), (9, 1)}
    rt.run(50)
    assert len(rt.snapshot().trades) == 100  # the latest hundred


def test_a_stopped_runtime_refuses_commands_and_a_successor_keeps_counting() -> None:
    rt = Runtime(Config(seed=3))
    rt.start(speed=20)
    rt.stop()
    with pytest.raises(ConsoleError, match="stopped"):
        rt.submit(Kill()).wait(0.1)  # at once: nothing would ever run it
    after = Runtime(Config(seed=4))
    after.follow(10_000)
    assert after.snapshot().version == 10_001
    after.start(speed=20)
    try:
        with pytest.raises(ConsoleError, match="before start"):
            after.follow(5)
    finally:
        after.stop()


@pytest.mark.parametrize("executor", [ExecutorKind.MODEL, ExecutorKind.HOST])
def test_finished_trigger_orders_are_reported_done_so_a_cap_does_not_stick(
    executor: ExecutorKind,
) -> None:
    rt = Runtime(Config(executor=executor, seed=3))
    rt.submit(SetBot("SELLER", enabled=False))
    rt.run(1)
    lift = Rule("lift", 7, Order("B", 1, 999, IOC), types="A", sides="S", price_max=999, credits=3)
    rules = RuleSet((lift,), Globals(arm_all=True, max_outstanding=1))
    rt.submit(ApplyRules(rules))
    rt.step()
    for _ in range(3):
        rt.submit(PlayerOrder(7, "S", 1, 999))
        rt.run(0.1)
    (stats,) = rt.snapshot().rules
    assert stats.committed == 3  # each IOC order ended, so the next could go
    assert rt.controller.t2t.outstanding(0) == 0


@pytest.mark.parametrize("executor", [ExecutorKind.MODEL, ExecutorKind.HOST])
def test_a_host_order_ending_is_not_reported_as_the_triggers(executor: ExecutorKind) -> None:
    rt = Runtime(Config(executor=executor, seed=3))
    rt.submit(SetBot("SELLER", enabled=False))
    rt.run(1)
    rest = Rule("rest", 7, Order("B", 1, 1, 0), types="A", sides="S", price_max=999, credits=1)
    rt.submit(ApplyRules(RuleSet((rest,), Globals(arm_all=True))))
    rt.step()
    rt.submit(PlayerOrder(7, "S", 1, 999))
    rt.run(0.1)
    assert rt.controller.t2t.outstanding(0) == 1  # a bid at 1 rests on the book
    rt.submit(SessionOrder(0, 7, "B", 1, 1, IOC))  # ours, from the host: it ends at once
    rt.run(0.1)
    assert rt.controller.t2t.outstanding(0) == 1


def test_hw_mode_wraps_a_card_that_will_not_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object, **__: object) -> XdmaBus:
        raise BusError("no such card")

    monkeypatch.setattr(XdmaBus, "open", refuse)
    with pytest.raises(ConsoleError, match=r"the card at 0000:01:00\.0: no such card"):
        Runtime(
            Config(
                mode=Mode.HW, executor=ExecutorKind.HOST, exchange="/x", pci_address="0000:01:00.0"
            )
        )


@pytest.mark.parametrize("executor", [ExecutorKind.MODEL, ExecutorKind.HOST])
def test_a_spent_budget_comes_back_each_period(executor: ExecutorKind) -> None:
    rt = quiet(executor=executor, orders_per_book=1, budget_period_s=5.0)
    assert cheap_offers(rt, 2) == 1  # the book's one order, then nothing
    rt.run(5)
    assert cheap_offers(rt, 2) == 1  # a new period, a new budget


def test_a_disarm_holds_the_budget_until_the_strategy_is_switched_back_on() -> None:
    rt = quiet(orders_per_book=1, budget_period_s=5.0)
    assert cheap_offers(rt, 1) == 1
    rt.submit(DisarmAll())
    rt.run(6)
    assert cheap_offers(rt, 1) == 0  # the period passed: a disarm is not undone by it
    assert any("budget refill held" in text for _, text in rt.snapshot().actions)
    rt.submit(SetStrategy(False))
    rt.submit(SetStrategy(True))  # the strategy's rules are re-armed by switching it back on
    rt.run(0.1)
    assert cheap_offers(rt, 1) == 1
    rt.run(5)
    assert cheap_offers(rt, 1) == 1  # and the refills carry on


def test_no_budget_period_keeps_the_budget_per_trading_phase() -> None:
    rt = quiet(orders_per_book=1, budget_period_s=0.0)
    assert cheap_offers(rt, 1) == 1
    rt.run(6)
    assert cheap_offers(rt, 1) == 0


def test_slow_logins_do_not_set_off_the_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    """On the wire the logins take longer than the heartbeat timeout; nothing kicks meanwhile."""
    login = OrderSession.login

    def slow(self: OrderSession, *args: object, **kwargs: object) -> None:
        login(self, *args, **kwargs)  # type: ignore[arg-type]
        end = self.client.now() + 0.6  # longer than the 500 ms watchdog
        while self.client.now() < end:
            pass

    monkeypatch.setattr(OrderSession, "login", slow)
    rt = Runtime(Config(seed=3))
    rt.run(1)
    assert [e.reason for e in rt.controller.events] == []


def daemon_like(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch, seq: Callable[[], int | None]
) -> None:
    """The lab venue, read as the daemon is: ladders from a poll that stood at feed `seq()`."""
    monkeypatch.setattr(rt.venue, "modelled", False)
    monkeypatch.setattr(rt.venue, "ladder_seq", seq)


def applied(rt: Runtime) -> int:
    expected = rt.market.sequencer.expected
    assert expected is not None
    return expected - 1


def test_books_are_judged_only_where_the_host_stands_at_the_ladders_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = quiet()
    daemon_like(rt, monkeypatch, lambda: applied(rt) + 3)  # the poll is ahead of the host
    rt.step()
    assert rt.book_checks == 0
    daemon_like(rt, monkeypatch, lambda: applied(rt))
    rt.step()
    assert (rt.book_checks, rt.book_mismatches) == (2, 0)  # both books, once per poll
    rt.step()
    assert rt.book_checks == 2


def test_a_book_that_differs_at_the_same_message_is_a_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = quiet()
    daemon_like(rt, monkeypatch, lambda: applied(rt))
    depth = rt.venue.depth
    monkeypatch.setattr(
        rt.venue,
        "depth",
        lambda obid, side: depth(obid, side)[1:] if obid == 7 else depth(obid, side),
    )
    rt.step()
    assert (rt.book_checks, rt.book_mismatches) == (2, 1)
    rt.run(0.05)  # until the next snapshot
    assert [b.match for b in rt.snapshot().books] == [False, True]
    assert any("differs from the exchange's" in text for _, text in rt.snapshot().actions)


def test_a_late_heartbeat_is_logged_with_the_gap_and_kept_as_the_longest() -> None:
    """A stalled host loop is what lets the watchdog expire: say when, and by how much."""
    rt = quiet()
    rt.run(0.5)
    lab(rt).lab.t += 300_000_000  # the loop stalls for 300 ms, past half the 500 ms watchdog
    rt.run(0.1)
    late = [text for _, text in rt.snapshot().actions if text.startswith("heartbeat late")]
    assert len(late) == 1 and "ms since the last kick" in late[0]
    assert 300 <= int(late[0].split()[2]) < 400
    assert 300_000_000 <= rt.longest_kick_gap_ns < 400_000_000
    assert not rt.controller.t2t.watchdog_expired


def test_a_heartbeat_switched_off_by_hand_is_not_late() -> None:
    rt = quiet()
    rt.submit(SetHeartbeat(False))
    rt.run(1)
    rt.submit(SetHeartbeat(True))
    rt.run(0.2)
    assert not [t for _, t in rt.snapshot().actions if t.startswith("heartbeat late")]
    assert rt.longest_kick_gap_ns < 250_000_000


def test_a_slow_step_is_logged_with_where_its_time_went(monkeypatch: pytest.MonkeyPatch) -> None:
    rt = quiet()
    rt.run(0.1)
    advance = rt._advance

    def slow(marks: list[int]) -> None:
        advance(marks)
        time.sleep(0.2)  # after the card's ring: books

    monkeypatch.setattr(rt, "_advance", slow)
    rt.step()
    monkeypatch.setattr(rt, "_advance", advance)
    rt.run(0.1)
    slow_steps = [t for _, t in rt.snapshot().actions if t.startswith("slow step")]
    splits = [
        dict(p.rsplit(" ", 1) for p in t.split("(")[1].rstrip(" ms)").split(", "))
        for t in slow_steps
    ]  # a loaded machine may add slow steps of its own: find this one
    assert all(list(parts) == list(STEP_PHASES) for parts in splits)
    assert [int(p["books"]) >= 200 for p in splits].count(True) == 1, slow_steps


def test_the_host_executor_s_orders_are_timed_from_feed_to_order_on_the_wire() -> None:
    """Each order the host sends is timed end to end on the exchange's side of the wire, and
    split into its legs: feed to the host, the host's decision, the order back to the wire."""
    rt = quiet(executor=ExecutorKind.HOST)
    assert cheap_offers(rt, 3) == 3
    rt.run(0.2)
    view: Any = rt.latency.view(modelled=True)
    samples = view["orders"]
    assert len(samples) == 3
    for s in samples:
        legs = (s["to_host_ns"], s["decide_ns"], s["to_wire_ns"])
        assert all(leg >= 0 for leg in legs) and sum(legs) == s["total_ns"] > 0
        assert s["order_book_id"] == 7
    spreads = view["order_ns"]
    assert spreads["total"]["count"] == 3 and spreads["decide"]["count"] == 3


def test_latency_is_timed_from_rows_every_venue_of_the_mode_has() -> None:
    """The daemon's wire rows need its optional --capture: only hw mode, with no cable model,
    times from them."""
    from sw.apps.console.runtime import latency_source

    assert [latency_source(m) for m in (Mode.MOCK, Mode.NETNS, Mode.HW)] == [
        "cable", "cable", "wire",
    ]  # fmt: skip


def test_a_share_of_the_order_port_offers_the_drivers_transmit_and_ring_calls() -> None:
    card = MockNic(flows=1)
    nic = Nic(card)
    share = _Share(nic)
    card.hold_tx[0] = True
    assert share.send(0, [bytes(60)]) == 1
    mark = share.tx_mark(0)
    assert mark == 1 and not share.tx_done(0, mark)
    card.release_tx(0)
    assert share.tx_done(0, mark)
    assert share.retx_head() == 0 and share.retx_frames() == (0, [])
