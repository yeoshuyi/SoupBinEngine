"""Tests for CardSent alone: ring frames and ACKs in, frames to resend out."""

from __future__ import annotations

import pytest

from sw.flow.card_sent import CardSent
from sw.flow.packet import ACK, PSH, SEQ_MOD, Segment, TcpError, build_segment
from sw.hal.flows import RetxFrame

START = SEQ_MOD - 25  # the third frame's SEQ is past the wrap
SIZE = 10


def seq(k: int) -> int:
    """The SEQ of the k-th frame of the stream, or the end of the one before it."""
    return (START + k * SIZE) % SEQ_MOD


def frame(k: int) -> bytes:
    s = Segment(
        bytes(6), bytes(6), "10.0.0.1", "10.0.0.2", 1, 2, seq(k), 7, PSH | ACK, bytes([k]) * SIZE
    )
    return build_segment(s)


def ring(*ks: int, flow: int = 1) -> list[RetxFrame]:
    return [RetxFrame(flow, False, frame(k)) for k in ks]


def sent(n: int, now: float = 0.0) -> CardSent:
    card = CardSent(flow=1, since=0, end=START)
    assert not card.on_ring(n, ring(*range(n)), now)
    return card


def test_everything_outstanding_is_resent_once_the_oldest_waited_the_rto() -> None:
    card = sent(3)
    assert card.due(0.9, 1.0) == []
    assert card.due(1.0, 1.0) == [frame(0), frame(1), frame(2)]
    assert card.due(1.5, 1.0) == [], "the timer starts again"
    assert card.on_ack(seq(2), True, 1.6) == [], "a timeout already sent the rest"
    assert card.due(2.0, 1.0) == [frame(2)]
    card.on_ack(seq(3), True, 2.1)
    assert card.due(9.0, 1.0) == []


def test_the_third_duplicate_ack_resends_the_oldest_and_partial_acks_the_next() -> None:
    card = sent(4)
    assert [card.on_ack(seq(0), True, 0.1) for _ in range(2)] == [[], []]
    assert card.on_ack(seq(0), True, 0.1) == [frame(0)]
    assert [card.on_ack(seq(0), True, 0.1) for _ in range(5)] == [[]] * 5, "once per loss"
    assert card.on_ack(seq(1), True, 0.2) == [frame(1)], "partial: the next is lost too"
    assert card.on_ack(seq(2), False, 0.3) == [frame(2)]
    assert card.on_ack(seq(4), True, 0.4) == [], "recovered"


def test_data_segments_and_old_acks_are_not_duplicates() -> None:
    card = sent(2)
    card.on_ack(seq(1), True, 0.1)
    for _ in range(5):
        assert card.on_ack(seq(1), False, 0.1) == []
        assert card.on_ack(seq(0), True, 0.1) == []


def test_duplicate_acks_after_a_timeout_do_not_resend_again() -> None:
    card = sent(3)
    assert len(card.due(1.0, 1.0)) == 3
    assert [card.on_ack(seq(0), True, 1.1) for _ in range(4)] == [[]] * 4


def test_other_flows_are_ignored_and_frames_already_acknowledged_are_not_kept() -> None:
    card = CardSent(flow=1, since=0, end=START)
    card.on_ack(seq(1), True, 0.0)  # the peer is ahead of what the host has read
    assert not card.on_ring(3, [*ring(0), *ring(7, flow=0), *ring(1)], 0.0)
    assert card.since == 3
    assert card.due(5.0, 1.0) == [frame(1)]


def test_a_hole_is_harmless_once_acknowledged() -> None:
    card = CardSent(flow=1, since=0, end=START)
    assert card.on_ring(3, ring(1), 0.0), "two frames were overwritten"
    card.check_holes(seq(0), 0.5, 1.0)
    card.check_holes(seq(1), 2.0, 1.0)
    card.check_holes(seq(0), 9.0, 1.0)  # forgotten


@pytest.mark.parametrize("by_seq", [False, True])
def test_an_unacknowledged_hole_is_fatal_after_the_rto(by_seq: bool) -> None:
    card = CardSent(flow=1, since=0, end=START)
    if by_seq:
        card.reach(seq(1), 0.0)  # nothing after it in the ring: the card's SEQ says so
    else:
        card.on_ring(2, ring(1), 0.0)
    card.check_holes(seq(0), 0.9, 1.0)
    with pytest.raises(TcpError, match="no longer in the retransmit ring"):
        card.check_holes(seq(0), 1.0, 1.0)


def test_a_damaged_ring_frame_is_an_error() -> None:
    card = CardSent(flow=1, since=0, end=START)
    with pytest.raises(TcpError, match="damaged"):
        card.on_ring(1, [RetxFrame(1, False, frame(0)[:-1])], 0.0)


def test_a_second_loss_after_a_recovery_is_resent_on_its_own_third_duplicate() -> None:
    card = sent(3)
    assert [card.on_ack(seq(0), True, 0.1) for _ in range(3)][-1] == [frame(0)]
    assert card.on_ack(seq(3), True, 0.2) == [], "recovered"
    assert not card.on_ring(6, ring(3, 4, 5), 0.3)
    assert [card.on_ack(seq(3), True, 0.4) for _ in range(3)] == [[], [], [frame(3)]]


def test_acks_repeated_with_nothing_outstanding_are_not_duplicates() -> None:
    card = sent(0)
    assert [card.on_ack(seq(0), True, 0.1) for _ in range(3)] == [[]] * 3
    assert not card.on_ring(3, ring(0, 1, 2), 0.2)
    assert [card.on_ack(seq(0), True, 0.3) for _ in range(3)] == [[], [], [frame(0)]]
