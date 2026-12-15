"""Tests of the console runtime, headless: the whole loop in mock mode, with the bots on."""

from __future__ import annotations

from collections import Counter

import pytest

from sw.apps.console.runtime import (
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
)
from sw.apps.t2tctl.ruleset import Globals, Order, Rule, RuleSet
from sw.hal.t2t import Reason
from tools.mock_titan.engine import IOC


def committed(rt: Runtime) -> int:
    return rt.counters[Reason.COMMITTED]


def check_the_loop(rt: Runtime) -> None:
    """Tokens unique, the throttle never exceeded, every fill matched to a commit, and the
    host's books equal to the exchange's."""
    stats = rt.lab.exchange.stats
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
    assert len(fired) == committed(rt)  # each order the rules sent is a committed fire
    snap = rt.snapshot()
    assert all(b.match for b in snap.books)
    for spec in rt.config.instruments:
        engine = rt.lab.exchange.engine.books[spec.order_book_id]
        host = rt.market.book(spec.order_book_id)
        for side in "BS":
            levels = [(lv.price, lv.quantity, lv.orders) for lv in host.depth(side)]
            assert levels == engine.depth(side)
    assert snap.errors == ()


def test_sixty_seconds_with_the_bots_on_the_card_model() -> None:
    rt = Runtime(Config(seed=3))
    rt.run(60)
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
    rt = Runtime(Config(executor=executor, seed=3))
    rt.run(5)
    before = committed(rt)
    assert before > 0
    kill = rt.submit(Kill())  # runs at the start of the next step
    rt.step()
    kill.wait()
    held = committed(rt)  # a fire already on the wire may still be committed in this step
    for _ in range(20):  # offers under the limit keep coming: none is lifted
        rt.submit(PlayerOrder(7, "S", 1, 999))
        rt.run(0.1)
    assert committed(rt) == held and rt.controller.t2t.killed
    wrong = rt.submit(Unkill("yes"))
    rt.step()
    with pytest.raises(ConsoleError, match=UNKILL_CONFIRM):
        wrong.wait()
    assert rt.controller.t2t.killed
    rt.submit(Unkill(UNKILL_CONFIRM))
    rt.submit(SetStrategy(False))
    rt.submit(SetStrategy(True))
    rt.run(10)
    assert committed(rt) > held  # trading resumes
    texts = [t for _, t in rt.snapshot().actions]
    assert "KILL set" in texts and "KILL cleared" in texts
    assert any(t.startswith("refused Unkill") for t in texts)


def test_without_its_heartbeat_the_watchdog_stops_the_triggers() -> None:
    rt = Runtime(Config(seed=3))
    rt.run(2)
    rt.submit(SetHeartbeat(False))
    rt.run(1)
    assert rt.controller.t2t.watchdog_expired and rt.counters[Reason.WATCHDOG] > 0
    held = committed(rt)
    for _ in range(10):
        rt.submit(PlayerOrder(7, "S", 1, 999))
        rt.run(0.1)
    assert committed(rt) == held
    rt.submit(SetHeartbeat(True))
    rt.run(1)
    assert not rt.controller.t2t.watchdog_expired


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
        bot = rt.submit(SetBot("NOISE", rate_hz=0))
        with pytest.raises(ConsoleError, match="positive"):
            bot.wait()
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


def test_modes_and_executors_it_cannot_run() -> None:
    with pytest.raises(ConsoleError, match="#116"):
        Runtime(Config(mode=Mode.NETNS))
    with pytest.raises(ConsoleError, match="#118"):
        Runtime(Config(mode=Mode.HW))
    with pytest.raises(ConsoleError, match="hw mode"):
        Runtime(Config(executor=ExecutorKind.CARD))
