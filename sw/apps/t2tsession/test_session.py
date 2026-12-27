"""Tests of the order session over the virtual cable, against the lab exchange: two partitions,
handed to the card and back."""

from __future__ import annotations

import pytest

from sw.apps.t2tsession.session import (
    HOST_TOKENS,
    OrderSession,
    OrderStatus,
    SessionError,
    SessionState,
    token_text,
)
from sw.flow.tcp import Endpoint, TcpClient, TcpError
from sw.pktio.cable import Direction
from sw.pktio.loss import Drop, Drops, tcp_payload_has
from tools.mock_titan.bots import MarketMaker, Players
from tools.mock_titan.engine import IOC, CancelReason, InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange
from tools.mock_titan.lab import T0, Lab

SPECS = [InstrumentSpec(7, "SIMA", partition=0), InstrumentSpec(9, "SIMB", partition=1)]
ACCOUNTS = [Account("CARD01", "pw", 0), Account("CARD02", "pw", 1)]
BASES = (1, 10**12)  # each partition's token range


def host_token(partition: int, n: int = 0) -> str:
    """The n-th token of a host order sent while the card owns the connection."""
    return token_text(BASES[partition] + HOST_TOKENS + n)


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
    assert tokens[:2] == [host_token(0), host_token(1)]  # the card's counter is the trigger's
    for o in sent:
        assert o.status in (OrderStatus.LIVE, OrderStatus.DONE), o
    owners = {"CARD01": sessions[0], "CARD02": sessions[1]}
    resting = [
        (owners[who], token, r.order_id)
        for (who, token), r in lab.exchange.engine.orders.items()
        if who in owners
    ]
    assert len(resting) == 5  # the first order, and two day orders a partition on the card
    for s, token, order_id in resting:  # filed under the token the card stamped
        assert s.orders[token].order_id == order_id
    fills = [f for s in sessions for f in s.fills]
    assert len(fills) == 4 and {f.price for f in fills} == {1002}
    engine_tokens = {(owner, token) for owner, token in lab.exchange.engine.orders}
    assert ("CARD01", host_token(0)) in engine_tokens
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
    assert s.next_token == 1 and not s.on_card  # no trigger orders: the counter never moved
    third = s.enter(7, "S", 1, 1101)  # the host carries on from the card's counter
    settle(lab, [s])
    assert third.token == token_text(1) and third.status is OrderStatus.LIVE
    seen, replies = s.next_sequence, len(s.replies)
    s.logout()  # the exchange cancels the two orders left resting, but says so only on a login
    with pytest.raises(SessionError, match="new client"):
        s.login()
    s.login(client=session(lab, 0).client)  # a new connection from the same port
    settle(lab, [s])
    assert s.next_sequence == seen + 2 and len(s.replies) == replies + 2  # only what was missed
    assert [o.cancel_reason for o in s.orders.values()] == [
        CancelReason.USER,
        CancelReason.SESSION_END,
        CancelReason.SESSION_END,
    ]
    assert s.enter(7, "S", 1, 1100).token == token_text(2)
    settle(lab, [s])
    assert [o.token for o in s.live()] == [token_text(2)]


def test_a_login_replays_what_the_session_missed() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    resting = s.enter(7, "S", 2, 1100)
    settle(lab, [s])
    lab.sessions.clear()  # the connection is lost, and meanwhile the day ends: all is canceled
    lab.exchange.end_of_day(lab.t)
    assert resting.status is OrderStatus.LIVE  # the session never heard
    s.login(client=session(lab, 0).client)
    settle(lab, [s])
    assert (resting.status, resting.cancel_reason) == (OrderStatus.DONE, CancelReason.SESSION_END)


def test_a_send_that_fails_takes_no_token() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    s.hand_off(lab.nic.flows(), 0)
    real_send = lab.nic.send
    lab.nic.send = lambda *a, **k: 0  # type: ignore[method-assign]
    with pytest.raises(Exception, match="full"):
        s.enter(7, "B", 1, 990)
    lab.nic.send = real_send  # type: ignore[method-assign]
    order = s.enter(7, "B", 1, 991)
    settle(lab, [s])
    assert order.token == host_token(0) and order.status is OrderStatus.LIVE
    assert list(s.orders) == [host_token(0)]
    s.take_back()
    assert s.next_token == 1  # host orders on the card never touch the counter


def test_an_order_whose_send_raises_on_the_host_is_still_filed() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    real_send = lab.nic.send
    lab.nic.send = lambda *a, **k: 0  # type: ignore[method-assign]
    with pytest.raises(Exception, match="full"):
        s.enter(7, "B", 1, 990)
    lab.nic.send = real_send  # type: ignore[method-assign]
    second = s.enter(7, "B", 1, 991)
    settle(lab, [s])  # TCP retransmits the first: it reaches the exchange after all
    assert second.token == token_text(2)
    assert [(o.price, o.status) for o in s.orders.values()] == [
        (990, OrderStatus.LIVE),
        (991, OrderStatus.LIVE),
    ]
    with pytest.raises(SessionError, match="take the connection back"):
        s.hand_off(lab.nic.flows(), 0)
        s.login(client=session(lab, 0).client)


def test_take_back_needs_a_hand_off() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    with pytest.raises(TcpError, match="doesn't own"):
        s.take_back()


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


def cut_once(lab: Lab, token: str) -> None:
    """A hot frame cuts the first copy of the Enter Order with `token`."""
    enter = Drop(Direction.FROM_CARD, tcp_payload_has(b"UO" + token.encode()))
    lab.nic.set_preempt(True)
    lab.card.cut_host = lambda frame: Drops([enter])(Direction.FROM_CARD, frame)


def test_a_host_order_cut_short_on_the_card_is_sent_again() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    s.hand_off(lab.nic.flows(), 0)
    cut_once(lab, host_token(0))
    cut = s.enter(7, "B", 1, 900)
    later = s.enter(7, "B", 1, 901)
    settle(lab, [s])
    assert (cut.token, cut.status) == (host_token(0), OrderStatus.LIVE)
    assert (later.token, later.status) == (host_token(0, 1), OrderStatus.LIVE)
    assert s.client.cut_resends == 1 and lab.nic.counters(0).preemptions == 1
    assert [r.text("order_token") for r in s.replies] == [later.token, cut.token]


def test_a_cut_order_left_last_is_sent_from_the_host_at_the_take_back() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    s.hand_off(lab.nic.flows(), 0)
    cut_once(lab, host_token(0))
    cut = s.enter(7, "B", 1, 900)
    s.take_back()
    assert s.client.cut_resends == 1 and lab.nic.counters(0).preemptions == 1
    settle(lab, [s])
    assert cut.status is OrderStatus.LIVE and s.client.cut_resends == 1
    s.hand_off(lab.nic.flows(), 0)
    later = s.enter(7, "B", 1, 901)
    settle(lab, [s])
    assert later.status is OrderStatus.LIVE and lab.exchange.stats.duplicate_tokens == 0


def test_a_cancel_behind_an_order_found_cut_at_the_take_back_is_sent_again() -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    s.hand_off(lab.nic.flows(), 0)
    cut_once(lab, host_token(0))
    cut = s.enter(7, "B", 1, 900)
    s.cancel(cut.token)  # it commits; the order it is for did not
    s.take_back()
    settle(lab, [s])
    assert (cut.status, cut.cancel_reason) == (OrderStatus.DONE, CancelReason.USER)


def test_a_cancel_owed_to_a_resent_order_survives_a_full_transmit_ring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab, _ = lab_with_market_maker()
    s = session(lab, 0)
    s.login()
    s.hand_off(lab.nic.flows(), 0)
    cut_once(lab, host_token(0))
    cut = s.enter(7, "B", 1, 900)
    s.cancel(cut.token)
    send = lab.nic.send

    def refuse(port: int, frames: list[bytes], **kwargs: object) -> int:
        cancel = b"UX" + cut.token.encode() in frames[0]
        return 0 if cancel else send(port, frames, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(lab.nic, "send", refuse)
    with pytest.raises(TcpError, match="stayed full"):
        settle(lab, [s], 2.0)
    monkeypatch.undo()
    settle(lab, [s])
    assert (cut.status, cut.cancel_reason) == (OrderStatus.DONE, CancelReason.USER)
