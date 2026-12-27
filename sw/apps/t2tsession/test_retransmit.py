"""Tests of the order session recovering from loss and from cut frames while the card owns the
connection, against the lab exchange: orders fired by the card's trigger and sent by the host,
with chosen frames dropped by the cable (sw.pktio.loss) or cut short on the line."""

from __future__ import annotations

from collections import Counter as Tally

import pytest

from sw.apps.t2tsession.session import (
    HOST_TOKENS,
    OrderSession,
    OrderStatus,
    SessionError,
    SessionState,
    token_text,
)
from sw.flow.card_sent import CUT_TRIES, SETTLE_S
from sw.flow.packet import parse_segment, seq_lt
from sw.flow.tcp import State, TcpClient, TcpError
from sw.hal.flows import RETX_SLOTS, Field
from sw.hal.mock_flows import MockFlowTable
from sw.pktio.cable import Direction
from sw.pktio.loss import Drop
from tb.lib.t2t_orders import exchange
from tb.lib.t2t_retx import HEARTBEAT, RetxScript, enter_order_of, lost_once, packets
from tb.lib.test_t2t_orders import run_card_clock
from tools.mock_titan.engine import CancelReason
from tools.mock_titan.lab import Lab

ANSWERS = ("order_accepted", "order_rejected")


def script() -> RetxScript:
    lab = Lab(exchange(), t2t=True)
    run_card_clock(lab, lab.card)
    s = RetxScript(lab)
    s.start()
    return s


def fired(n: int) -> str:
    return token_text(n)


def host(n: int = 0) -> str:
    """The n-th token of flow 0's host orders on the card."""
    return token_text(1 + HOST_TOKENS + n)


def cut(s: RetxScript, token: str, times: int = 1) -> None:
    """A hot frame cuts the first `times` copies of the Enter Order with `token`."""
    left = [times]

    def hit(frame: bytes) -> bool:
        if not left[0] or enter_order_of(token) not in frame:
            return False
        left[0] -= 1
        return True

    s.lab.nic.set_preempt(True)
    s.lab.card.cut_host = hit


def run_for(s: RetxScript, seconds: float) -> None:
    end = s.lab.t + int(seconds * 1e9)
    while s.lab.t < end:
        s.step()


def check(s: RetxScript, cuts: int = 0, stream: bool = True) -> None:
    """Every order answered once, and the exchange took exactly what the card committed."""
    s.acknowledged()
    s.read_ring()
    exchange_ = s.lab.exchange
    assert exchange_.stats.duplicate_tokens == 0 and exchange_.stats.malformed == 0
    assert exchange_.stats.timeouts == 0 and s.lab.cable.stats.rx_crc_errors == cuts
    for session in s.sessions:
        answers = Tally(r.text("order_token") for r in session.replies if r.name in ANSWERS)
        sent = [t for t, o in session.orders.items() if o.status is not OrderStatus.UNSENT]
        assert answers == Tally(sent)
    tokens = [t for session in s.sessions for t in ((session.username, t) for t in session.orders)]
    assert len(tokens) == len(set(tokens))
    if stream:
        for flow in range(len(s.sessions)):
            assert b"".join(s.ring_payloads(flow)) == bytes(s.taken[flow])


def test_a_lost_fired_order_is_resent_from_the_ring() -> None:
    s = script()
    session = s.sessions[0]
    drops = s.lose(lost_once(Direction.FROM_CARD, enter_order_of(fired(2))))
    for _ in range(2):
        s.answered(session, s.fire_now(0))
    order = session.orders[fired(2)]
    assert order.by_trigger and order.status is OrderStatus.LIVE
    assert session.client.card_retransmits >= 1 and len(drops.dropped) == 1
    check(s)


def test_fired_orders_behind_a_loss_are_all_taken_in_order() -> None:
    s = script()
    session = s.sessions[0]
    s.lose(lost_once(Direction.FROM_CARD, enter_order_of(fired(2))))
    tokens = [s.fire_now(0) for _ in range(4)]
    s.answered(session, *tokens)
    assert [r.text("order_token") for r in session.replies] == tokens
    assert s.lab.stack.stats.out_of_order >= 1, "the peer dropped what came behind the loss"
    check(s)


def test_a_host_order_lost_after_it_committed_is_resent_from_the_ring() -> None:
    s = script()
    session = s.sessions[0]
    s.lose(lost_once(Direction.FROM_CARD, enter_order_of(host())))
    s.answered(session, s.enter(0))
    assert session.orders[host()].status is OrderStatus.LIVE
    assert session.client.card_retransmits == 1 and session.client.cut_resends == 0
    assert [f.hot for f in s.ring if f.flow == 0] == [False], "kept once"
    check(s)


def test_a_lost_heartbeat_is_resent_and_the_session_stays() -> None:
    s = script()
    drops = s.lose(lost_once(Direction.FROM_CARD, HEARTBEAT))
    run_for(s, 3.0)
    session = s.sessions[0]
    assert len(drops.dropped) == 1
    assert sum(x.client.card_retransmits for x in s.sessions) == 1
    assert session.state is SessionState.OPEN and not session.server_silent
    check(s)


def test_a_host_order_cut_on_the_line_is_sent_again_through_the_stamp() -> None:
    s = script()
    session = s.sessions[0]
    cut(s, host())
    lost, later = s.enter(0), s.enter(0, 101)
    s.answered(session, lost, later)
    assert session.orders[lost].status is OrderStatus.LIVE
    assert [r.text("order_token") for r in session.replies] == [later, lost]
    assert session.client.cut_resends == 1 and s.lab.nic.counters(0).preemptions == 1
    assert session.client.card_retransmits == 0
    check(s, cuts=1)


def test_a_cut_order_with_nothing_behind_it_is_found_after_the_settle_time() -> None:
    s = script()
    session = s.sessions[0]
    cut(s, host())
    start = s.lab.t
    s.answered(session, s.enter(0))
    assert (s.lab.t - start) / 1e9 >= SETTLE_S
    assert session.orders[host()].status is OrderStatus.LIVE and session.client.cut_resends == 1
    assert s.lab.nic.counters(0).preemptions == 1
    check(s, cuts=1)


def test_an_order_cut_every_time_is_unsent_and_the_session_goes_on() -> None:
    s = script()
    session = s.sessions[0]
    cut(s, host(), times=1000)
    token = s.enter(0)
    s.answered(session, token)
    assert session.orders[token].status is OrderStatus.UNSENT
    assert session.client.cut_resends == CUT_TRIES
    assert s.lab.nic.counters(0).preemptions == CUT_TRIES + 1
    after = s.enter(0, 101)
    s.answered(session, after)
    assert session.orders[after].status is OrderStatus.LIVE and session.state is SessionState.OPEN
    assert [o.token for o in session.live()] == [after]
    check(s, cuts=CUT_TRIES + 1)


def test_a_cancel_is_sent_again_behind_the_cut_order_it_was_for() -> None:
    s = script()
    session = s.sessions[0]
    cut(s, host())
    token = s.enter(0)
    session.cancel(token)
    s.wait(lambda: session.orders[token].status is OrderStatus.DONE, "the cancel")
    assert session.orders[token].cancel_reason == CancelReason.USER
    kinds = [p[3:4] for p in packets(bytes(s.taken[0]))]
    assert kinds == [b"X", b"O", b"X"], "the first Cancel found no order"
    check(s, cuts=1)


def test_a_lost_reply_is_resent_by_the_exchange_and_taken_once() -> None:
    s = script()
    session = s.sessions[0]
    drops = s.lose(lost_once(Direction.TO_CARD, fired(1).encode()))
    s.answered(session, s.fire_now(0))
    assert len(drops.dropped) == 1 and s.lab.stack.stats.retransmits >= 1
    assert [r.name for r in session.replies] == ["order_accepted"]
    assert s.lab.nic.flows().read(0, Field.ACK) == session.client.rcv_nxt
    check(s)


def test_a_lost_acknowledgement_is_answered_by_a_resend_the_exchange_drops() -> None:
    s = script()
    session = s.sessions[0]
    client, port = session.client, s.lab.profile.local_ports[0]
    before = s.lab.nic.flows().read(0, Field.SEQ)

    def covers(frame: bytes) -> bool:
        """Any acknowledgement of the order, until the host has resent it."""
        seg = parse_segment(frame)
        return seg.dst_port == port and seq_lt(before, seg.ack) and not client.card_retransmits

    s.lose(Drop(Direction.TO_CARD, lambda f: f[23:24] == b"\x06" and covers(f), times=1000))
    token = s.fire_now(0)
    s.answered(session, token)
    s.acknowledged()
    assert client.card_retransmits == 1 and s.lab.stack.stats.out_of_order >= 1
    assert list(session.orders) == [token]
    check(s)


def test_a_loss_outstanding_at_the_take_back_is_resent_by_the_host() -> None:
    s = script()
    session = s.sessions[0]
    client = session.client
    s.answered(session, s.fire_now(0))
    s.lose(lost_once(Direction.FROM_CARD, enter_order_of(fired(2))))
    lost = s.fire_now(0)
    session.take_back()
    assert not session.on_card and client.retransmits == 0 and session.next_token == 3
    s.answered(session, lost)
    assert client.retransmits >= 1 and client.card_retransmits == 0
    assert session.orders[lost].status is OrderStatus.LIVE
    session.hand_off(s.lab.nic.flows(), 0)
    s.answered(session, s.fire_now(0))
    check(s)


def fire_unread(s: RetxScript) -> str:
    """Flow 0 fires and the frame goes onto the cable, but its session does not poll."""
    token = token_text(s.sessions[0].client.card_token())
    s.t2t.fire(0)
    s.lab.step()
    return token


def overrun(s: RetxScript) -> None:
    """Flow 1 writes the ring over while flow 0's session does not read it."""
    other = s.sessions[1]
    for _ in range(4):
        for _ in range(RETX_SLOTS // 3):
            other.client.send_order(HEARTBEAT, with_token=False)
        other.poll()


def test_a_frame_overwritten_in_the_ring_is_harmless_once_acknowledged() -> None:
    s = script()
    session = s.sessions[0]
    token = fire_unread(s)
    overrun(s)
    kept = s.lab.nic.retx_frames()[1]
    assert not any(enter_order_of(token) in f.data for f in kept), "overwritten unread"
    s.answered(session, token)
    run_for(s, 0.2)  # well past the RTO
    assert session.client.card_retransmits == 0 and session.client.cut_resends == 0
    assert session.orders[token].status is OrderStatus.LIVE
    check(s, stream=False)  # the ring's overwritten frames are gone for this test too


def test_a_frame_overwritten_unacknowledged_ends_the_connection_and_a_login_replays() -> None:
    s = script()
    session = s.sessions[0]
    resting = s.enter(0)
    s.answered(session, resting)
    s.lose(lost_once(Direction.FROM_CARD, enter_order_of(fired(1))))
    lost = fire_unread(s)
    overrun(s)
    with pytest.raises(TcpError, match="no longer in the retransmit ring"):
        run_for(s, 0.5)
    session.take_back()
    log_in_again(session)
    s.wait(lambda: session.orders[resting].status is OrderStatus.DONE, "the replay")
    assert session.orders[resting].cancel_reason == CancelReason.SESSION_END
    assert lost not in s.lab.exchange.engine.tokens["CARD01"] and lost not in session.orders
    assert s.lab.exchange.stats.duplicate_tokens == 0 and s.lab.exchange.stats.malformed == 0


def log_in_again(session: OrderSession) -> None:
    """On a new connection from the same port."""
    old = session.client
    client = TcpClient(
        old.nic, old.port, old.local, old.remote_ip, old.remote_port, old.now, old.rto
    )
    session.login(client=client)


def enter_unread(s: RetxScript) -> str:
    """A host order on flow 0 that goes onto the cable while its session does not poll."""
    token = s.enter(0)
    s.lab.step()
    return token


@pytest.mark.parametrize("followed", [False, True], ids=["nothing after it", "a later order"])
def test_an_overwritten_host_order_that_fills_the_hole_is_not_sent_again(followed: bool) -> None:
    s = script()
    session = s.sessions[0]
    tokens = [enter_unread(s)]
    overrun(s)
    if followed:
        tokens.append(s.enter(0, 101))
    s.answered(session, *tokens)
    run_for(s, 0.2)
    assert session.client.cut_resends == 0 and session.client.card_retransmits == 0
    assert all(session.orders[t].status is OrderStatus.LIVE for t in tokens)
    check(s, stream=False)


@pytest.mark.parametrize("fired_too", [False, True], ids=["another order", "a fired order"])
def test_a_cut_order_beside_an_overwritten_one_ends_the_connection(fired_too: bool) -> None:
    s = script()
    session = s.sessions[0]
    cut(s, host())
    lost = enter_unread(s)
    other = fire_unread(s) if fired_too else enter_unread(s)
    overrun(s)
    with pytest.raises(TcpError, match="which host frames went out is unknown"):
        s.step()
    with pytest.raises(TcpError, match="unknown"):
        session.take_back()
    assert not session.on_card and session.next_token == (2 if fired_too else 1)
    log_in_again(session)
    s.wait(lambda: other in session.orders, "the replay")
    s.wait(lambda: session.orders[other].status is OrderStatus.DONE, "the replay")
    assert session.orders[other].cancel_reason == CancelReason.SESSION_END
    assert session.orders[other].by_trigger == fired_too, "the hand-off's tokens were closed"
    assert lost not in s.lab.exchange.engine.tokens["CARD01"]
    assert session.orders[lost].status is OrderStatus.SENT, "no reply can come for it"
    assert session.client.cut_resends == 0 and s.lab.exchange.stats.duplicate_tokens == 0


def test_after_a_card_reset_every_token_the_card_could_have_used_is_passed() -> None:
    s = script()
    session = s.sessions[0]
    s.answered(session, s.fire_now(0))
    s.lab.card.flow_table = MockFlowTable(2)
    with pytest.raises(TcpError, match="reset"):
        s.step()
    with pytest.raises(TcpError, match="reset"):
        session.take_back()
    assert not session.on_card and session.next_token == session.token_base + HOST_TOKENS
    assert session.state is SessionState.CLOSED and session.client.state is State.LOST
    with pytest.raises(SessionError, match="closed"):
        s.enter(0)
    with pytest.raises(SessionError, match="new client"):
        session.login()
    before, beats = len(s.lab.captured), session.heartbeats_sent
    for _ in range(1500):  # past a heartbeat's time, with the exchange still talking
        s.lab.step()
        session.poll()
    port = s.lab.profile.local_ports[0]
    sent = [c for c in s.lab.captured[before:] if c.direction is Direction.FROM_CARD]
    assert not [c for c in sent if c.frame[34:36] == port.to_bytes(2, "big")]
    assert session.heartbeats_sent == beats
    del s.sessions[1]  # its flow went with the reset too
    s.ring_at = 0  # and the ring's count, which this test's own record follows
    log_in_again(session)
    with pytest.raises(SessionError, match="used up"):
        session.hand_off(s.lab.nic.flows(), 0)
    tokens = [s.enter(0), s.enter(0, 101)]
    s.answered(session, *tokens)
    assert tokens == [host(0), host(1)]
    assert all(session.orders[t].status is OrderStatus.LIVE for t in tokens)
    assert s.lab.exchange.stats.duplicate_tokens == 0


def test_every_order_is_answered_once_through_random_loss() -> None:
    s = script()
    session = s.sessions[0]
    drops = s.lose(rate=0.1)
    s.lab.cable.drop = lambda way, f: f[23:24] == b"\x06" and drops(way, f)  # not the feed
    tokens = []
    for i in range(20):
        tokens.append(s.fire_now(0))
        if i % 2:
            tokens.append(s.enter(0, 101 + i))
        run_for(s, 1.0)
    s.answered(session, *tokens)
    assert len(tokens) == 30 == len(session.orders) and len(drops.dropped) > 10
    assert all(o.status is OrderStatus.LIVE for o in session.orders.values())
    assert session.heartbeats_sent + s.sessions[1].heartbeats_sent > 0
    assert session.client.card_retransmits > 0 and session.state is SessionState.OPEN
    check(s)
