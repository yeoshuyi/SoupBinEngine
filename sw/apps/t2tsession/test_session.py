"""Tests of the order session over the virtual cable, against the lab exchange: two partitions,
handed to the card and back."""

from __future__ import annotations

import pytest

from sw.apps.t2tsession.session import (
    OrderSession,
    OrderStatus,
    SessionError,
    SessionState,
    token_text,
)
from sw.flow.tcp import Endpoint, TcpClient
from tools.mock_titan.bots import MarketMaker, Players
from tools.mock_titan.engine import IOC, CancelReason, InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange
from tools.mock_titan.lab import T0, Lab

SPECS = [InstrumentSpec(7, "SIMA", partition=0), InstrumentSpec(9, "SIMB", partition=1)]
ACCOUNTS = [Account("CARD01", "pw", 0), Account("CARD02", "pw", 1)]
BASES = (1, 10**12)  # each partition's token range


def lab_with_market_maker() -> tuple[Lab, Players]:
    lab = Lab(Exchange(SPECS, ACCOUNTS))
    players = Players(lab.exchange, [MarketMaker("MM", SPECS, rate_hz=20, drift=0)], T0)
    for spec in SPECS:
        players.set_mid(spec.order_book_id, 1000)
    lab.before_step.append(players.step)
    return lab, players


def session(lab: Lab, partition: int, password: str = "pw") -> OrderSession:
    p = lab.profile
    client = TcpClient(
        lab.nic, 0, Endpoint(p.card_mac, p.card_ip, p.local_ports[partition]),
        p.exchange_ip, p.session_ports[partition], now=lab.now, rto=0.05,
    )  # fmt: skip
    return OrderSession(client, ACCOUNTS[partition].username, password, lab.now, BASES[partition])


def settle(lab: Lab, sessions: list[OrderSession], seconds: float = 0.2) -> None:
    end = lab.t + int(seconds * 1e9)
    while lab.t < end:
        lab.step()  # poll() alone needn't read the clock, e.g. once logged out
        for s in sessions:
            s.poll()


def test_two_partitions_trade_through_the_card() -> None:
    lab, _ = lab_with_market_maker()
    lab.run(0.5)  # the market maker quotes 998 / 1002
    sessions = [session(lab, 0), session(lab, 1)]
    for s in sessions:
        s.login()
    first = sessions[0].enter(7, "B", 1, 990)  # from the host, before the hand-off
    settle(lab, sessions)
    assert first.status is OrderStatus.LIVE and not first.by_card
    for flow, s in enumerate(sessions):
        s.hand_off(lab.nic.flows(), flow)
    sent = []
    for i in range(4):
        for s, spec in zip(sessions, SPECS, strict=True):
            sent.append(
                s.enter(spec.order_book_id, "B", 1, 1002 if i % 2 else 995, IOC if i % 2 else 0)
            )
    settle(lab, sessions)
    tokens = [o.token for o in sent]
    assert len(set(tokens)) == len(tokens) and all(o.by_card for o in sent)
    assert tokens[:2] == [token_text(2), token_text(BASES[1])]
    for o in sent:  # every predicted token was the one the card stamped
        assert o.status in (OrderStatus.LIVE, OrderStatus.DONE), o
    fills = [f for s in sessions for f in s.fills]
    assert len(fills) == 4 and {f.price for f in fills} == {1002}
    engine_tokens = {(owner, token) for owner, token in lab.exchange.engine.orders}
    assert ("CARD01", token_text(2)) in engine_tokens
    assert lab.exchange.stats.duplicate_tokens == 0 and lab.exchange.stats.malformed == 0
    assert lab.cable.stats.rx_crc_errors == 0


def test_heartbeats_keep_both_sides_alive_on_the_host_and_on_the_card() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    settle(lab, [s], 3.0)
    on_host = s.heartbeats_sent
    assert on_host >= 2
    s.hand_off(lab.nic.flows(), 0)
    settle(lab, [s], 20.0)
    assert s.heartbeats_sent >= on_host + 18
    assert s.state is SessionState.OPEN and not s.server_silent
    assert lab.exchange.stats.timeouts == 0 and lab.exchange.stats.malformed == 0


def test_cancel_on_the_card_take_back_and_log_in_again() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    s.hand_off(lab.nic.flows(), 0)
    resting = s.enter(7, "S", 2, 1100)
    settle(lab, [s])
    s.cancel(resting.token)
    settle(lab, [s])
    assert resting.status is OrderStatus.DONE and resting.cancel_reason == CancelReason.USER
    s.enter(7, "S", 1, 1100)
    s.take_back()
    assert s.next_token == 3 and not s.on_card
    third = s.enter(7, "S", 1, 1101)  # the host carries on from the card's counter
    settle(lab, [s])
    assert third.token == token_text(3) and third.status is OrderStatus.LIVE
    seen = s.next_sequence
    s.logout()
    settle(lab, [s])
    again = session(lab, 0)  # a new connection from the same port
    again.next_sequence, again.next_token = 1, s.next_token
    again.login()
    settle(lab, [again])
    # The whole stream is replayed, then the cancels of the two orders left resting at logout.
    names = [m.name for m in again.replies]
    assert names[: len(s.replies)] == [m.name for m in s.replies]
    assert names[len(s.replies) :] == ["order_canceled", "order_canceled"]
    assert again.next_sequence == seen + 2
    assert [m.number("reason") for m in again.replies[-2:]] == [CancelReason.SESSION_END] * 2


def test_order_states_from_the_replies() -> None:
    lab, players = lab_with_market_maker()
    lab.run(0.5)
    s = session(lab, 0)
    s.login()
    s.hand_off(lab.nic.flows(), 0)
    unfilled_ioc = s.enter(7, "B", 1, 900, IOC)  # nothing to trade with: done when accepted
    best_bid = s.enter(7, "B", 3, 999)  # inside the market maker's 998 bid: rests
    settle(lab, [s])
    assert unfilled_ioc.status is OrderStatus.DONE and unfilled_ioc.filled == 0
    assert best_bid.status is OrderStatus.LIVE
    players.enter(lab.t, 7, "S", 1, 999)  # someone else trades with it, a lot at a time
    settle(lab, [s])
    assert (best_bid.status, best_bid.filled) == (OrderStatus.LIVE, 1)
    players.enter(lab.t, 7, "S", 2, 999)
    settle(lab, [s])
    assert (best_bid.status, best_bid.filled) == (OrderStatus.DONE, 3)
    assert [f.quantity for f in s.fills] == [1, 2] and s.live() == []


def test_a_bad_password_is_refused() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 1, password="nope")
    with pytest.raises(SessionError, match="rejected"):
        s.login()
    with pytest.raises(SessionError):
        s.enter(9, "B", 1, 1)
