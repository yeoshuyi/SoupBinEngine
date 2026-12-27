"""Tests for CardSent alone: ring frames and ACKs in, frames to resend out."""

from __future__ import annotations

import pytest

from sw.flow.card_sent import CUT_TRIES, SETTLE_S, CardSent, HostFrame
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
    card.on_ring(n, ring(*range(n)), now)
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
    card.on_ring(3, [*ring(0), *ring(7, flow=0), *ring(1)], 0.0)
    assert card.since == 3
    assert card.due(5.0, 1.0) == [frame(1)]


def test_a_hole_is_harmless_once_acknowledged() -> None:
    card = CardSent(flow=1, since=0, end=START)
    card.on_ring(3, ring(1), 0.0)  # two frames were overwritten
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
    card.on_ring(6, ring(3, 4, 5), 0.3)
    assert [card.on_ack(seq(3), True, 0.4) for _ in range(3)] == [[], [], [frame(3)]]


def test_acks_repeated_with_nothing_outstanding_are_not_duplicates() -> None:
    card = sent(0)
    assert [card.on_ack(seq(0), True, 0.1) for _ in range(3)] == [[]] * 3
    card.on_ring(3, ring(0, 1, 2), 0.2)
    assert [card.on_ack(seq(0), True, 0.3) for _ in range(3)] == [[], [], [frame(0)]]


def body(k: int) -> bytes:
    """The payload of frame(k)."""
    return bytes([k]) * SIZE


def never(mark: int) -> bool:
    return False


def always(mark: int) -> bool:
    return True


def waiting(*ks: int) -> CardSent:
    """Host frames with the payloads of frame(k), queued in this order, marks from 1."""
    card = CardSent(flow=1, since=0, end=START)
    for mark, k in enumerate(ks, start=1):
        card.sent_host(body(k), False, mark)
    return card


def payloads(frames: list[HostFrame]) -> list[bytes]:
    return [f.payload for f in frames]


def shown(card: CardSent, *ks: int) -> None:
    """The ring shows frames with these payloads, one after the other in the stream."""
    frames = []
    for i, k in enumerate(ks):
        s = Segment(bytes(6), bytes(6), "10.0.0.1", "10.0.0.2", 1, 2, seq(i), 7, PSH | ACK, body(k))
        frames.append(RetxFrame(1, False, build_segment(s)))
    card.on_ring(len(frames), frames, 0.0)


def test_frames_queued_before_one_the_ring_shows_were_cut() -> None:
    card = waiting(0, 1, 2, 3)
    shown(card, 2)
    assert payloads(card.settle(0.0, lambda: 0.0, never)) == [body(0), body(1)]
    assert payloads(card.take_unshown()) == [body(3)]


def test_frames_that_read_the_same_are_matched_oldest_first() -> None:
    card = waiting(5, 1, 5)  # say a heartbeat, an order and a heartbeat
    shown(card, 5, 5)  # the order between them was cut
    assert payloads(card.settle(0.0, lambda: 0.0, never)) == [body(1)]
    assert card.take_unshown() == []


def test_a_frame_of_the_hot_path_matches_no_host_frame() -> None:
    card = waiting(0)
    card.on_ring(1, [RetxFrame(1, True, frame(0))], 0.0)
    assert payloads(card.take_unshown()) == [body(0)]


def test_the_token_the_card_wrote_is_left_out_of_the_match() -> None:
    card = CardSent(flow=1, since=0, end=START, token=slice(2, 5))
    card.sent_host(bytes([0, 0, 0, 0, 0]) + body(0)[5:], True, 1)
    shown(card, 0)
    assert card.take_unshown() == []


def test_a_taken_frame_still_missing_after_the_settle_time_was_cut() -> None:
    card = waiting(0, 1)
    assert card.settle(0.0, lambda: 0.0, lambda mark: mark <= 1) == [], "the second is still queued"
    assert card.settle(SETTLE_S / 2, lambda: SETTLE_S / 2, never) == []
    assert payloads(card.settle(SETTLE_S, lambda: SETTLE_S, never)) == [body(0)]
    assert card.settle(9.0, lambda: 9.0, never) == [], "queued for ever is not cut"
    card.settle(9.0, lambda: 9.0, always)
    assert card.settle(9.0, lambda: 9.0 + 2 * SETTLE_S, always) == [], "that read began too soon"
    assert payloads(card.settle(9.0 + 2 * SETTLE_S, lambda: 9.0 + 2 * SETTLE_S, always)) == [
        body(1)
    ]


def test_a_frame_cut_after_the_last_resend_is_abandoned() -> None:
    card = CardSent(flow=1, since=0, end=START)
    card.sent_host(body(0), False, 1, CUT_TRIES - 1)
    card.sent_host(body(1), False, 2, CUT_TRIES)
    card.sent_host(body(2), False, 3)
    shown(card, 2)
    assert payloads(card.settle(0.0, lambda: 0.0, never)) == [body(0)]
    assert card.abandoned == [body(1)]


def at(offset: int, payload: bytes, hot: bool = False) -> RetxFrame:
    """A ring frame starting `offset` bytes into the stream."""
    s = Segment(
        bytes(6), bytes(6), "10.0.0.1", "10.0.0.2", 1, 2,
        (START + offset) % SEQ_MOD, 7, PSH | ACK, payload,
    )  # fmt: skip
    return RetxFrame(1, hot, build_segment(s))


def holed(*payloads: bytes, card_next: int = 5) -> CardSent:
    """Host frames pending on a flow whose card has tokens: the next is 5, and a payload's first
    byte is the token of a frame of its own. `card_next` is what the flow's counter reads."""
    card = CardSent(
        flow=1, since=0, end=START, next_token=5,
        token_of=lambda p: p[0], card_counter=lambda: card_next,
    )  # fmt: skip
    for mark, payload in enumerate(payloads, start=1):
        card.sent_host(payload, False, mark)
    return card


A, B, C = b"a" * SIZE, b"b" * (SIZE + 1), b"c" * (SIZE + 2)
CARDS = bytes([5]) * SIZE  # a frame of the card's own, as long as A


def test_frames_that_fill_a_hole_exactly_went_out() -> None:
    card = holed(A, B, C)
    card.on_ring(3, [at(len(A) + len(B), C)], 0.0)
    assert card.settle(9.0, lambda: 9.0, always) == [] and card.take_unshown() == []


def test_frames_that_fill_a_hole_at_the_end_went_out() -> None:
    card = holed(A, B)
    card.on_ring(2, [], 0.0, sent_to=seq(0) + len(A) + len(B))
    assert card.take_unshown() == []


@pytest.mark.parametrize(
    "pending, hole",
    [((A, B), len(A)), ((A, B), len(B)), ((A, A), len(A)), ((A,), len(A) + 1), ((A,), 1)],
    ids=["the first or nothing", "the second", "either of two", "bytes over", "bytes short"],
)
@pytest.mark.parametrize("shown_after", [False, True])
def test_a_hole_the_pending_frames_do_not_fill_exactly_is_fatal(
    pending: tuple[bytes, ...], hole: int, shown_after: bool
) -> None:
    card = holed(*pending, *([C] if shown_after else []))
    frames = [at(hole, C)] if shown_after else []
    with pytest.raises(TcpError, match="unknown"):
        card.on_ring(1, frames, 0.0, sent_to=None if shown_after else seq(0) + hole)
    assert card.take_unshown() == [], "nothing may be sent again"
    with pytest.raises(TcpError, match="unknown"):
        card.on_ring(1, [], 1.0)


def test_two_frames_that_could_be_the_one_shown_leave_the_hole_in_doubt() -> None:
    card = holed(A, C, B, C)
    with pytest.raises(TcpError, match="unknown"):
        card.on_ring(1, [at(len(A), C)], 0.0)


@pytest.mark.parametrize(
    "frames, counter",
    [
        ([at(len(A), C)], 6),
        ([at(len(A), C), at(len(A) + len(C), bytes([6]) * SIZE, hot=True)], 7),
        ([at(len(A), bytes([6]) * SIZE, hot=True), at(len(A) + SIZE, C)], 7),
    ],
    ids=["the counter tells", "a later token tells", "an earlier token tells"],
)
def test_a_hole_that_may_hold_the_cards_own_frames_is_fatal(
    frames: list[RetxFrame], counter: int
) -> None:
    card = holed(A, C, card_next=counter)  # A may be cut, and the card's frame in the hole
    with pytest.raises(TcpError, match="unknown"):
        card.on_ring(2, frames, 0.0)


def test_a_card_frame_shown_in_turn_leaves_the_hole_to_the_host_frames() -> None:
    card = holed(A, C, card_next=6)
    card.on_ring(3, [at(len(A), CARDS, hot=True), at(len(A) + SIZE, C)], 0.0)
    assert card.take_unshown() == []


@pytest.mark.parametrize("pending", [(C,), ()], ids=["it is the one shown", "none pending"])
def test_a_hole_with_no_host_frame_to_account_for_is_harmless(pending: tuple[bytes, ...]) -> None:
    card = holed(*pending, card_next=9)  # whatever the card sent of its own
    card.on_ring(2, [at(SIZE, C)], 0.0)
    assert card.take_unshown() == []


def test_the_outstanding_frames_are_handed_over_once() -> None:
    card = sent(2, now=3.0)
    assert card.take_unacked() == [(frame(0), 3.0), (frame(1), 3.0)]
    assert card.take_unacked() == [] and card.due(99.0, 1.0) == []


def test_a_damaged_ring_ends_the_resending_of_host_frames() -> None:
    card = waiting(0)
    card.settle(0.0, lambda: 0.0, always)
    good = [RetxFrame(1, False, frame(0)), RetxFrame(1, False, frame(1)[:-1])]
    with pytest.raises(TcpError, match="damaged"):
        card.on_ring(2, good, 0.0)  # the host frame is in this batch: it did go out
    assert card.settle(9.0, lambda: 9.0, always) == []
    with pytest.raises(TcpError, match="damaged"):
        card.on_ring(2, [], 9.0)
