"""Tests of the loss rules and their match helpers."""

from __future__ import annotations

import random
from dataclasses import replace

from sw.flow.packet import ACK, PSH, SYN, Segment, build_segment
from sw.pktio.cable import Direction
from sw.pktio.loss import Drop, Drops, nth_data_segment, pure_ack, tcp_payload_has, tcp_seq

OUT, BACK = Direction.FROM_CARD, Direction.TO_CARD
BASE = Segment(
    bytes(6), bytes(6), "10.0.0.1", "10.9.0.1", 40000, 9000, 100, 500, PSH | ACK, b"token-1"
)


def segment(seq: int = 100, payload: bytes = b"token-1", flags: int = PSH | ACK) -> bytes:
    return build_segment(replace(BASE, seq=seq, payload=payload, flags=flags))


def reply(seq: int, payload: bytes) -> bytes:
    s = replace(BASE, src_ip=BASE.dst_ip, dst_ip=BASE.src_ip, src_port=9000, dst_port=40000)
    return build_segment(replace(s, seq=seq, payload=payload))


ARP = bytes(12) + b"\x08\x06" + bytes(46)


def test_a_rule_drops_the_first_matches_of_its_direction() -> None:
    rule = Drop(OUT, tcp_payload_has(b"token-1"), times=2)
    drops = Drops([rule])
    frame = segment()
    assert not drops(BACK, frame)
    assert not drops(OUT, segment(payload=b"token-2"))
    assert [drops(OUT, frame) for _ in range(3)] == [True, True, False]
    assert rule.count == 2 and drops.dropped == [(OUT, frame), (OUT, frame)]


def test_one_frame_uses_up_only_one_rule() -> None:
    first, second = Drop(OUT, tcp_seq(100)), Drop(OUT, tcp_payload_has(b"token"))
    drops = Drops([first, second])
    assert drops(OUT, segment()) and (first.count, second.count) == (1, 0)
    assert drops(OUT, segment()) and (first.count, second.count) == (1, 1)
    assert not drops(OUT, segment())


def test_tcp_seq_leaves_the_pure_acks_at_the_same_number() -> None:
    match = tcp_seq(100)
    assert not match(segment(payload=b"", flags=ACK))
    assert match(segment()) and match(segment(payload=b"", flags=SYN))
    assert not match(segment(seq=101))


def test_pure_ack_matches_the_ack_number_of_an_empty_segment() -> None:
    match = pure_ack(500)
    assert match(segment(payload=b"", flags=ACK))
    assert not match(segment())
    assert not match(segment(payload=b"", flags=SYN | ACK))
    assert not pure_ack(501)(segment(payload=b"", flags=ACK))


def test_nth_data_segment_counts_each_connections_data_once() -> None:
    drops = Drops([Drop(OUT, nth_data_segment(2, 40000), times=2)])
    other = build_segment(replace(BASE, src_port=40001, dst_port=9001, seq=7))
    assert not drops(OUT, segment(100, b"", ACK)), "a pure ACK is not data"
    assert not drops(OUT, other) and not drops(OUT, segment(100))
    assert not drops(OUT, segment(100)), "a resend of the first is still the first"
    assert drops(OUT, segment(107)) and drops(OUT, segment(107))
    assert not drops(OUT, segment(107)) and not drops(OUT, segment(114))


def test_nth_data_segment_matches_the_port_at_either_end() -> None:
    match = nth_data_segment(1, 40000)
    assert match(reply(900, b"accepted")) and not match(reply(908, b"executed"))


def test_frames_that_are_not_tcp_never_match() -> None:
    for match in (tcp_payload_has(b""), tcp_seq(0), pure_ack(0), nth_data_segment(1, 0)):
        assert not match(ARP)


def test_random_loss_repeats_with_its_seed() -> None:
    frames = [segment(seq) for seq in range(100, 300)]

    def lost(drops: Drops) -> list[bool]:
        return [drops(OUT, f) for f in frames]

    seeded = lost(Drops([], rate=0.1, rng=random.Random(3)))
    assert seeded == lost(Drops([], rate=0.1, rng=random.Random(3)))
    assert 5 < sum(seeded) < 45
    assert lost(Drops([], rate=0.1)) == lost(Drops([], rate=0.1))
    assert not any(lost(Drops([])))
