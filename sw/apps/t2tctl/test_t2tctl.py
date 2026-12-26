"""Tests of t2tctl: the rule format, validation, compiling, applying by bank swap, re-arming,
and the two executors trading against the lab exchange."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from sw.apps.t2tctl.control import Controller
from sw.apps.t2tctl.host import HostExecutor
from sw.apps.t2tctl.image import Card, Framer, compile_image, enter_order, validate
from sw.apps.t2tctl.ruleset import Globals, Order, Rule, RuleSet, RuleSetError
from sw.apps.t2tsession.session import TOKEN, OrderSession
from sw.book.market import Instrument, MarketBook
from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.t2t import TAPS, CamEntry, Reason, T2t, T2tError, Table
from sw.hal.t2t import Rule as RuleRow
from sw.pktio.udp import Datagram, build, multicast_mac
from sw.proto import itch
from sw.proto.model import Value
from sw.proto.moldudp64 import Packet
from tools.mock_titan.bots import MarketMaker, Players
from tools.mock_titan.engine import InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange
from tools.mock_titan.lab import T0, Lab

SPECS = [InstrumentSpec(7, "SIMA", partition=0), InstrumentSpec(9, "SIMB", partition=1)]
ACCOUNTS = [Account("CARD01", "pw", 0), Account("CARD02", "pw", 1)]
LIFT = Rule("lift-sima", 7, Order("B", 1, 1002, 3), types="A", sides="S", price_max=1002, credits=2)
RULES = RuleSet((LIFT,), Globals(arm_all=True))
UP = Card(flows_up=frozenset({0, 1}))


def problems(rules: RuleSet, card: Card = UP) -> list[str]:
    return [str(p) for p in validate(rules, card)]


# The format


def test_json_round_trip() -> None:
    text = RULES.to_json()
    assert RuleSet.from_json(text) == RULES
    assert RuleSet.from_json("{}") == RuleSet()


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("[]", "must be an object"),
        ('{"rule": []}', "unknown keys rule"),
        ('{"rules": {}}', "rules must be a list"),
        ('{"rules": [{"name": "x", "order_book_id": 7}]}', "order is required"),
        ('{"rules": [{"name": "x", "order": {}}]}', "order_book_id required"),
        ('{"rules": [{"name": "x", "order_book_id": "7", "order": {}}]}', "must be int"),
        ('{"rules": [{"name": "x", "order_book_id": 7, "order": {"qty": 1}}]}', "unknown keys"),
        ('{"globals": {"arm_all": 1}}', "arm_all must be bool"),
        ('{"globals": {"max_quantity": true}}', "max_quantity must be int"),
        ("{", "not JSON"),
    ],
)
def test_json_errors(text: str, error: str) -> None:
    with pytest.raises(RuleSetError, match=error):
        RuleSet.from_json(text)


# Validation


def test_a_good_rule_set_has_no_problems() -> None:
    directory = {7: Instrument(7, "SIMA", round_lot_size=1)}
    assert problems(RULES, replace(UP, instruments=directory)) == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"name": ""}, "needs a name"),
        ({"types": "AX"}, "types must be letters of"),
        ({"types": ""}, "types must be letters of"),
        ({"sides": "Q"}, "sides must be letters of BS"),
        ({"price_min": 1003}, "price_min at most price_max"),
        ({"price_max": 1 << 31}, "prices must be 32-bit"),
        ({"quantity_min": 5, "quantity_max": 4}, "quantity_min at most"),
        ({"credits": 256}, "credits must be 0 to 255"),
        ({"mode": "fast"}, "mode must be one of"),
        ({"flow": 3}, "flow 3 is not up"),
        ({"order": Order("X", 1, 1002)}, "side B or S"),
        ({"order": Order("B", 1, 1002, 9)}, "time_in_force"),
        ({"order": Order("B", 0, 1002)}, "quantity 0 is outside"),
        ({"order": Order("B", 1, 0)}, "price must be positive"),
    ],
)
def test_rule_problems(change: dict[str, object], problem: str) -> None:
    rules = RuleSet((replace(LIFT, **change),), RULES.globals)  # type: ignore[arg-type]
    found = problems(rules)
    assert any(problem in p for p in found), found


def test_set_problems() -> None:
    other = replace(LIFT, name="other", mode="confirmed")
    found = problems(RuleSet((LIFT, LIFT, other)))
    assert "lift-sima: the name is used twice" in found
    assert "other: flow 0 is speculative: one mode per flow" in found
    elsewhere = replace(other, flow=1, order_book_id=LIFT.order_book_id + 1)
    assert problems(RuleSet((LIFT, elsewhere))) == []
    book = LIFT.order_book_id  # the card fires the first rule for the book that takes the type
    assert problems(RuleSet((LIFT, replace(other, flow=1, types="AE")))) == [
        f"other: rule lift-sima comes first on book {book} for type A,"
        " so this rule never fires on A"
    ]
    assert problems(RuleSet((LIFT, replace(other, flow=1, types="E")))) == []
    too_many = RuleSet(
        tuple(replace(LIFT, name=str(i), order_book_id=LIFT.order_book_id + i) for i in range(3))
    )
    assert problems(too_many, replace(UP, cam_entries=2)) == ["3 rules; the card holds 2"]


def test_limits_and_the_directory() -> None:
    limited = RuleSet((replace(LIFT, order=Order("B", 10, 1002)),), Globals(max_quantity=5))
    assert problems(limited) == ["lift-sima: order quantity 10 is outside 1 to 5"]
    limited = replace(limited, globals=Globals(max_notional=10_019))
    assert problems(limited) == ["lift-sima: order notional 10020 is over 10019"]
    assert problems(replace(limited, globals=Globals(max_notional=10_020))) == []
    card = replace(UP, instruments={9: Instrument(9)})
    assert problems(RULES, card) == ["lift-sima: order book 7 is not in the directory"]
    card = replace(UP, instruments={7: Instrument(7, round_lot_size=100)})
    assert problems(RULES, card) == ["lift-sima: quantity 1 is not in lots of 100"]


# Compiling


def test_compiled_rows() -> None:
    def framer(packet: bytes) -> bytes:
        return bytes(54) + packet  # Ethernet, IPv4 and TCP headers, all zero

    confirmed = replace(LIFT, name="sell-side", flow=1, sides="B", types="EC", mode="confirmed")
    image = compile_image(RuleSet((LIFT, confirmed)), {0: framer, 1: framer})
    rows = [RuleRow.from_words(e.rule) for e in image.entries]
    assert (rows[0].type_mask, rows[0].side_mask) == (1 << TAPS[ord("A")].bit, 0b10)
    assert rows[1].type_mask == 1 << TAPS[ord("E")].bit | 1 << TAPS[ord("C")].bit
    assert (rows[1].side_mask, rows[0].price_max) == (0b01, 1002)
    assert [CamEntry.from_words(e.cam) for e in image.entries] == [
        CamEntry(7, 0, 0), CamEntry(7, 1, 1),
    ]  # fmt: skip
    assert image.confirmed == {1} and image.credits == (2, 2)
    assert image.entries[0].header[12] == 54 + len(enter_order(7, LIFT))


# On the card model, in the lab


def lab_and_session(t2t: bool) -> tuple[Lab, Players, OrderSession]:
    """The lab with a market maker quoting 998 / 1002, and partition 0's session logged in."""
    lab = Lab(Exchange(SPECS, ACCOUNTS), t2t=t2t)
    players = Players(lab.exchange, [MarketMaker("MM", SPECS, rate_hz=50, drift=0)], T0)
    for spec in SPECS:
        players.set_mid(spec.order_book_id, 1000)
    lab.before_step.append(players.step)
    p = lab.profile
    client = TcpClient(
        lab.nic, 0, Endpoint(p.card_mac, p.card_ip, p.local_ports[0]), p.exchange_ip,
        p.session_ports[0], now=lab.now, rto=0.05,
    )  # fmt: skip
    session = OrderSession(client, "CARD01", "pw", lab.now)
    session.login()
    return lab, players, session


def lab_with_card() -> tuple[Lab, Players, OrderSession, Controller]:
    lab, players, session = lab_and_session(t2t=True)
    session.hand_off(lab.nic.flows(), 0)
    return lab, players, session, Controller(T2t(lab.card))


def framers(session: OrderSession) -> dict[int, Framer]:
    return {0: lambda packet: session.client.stamped_frame(packet, TOKEN)}


def sell_three(lab: Lab, players: Players, poll: Callable[[], None] = lambda: None) -> None:
    """Three new offers at 1001, under the market maker's, each a tapped A on the feed."""
    for _ in range(3):
        players.enter(lab.t, 7, "S", 1, 1001)
        for _ in range(100):
            lab.step()
            poll()


def test_the_card_lifts_offers_until_its_credits_run_out() -> None:
    lab, players, session, ctl = lab_with_card()
    ctl.apply(compile_image(RULES, framers(session)))
    sell_three(lab, players)
    ctl.drain()
    (stats,) = ctl.rule_stats()
    assert (stats.committed, stats.credits, stats.stopped) == (2, 0, (("NO_CREDIT", 1),))
    position = lab.exchange.engine.positions["CARD01"][7]
    assert (position.quantity, position.cash) == (2, -2 * 1001)  # both lifted the 1001 offers
    assert len(lab.exchange.engine.tokens["CARD01"]) == 2


def test_apply_swaps_whole_images_and_keeps_unchanged_credits() -> None:
    _, _, session, ctl = lab_with_card()
    t = ctl.t2t
    other = replace(LIFT, name="lift-simb", order_book_id=9, credits=4)
    ctl.apply(compile_image(RuleSet((LIFT, other)), framers(session)))
    assert [t.credit(0), t.credit(1)] == [2, 4]
    assert t.regs.read_field("ctrl", "arm_all") == 0
    t.set_credit(0, 1)  # one trade happened
    moved = RuleSet((LIFT, replace(other, price_max=999)), Globals(arm_all=True))
    ctl.apply(compile_image(moved, framers(session)))
    assert [t.credit(0), t.credit(1)] == [1, 4]  # rule 0, unchanged, keeps what it has left
    assert t.regs.read_field("ctrl", "arm_all") == 1
    assert ctl.image is not None
    assert t.read_row(Table.RULES, 1, active=True) == ctl.image.entries[1].rule
    ctl.apply(compile_image(RuleSet((other,)), framers(session)))
    assert [t.credit(0), t.credit(1)] == [4, 0]
    assert t.read_row(Table.CAM, 1, active=True) == [0, 0]


def test_kill_and_rearm_after_the_book_returns_to_continuous() -> None:
    lab, players, session, ctl = lab_with_card()
    once = replace(LIFT, name="once", order_book_id=8)  # its book returns too, but it stays off
    rules = RuleSet((once, replace(LIFT, rearm=True)), RULES.globals)
    ctl.apply(compile_image(rules, framers(session)))
    ctl.kill()
    sell_three(lab, players)
    ctl.drain()
    assert ctl.rule_stats()[0].committed == 0 and ctl.t2t.killed
    ctl.unkill()
    ctl.disarm_all()
    market = MarketBook()
    for state, credits in (("HALTED", [0, 0]), ("CONTINUOUS", [0, 2])):
        for book in (8, 7):
            values: dict[str, Value] = {
                "timestamp_ns": 1, "order_book_id": book, "state_name": state
            }  # fmt: skip
            for update in market.apply(itch.encode("order_book_state", values)):
                ctl.on_update(update, market)
        assert [ctl.t2t.credit(0), ctl.t2t.credit(1)] == credits, state


def test_rearm_by_name() -> None:
    _, _, session, ctl = lab_with_card()
    rules = RuleSet(
        tuple(
            replace(LIFT, name=n, credits=c, order_book_id=7 + i)
            for i, (n, c) in enumerate((("a", 1), ("b", 2), ("c", 3)))
        )
    )
    ctl.apply(compile_image(rules, framers(session)))
    ctl.disarm_all()
    ctl.rearm(["c", "b"])
    assert [ctl.t2t.credit(i) for i in range(3)] == [0, 2, 3]
    ctl.rearm()
    assert [ctl.t2t.credit(i) for i in range(3)] == [1, 2, 3]


def test_changing_credits_or_mode_rearms_the_rule() -> None:
    _, _, session, ctl = lab_with_card()
    t = ctl.t2t
    for rule, credits, confirmed in (
        (LIFT, 2, 0),
        (replace(LIFT, credits=0), 0, 0),  # credits 0 disarms it
        (replace(LIFT, credits=10), 10, 0),
        (replace(LIFT, credits=1), 1, 0),  # lowered, not kept at 10
        (replace(LIFT, credits=1, mode="confirmed"), 1, 1),
    ):
        t.set_credit(0, 7)  # what the card has left of the last rule set
        ctl.apply(compile_image(RuleSet((rule,)), framers(session)))
        assert (t.credit(0), t.regs.read_field("flow_mode", "confirmed", index=0)) == (
            credits,
            confirmed,
        )


@pytest.mark.parametrize(
    "bad",
    [
        Globals(poison_burst=300),
        Globals(bucket_burst=-1),
        Globals(deadline_margin=256),
        Globals(max_outstanding=256),
        Globals(disarm_ports=4),
        Globals(hb_timeout=1 << 32),
    ],
)
def test_bad_globals_are_refused_before_anything_is_written(bad: Globals) -> None:
    _, _, session, ctl = lab_with_card()
    ctl.apply(compile_image(RULES, framers(session)))
    other = RuleSet((replace(LIFT, order_book_id=9, credits=5),), bad)
    assert any(p.startswith("globals:") for p in problems(other))
    with pytest.raises(ValueError):
        ctl.apply(compile_image(other, framers(session)))
    t = ctl.t2t
    assert ctl.image is not None and ctl.image.ruleset == RULES
    assert (
        t.credit(0) == 2
        and CamEntry.from_words(t.read_row(Table.CAM, 0, active=True)).order_book_id == 7
    )
    assert problems(RuleSet((), Globals(bucket_burst=256, hb_timeout=-5, disarm_ports=99))) == [
        "globals: hb_timeout -5 does not fit its register",
        "globals: bucket_burst 256 does not fit its register",
        "globals: disarm_ports 99 does not fit its register",
    ]
    assert problems(RuleSet((), Globals(max_notional=-1))) == [
        "globals: max_quantity and max_notional must not be negative"
    ]


def test_the_image_must_fit_the_block() -> None:
    _, _, session, ctl = lab_with_card()
    card = Card.of(ctl.t2t, frozenset({0}), None)
    assert (card.cam_entries, card.slots) == (64, 64)
    too_many = RuleSet(tuple(replace(LIFT, name=str(i), order_book_id=i) for i in range(65)))
    assert problems(too_many, card) == ["65 rules; the card holds 64"]
    with pytest.raises(T2tError, match="65 rules"):
        ctl.apply(compile_image(too_many, framers(session)))
    beyond = RuleSet((replace(LIFT, flow=2),))
    with pytest.raises(T2tError, match="beyond this block's 2 flows"):
        ctl.apply(compile_image(beyond, {2: framers(session)[0]}))
    assert ctl.t2t.credit(0) == 0  # nothing of it was written
    ctl.apply(compile_image(RuleSet((LIFT,)), framers(session)))
    armed = ctl.t2t.credit(0)
    clash = compile_image(RuleSet((LIFT, replace(LIFT, name="b"))), framers(session))
    with pytest.raises(T2tError, match="take the same type"):
        ctl.apply(clash)
    assert ctl.t2t.credit(0) == armed > 0  # refused before the live rules were disarmed
    assert problems(RuleSet((replace(LIFT, order_book_id=1 << 32),))) == [
        "lift-sima: order_book_id must be 32-bit"
    ]


# The host executor


def host_executor(lab: Lab, session: OrderSession) -> HostExecutor:
    p = lab.profile
    return HostExecutor(
        {0: session}, now=lambda: lab.t * 16113 // 100_000, feed=(p.feed_group, p.feed_udp_port)
    )  # card cycles at 161.13 MHz


def test_the_host_executor_reads_only_the_feed() -> None:
    lab, _, session = lab_and_session(t2t=False)
    host = host_executor(lab, session)
    p = lab.profile
    datagram = Datagram(
        bytes(6), multicast_mac("239.9.9.9"), p.exchange_ip, "239.9.9.9", 50000, p.feed_udp_port,
        Packet("SESSION001", 1, ()).encode(),
    )  # fmt: skip
    host.on_frame(build(datagram))
    assert host.block.mold_next == 0
    host.on_frame(build(replace(datagram, dst_ip=p.feed_group)))
    assert host.block.mold_next == 1


def test_the_host_executor_trades_the_same_rules_through_the_session() -> None:
    lab, players, session = lab_and_session(t2t=False)
    host = host_executor(lab, session)

    def poll() -> None:
        session.poll()
        while session.client.other:
            host.on_frame(session.client.other.pop(0))

    poll()  # the feed so far, opening states included, before the rules go live
    host.controller.apply(compile_image(RULES, framers(session)))
    sell_three(lab, players, poll)
    assert host.sent == 2 and len(session.orders) == 2
    assert lab.exchange.engine.positions["CARD01"][7].quantity == 2
    host.controller.drain()
    assert host.controller.rule_stats()[0].committed == 2


def test_the_host_executor_never_sends_a_poisoned_order() -> None:
    lab, players, session = lab_and_session(t2t=False)
    host = host_executor(lab, session)

    def poll() -> None:
        session.poll()
        while session.client.other:
            host.on_frame(session.client.other.pop(0))

    poll()
    under = RuleSet((replace(LIFT, price_max=1000),), RULES.globals)  # the offers at 1001 fail it
    host.controller.apply(compile_image(under, framers(session)))
    sell_three(lab, players, poll)
    assert host.sent == 0 and session.orders == {}
    assert host.controller.t2t.counters()[Reason.POISON_RULE] == 3  # read as the console does


def test_keep_spent_carries_a_rules_spending_across_a_change() -> None:
    _, _, session, ctl = lab_with_card()
    t = ctl.t2t
    ctl.apply(compile_image(RuleSet((replace(LIFT, credits=5),)), framers(session)))
    t.set_credit(0, 3)  # two orders sent
    moved = RuleSet((replace(LIFT, credits=5, price_max=999),))
    ctl.apply(compile_image(moved, framers(session)), keep_spent=True)
    assert t.credit(0) == 3
    t.set_credit(0, 0)  # all five spent
    more = RuleSet((replace(LIFT, credits=6, price_max=998),))
    ctl.apply(compile_image(more, framers(session)), keep_spent=True)
    assert t.credit(0) == 1  # a budget of 6, 5 of it spent
    renamed = RuleSet((replace(LIFT, name="new", credits=6, price_max=997),))
    ctl.apply(compile_image(renamed, framers(session)), keep_spent=True)
    assert t.credit(0) == 6  # a new rule starts afresh
    ctl.apply(compile_image(moved, framers(session)))
    assert t.credit(0) == 5  # without keep_spent, the configured credits


def test_keep_spent_follows_a_rule_to_another_entry() -> None:
    _, _, session, ctl = lab_with_card()
    t = ctl.t2t
    other = replace(LIFT, name="other", order_book_id=9, credits=4)
    ctl.apply(compile_image(RuleSet((other, replace(LIFT, credits=5))), framers(session)))
    t.set_credit(1, 2)  # LIFT, at entry 1, spent three
    moved = RuleSet((replace(LIFT, credits=5, price_max=999),))  # now at entry 0
    ctl.apply(compile_image(moved, framers(session)), keep_spent=True)
    assert [t.credit(0), t.credit(1)] == [2, 0]


def test_applying_the_same_watchdog_again_does_not_restart_it() -> None:
    lab, _, session, ctl = lab_with_card()
    rules = RuleSet((LIFT,), Globals(arm_all=True, hb_timeout=1000))
    ctl.apply(compile_image(rules, framers(session)))
    block = lab.card.t2t
    assert block is not None
    started = block.last_kick
    lab.card.cycles += 600
    ctl.apply(
        compile_image(RuleSet((replace(LIFT, price_max=999),), rules.globals), framers(session))
    )
    assert block.last_kick == started  # unchanged: not written again
    lab.card.cycles += 600
    assert ctl.t2t.watchdog_expired
    ctl.apply(
        compile_image(RuleSet((LIFT,), Globals(arm_all=True, hb_timeout=5000)), framers(session))
    )
    assert block.last_kick == lab.card.cycles  # a new timeout counts from its write
