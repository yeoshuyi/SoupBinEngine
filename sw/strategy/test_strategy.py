"""Tests of the strategy API and the end-to-end loop in mock mode: a seller offers under the
rule's limit, the card model fires, the lab exchange fills it, the order session sees the
execution, the credits drop, and the host's books still match the exchange's."""

from __future__ import annotations

from dataclasses import dataclass, field

from sw.apps.t2tctl.control import Controller
from sw.apps.t2tctl.image import Card
from sw.apps.t2tsession.session import TOKEN, Fill, OrderSession, OrderStatus
from sw.book.market import Instrument, MarketBook, Update
from sw.book.order_book import Level
from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.t2t import T2t
from sw.strategy.api import BboLifter, Book, Runner
from tools.mock_titan.bots import MarketMaker, Players
from tools.mock_titan.engine import InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange
from tools.mock_titan.lab import T0, Lab

SPECS = [InstrumentSpec(7, "SIMA", partition=0), InstrumentSpec(9, "SIMB", partition=1)]
ACCOUNTS = [Account("CARD01", "pw", 0), Account("CARD02", "pw", 1)]
UDP_PAYLOAD_AT = 42


def market_with(bid: int, offer: int) -> MarketBook:
    market = MarketBook()
    market.instruments[7] = Instrument(7, "SIMA", state="CONTINUOUS")
    book = market.book(7)
    book.add(1, "B", bid, 1)
    book.add(2, "S", offer, 1)
    return market


def top_update() -> Update:
    return Update("add", 7, 0, 0, top_changed=True)


def test_the_lifter_recentres_on_the_bbo_and_spends_its_budget() -> None:
    lifter = BboLifter([Book(7, edge=1, orders=3)])
    rules = lifter.on_update(top_update(), market_with(998, 1002))
    assert rules is not None
    (rule,) = rules.rules
    assert (rule.price_max, rule.order.price, rule.credits, rule.sides) == (999, 999, 3, "S")
    assert lifter.on_update(top_update(), market_with(998, 1002)) is None  # the same limit
    assert lifter.on_update(Update("add", 7, 0, 0), market_with(990, 1000)) is None  # no top move
    assert lifter.on_update(top_update(), MarketBook()) is None  # no two-sided market
    assert lifter.on_fill(Fill("t", 1, 999, 1), 7) is None
    moved = lifter.on_update(top_update(), market_with(1000, 1004))
    assert moved is not None and (moved.rules[0].price_max, moved.rules[0].credits) == (1001, 3)
    assert lifter.on_update(top_update(), market_with(0, 2)) is not None
    assert lifter.rules().rules == ()  # a limit at or under 0 trades nothing


@dataclass
class Loop:
    """The lab with the card model, partition 0's session on the card, and the strategy."""

    lab: Lab
    players: Players
    session: OrderSession
    market: MarketBook
    runner: Runner
    lifter: BboLifter
    fills_seen: int = 0
    updates: list[Update] = field(default_factory=list)

    def step(self, n: int = 1) -> None:
        p = self.lab.profile
        for _ in range(n):
            self.lab.step()
            self.session.poll()
            other = self.session.client.other
            while other:
                frame = other.pop(0)
                if frame[30:34] == bytes(int(b) for b in p.feed_group.split(".")):
                    for u in self.market.on_datagram(frame[UDP_PAYLOAD_AT:]):
                        self.updates.append(u)
                        self.runner.on_update(u, self.market)
            for fill in self.session.fills[self.fills_seen :]:
                order = self.session.orders[fill.token]
                self.runner.on_fill(fill, order.order_book_id)
            self.fills_seen = len(self.session.fills)


def new_client(lab: Lab) -> TcpClient:
    p = lab.profile
    return TcpClient(
        lab.nic, 0, Endpoint(p.card_mac, p.card_ip, p.local_ports[0]), p.exchange_ip,
        p.session_ports[0], now=lab.now, rto=0.05,
    )  # fmt: skip


def loop(orders: int, earlier: bool = False) -> Loop:
    lab = Lab(Exchange(SPECS, ACCOUNTS), t2t=True)
    players = Players(lab.exchange, [MarketMaker("MM", SPECS, rate_hz=50, drift=0)], T0)
    for spec in SPECS:
        players.set_mid(spec.order_book_id, 1000)
    lab.before_step.append(players.step)
    client = new_client(lab)
    if earlier:  # an earlier run of the account, with its own tokens, leaves an order resting
        old = OrderSession(new_client(lab), "CARD01", "pw", lab.now, token_base=10**9)
        old.login()
        old.enter(7, "B", 1, 900)
        lab.run(0.05)
        old.logout()
        client.other.extend(old.client.other)  # the feed it read while it ran
    session = OrderSession(client, "CARD01", "pw", lab.now)
    market = MarketBook()
    lifter = BboLifter([Book(7, orders=orders)])
    controller = Controller(T2t(lab.card))
    framers = {0: lambda packet: client.stamped_frame(packet, TOKEN)}
    card = Card.of(controller.t2t, frozenset({0}), market.instruments)
    runner = Runner(lifter, controller, framers, lambda: card)
    looped = Loop(lab, players, session, market, runner, lifter)
    session.login()
    session.hand_off(lab.nic.flows(), 0)
    looped.step(300)  # the directory, the states and the market maker's quotes
    return looped


def levels(book: list[Level]) -> list[tuple[int, int, int]]:
    return [(lv.price, lv.quantity, lv.orders) for lv in book]


def test_the_full_loop_in_mock_mode() -> None:
    lp = loop(orders=2)
    assert lp.runner.applied >= 1 and lp.runner.refused == []
    t2t = lp.runner.controller.t2t
    assert t2t.credit(0) == 2  # armed at the mid, 1000
    for _ in range(3):  # three sellers under the limit; the budget is two
        lp.players.enter(lp.lab.t, 7, "S", 1, 999)
        lp.step(100)
    card_orders = [o for o in lp.session.orders.values() if o.by_trigger]
    assert len(card_orders) == 2 and all(o.status is OrderStatus.DONE for o in card_orders)
    assert [(f.quantity, f.price) for f in lp.session.fills] == [(1, 999), (1, 999)]
    assert t2t.credit(0) == 0 and lp.lifter.filled == {7: 2}
    assert lp.lab.exchange.stats.throttle_breaches == 0
    tokens = lp.lab.exchange.engine.tokens["CARD01"]
    assert len(tokens) == 2 and {o.token for o in card_orders} == tokens
    assert lp.lab.exchange.engine.positions["CARD01"][7].quantity == 2
    for spec in SPECS:  # the host's books, from the feed copy, match the exchange's
        engine = lp.lab.exchange.engine.books[spec.order_book_id]
        host = lp.market.book(spec.order_book_id)
        for side in "BS":
            assert levels(host.depth(side)) == engine.depth(side), (spec, side)
    third = lp.lab.exchange.engine.books[7].depth("S")[0]
    assert third[0] == 999  # the third seller rests: no credits left to lift it
    lp.session.take_back()  # the card's counter is ahead of the session: its own orders
    assert lp.session.next_token == 3


def test_replayed_orders_of_an_earlier_run_are_not_taken_for_the_cards() -> None:
    lp = loop(orders=1, earlier=True)
    lp.players.enter(lp.lab.t, 7, "S", 1, 999)
    lp.step(100)
    lp.session.take_back()
    lp.session.logout()
    lp.session.next_sequence = 1  # a login that asks for the whole day again
    lp.session.login(client=new_client(lp.lab))
    assert len(lp.session.fills) == 1  # the replayed execution is not filed twice
    old = f"{10**9:014d}"
    accepted = [m for m in lp.session.replies if m.name == "order_accepted"]
    assert [m.text("order_token") for m in accepted].count(old) == 2  # once per login
    assert old not in lp.session.orders
    assert [o.token for o in lp.session.orders.values() if o.by_trigger] == [f"{1:014d}"]


def test_a_card_order_in_flight_at_the_take_back_is_still_filed() -> None:
    lp = loop(orders=1)
    lp.players.enter(lp.lab.t, 7, "S", 1, 999)
    while lp.runner.controller.t2t.credit(0):  # until the card fires, before the reply
        lp.lab.step()
    lp.session.take_back()
    lp.step(100)
    (fired,) = [o for o in lp.session.orders.values() if o.by_trigger]
    assert fired.status is OrderStatus.DONE and lp.session.fills[0].token == fired.token


def test_the_runner_rearms_and_refuses_bad_rule_sets() -> None:
    lp = loop(orders=2)
    ctl = lp.runner.controller
    ctl.disarm_all()
    lp.runner.on_update(Update("state", 7, 0, 0), lp.market)  # back to continuous: re-armed
    assert ctl.t2t.credit(0) == 2
    lifter = BboLifter([Book(7, flow=1)])  # flow 1 is not up on the card
    runner = Runner(lifter, ctl, lp.runner.framers, lambda: Card(flows_up=frozenset({0})))
    runner.on_update(top_update(), market_with(998, 1002))
    ((_, problems),) = runner.refused
    assert runner.applied == 0 and [str(p) for p in problems] == [
        "lift-7: flow 1 is not up on the card"
    ]


def test_a_host_order_after_card_fires_gets_the_next_token() -> None:
    lp = loop(orders=1)
    lp.players.enter(lp.lab.t, 7, "S", 1, 999)
    lp.step(100)
    (fired,) = [o for o in lp.session.orders.values() if o.by_trigger]
    manual = lp.session.enter(7, "B", 1, 900)  # through the card's stamp, after its own order
    lp.step(100)
    assert int(manual.token) == int(fired.token) + 1 and manual.status is OrderStatus.LIVE
    lp.session.take_back()  # the card's counter agrees with the session


def test_a_trigger_order_between_a_host_order_and_its_send_is_told_apart() -> None:
    lp = loop(orders=1)
    real_send = lp.session.client.send_order

    def fire_first(payload: bytes, with_token: bool = True) -> None:
        lp.players.enter(lp.lab.t, 7, "S", 1, 999)  # the trigger fires on this before ...
        while lp.runner.controller.t2t.credit(0):
            lp.lab.step()
        real_send(payload, with_token)  # ... the host's frame goes out

    lp.session.client.send_order = fire_first  # type: ignore[method-assign]
    manual = lp.session.enter(7, "B", 1, 900)
    assert manual.token == ""  # not known until the exchange accepts it
    lp.step(100)
    (fired,) = [o for o in lp.session.orders.values() if o.by_trigger]
    assert (fired.token, fired.price, fired.status) == (f"{1:014d}", 1000, OrderStatus.DONE)
    assert (manual.token, manual.price, manual.status) == (f"{2:014d}", 900, OrderStatus.LIVE)
    assert not manual.by_trigger and lp.session.orders[manual.token] is manual


def test_a_lost_host_order_and_rejects_on_the_card() -> None:
    lp = loop(orders=0)
    real_send = lp.session.client.send_order
    lp.session.client.send_order = lambda payload, with_token=True: None  # type: ignore[method-assign]
    lost = lp.session.enter(7, "B", 1, 900)  # cut short: never on the line
    lp.session.client.send_order = real_send  # type: ignore[method-assign]
    second = lp.session.enter(7, "B", 2, 901)
    lp.step(100)
    assert lost.status is OrderStatus.UNSENT and (second.token, second.status) == (
        f"{1:014d}", OrderStatus.LIVE,
    )  # fmt: skip
    rejected = lp.session.enter(12345, "B", 1, 900)  # a book the exchange does not know
    lp.step(100)
    assert rejected.status is OrderStatus.REJECTED and rejected.token == f"{2:014d}"
