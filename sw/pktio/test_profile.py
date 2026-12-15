"""Tests of the lab profile on the mock card: the feed, the order sessions and ARP share port 0, and
each reaches the right place."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from sw.book.market import MarketBook
from sw.flow.packet import ACK, ARP_REQUEST, PSH, Arp, Segment, build_arp, build_segment
from sw.hal.match import Entry, Fields, Key
from sw.hal.mock_nic import MockNic
from sw.hal.nic import SLOTS, Nic
from sw.pktio.feed import FeedCopy, book_from_frames, market_state
from sw.pktio.port import FramePort
from sw.pktio.profile import Profile, ProfileError, apply_port_roles
from tools.synth_titan_feed.feed import Config, build, records

PROFILE = Profile()
EXCHANGE_MAC = bytes.fromhex("b49691000001")


def segment(rng: random.Random, partition: int) -> bytes:
    """A segment of an order session, from the exchange to the card."""
    return build_segment(
        Segment(
            EXCHANGE_MAC,
            PROFILE.card_mac,
            PROFILE.exchange_ip,
            PROFILE.card_ip,
            PROFILE.session_ports[partition],
            PROFILE.local_ports[partition],
            rng.getrandbits(32),
            rng.getrandbits(32),
            PSH | ACK,
            rng.randbytes(rng.randrange(1, 60)),
        )
    )


def arp() -> bytes:
    return build_arp(Arp(ARP_REQUEST, EXCHANGE_MAC, PROFILE.exchange_ip, bytes(6), PROFILE.card_ip))


def feed_frames(events: int = 600) -> list[bytes]:
    config = Config(
        seed=9, events=events, group=PROFILE.feed_group, port=PROFILE.feed_udp_port, heartbeats=2
    )
    return [r.frame for r in records(build(config), config)]


def test_feed_sessions_and_arp_share_port_0() -> None:
    card = MockNic()
    nic = Nic(card)
    nic.set_match(0, 3, Entry(Key(Fields(), Fields()), sinks=0, mirror=False))  # left over
    apply_port_roles(nic, PROFILE)
    port = FramePort(nic, PROFILE.feed_port)
    copy = FeedCopy(MarketBook(), PROFILE.feed_group, PROFILE.feed_udp_port)
    rng = random.Random(4)
    feed = feed_frames()
    others: list[bytes] = []
    host: list[bytes] = []
    for frame in feed:
        if rng.random() < 0.3:
            other = segment(rng, rng.randrange(PROFILE.partitions)) if rng.random() < 0.8 else arp()
            card.arrive(0, other)
            others.append(other)
        card.arrive(0, frame)
        if rng.random() < 0.1:
            got = port.receive()
            host += [f.data for f in got]
            for f in got:
                copy.on_frame(f)
    got = port.receive()
    host += [f.data for f in got]
    for f in got:
        copy.on_frame(f)

    assert card.hot[0] == feed  # the hot path sees the feed, in order, and nothing else
    assert [f for f in host if f in others] == others  # every session frame and ARP, in order
    assert [f for f in host if f not in others] == feed  # and the mirror of the feed
    assert market_state(copy.book) == market_state(
        book_from_frames(feed, PROFILE.feed_group, PROFILE.feed_udp_port)
    )
    assert copy.stats.other == len(others)
    assert nic.counters(0).rx_drops == 0
    assert card.hot[1] == []


def test_a_host_that_falls_behind_sees_drops_counted() -> None:
    card = MockNic()
    nic = Nic(card)
    apply_port_roles(nic, PROFILE)
    rng = random.Random(1)
    feed = feed_frames(5000)[: SLOTS + 10]
    assert len(feed) == SLOTS + 10
    for frame in feed:
        card.arrive(0, frame)
    card.arrive(0, segment(rng, 0))
    assert nic.counters(0).rx_drops == 11  # the ring holds SLOTS; the segment was dropped too
    assert card.hot[0] == feed  # the hot path does not depend on the host keeping up
    assert len(FramePort(nic, 0).receive()) == SLOTS


def test_the_feed_can_arrive_on_port_1() -> None:
    card = MockNic()
    nic = Nic(card)
    nic.set_match(1, 2, Entry(Key(Fields(), Fields()), sinks=0, mirror=False))  # left over
    apply_port_roles(nic, Profile(feed_port=1))
    frame = feed_frames()[0]
    card.arrive(0, frame)
    card.arrive(1, frame)
    card.arrive(1, arp())
    assert card.hot == [[], [frame]]
    assert [f.data for f in FramePort(nic, 1).receive()] == [frame, arp()]


def test_profiles_round_trip_through_json(tmp_path: Path) -> None:
    path = tmp_path / "lab.json"
    want = Profile(
        card_ip="10.20.0.9", exchange_ip="10.20.0.1", session_ports=(5000,), local_ports=(41000,)
    )
    path.write_text(json.dumps(want.to_json()))
    assert Profile.load(path) == want
    assert Profile.from_json({}) == PROFILE


@pytest.mark.parametrize(
    "bad",
    [
        {"card_mac": "01:00:00:00:00:01"},
        {"exchange_ip": "10.11.0.1"},
        {"exchange_ip": "10.10.0.2"},
        {"feed_group": "10.10.0.255"},
        {"session_ports": [4000, 4000], "local_ports": [1, 2]},
        {"session_ports": [4000], "local_ports": [1, 2]},
        {"feed_udp_port": 0},
        {"feed_port": 2},
        {"exchange_ip": "10.10.0.255"},
        {"card_ip": "10.10.0.0", "exchange_ip": "10.10.0.1"},
        {"session_ports": [], "local_ports": []},
        {"session_ports": 4000},
        {"feed_udp_port": "31001"},
        {"card_ip": "nowhere"},
        {"card_mac": "zz:00:00:00:00:01"},
        {"order_port": 1},
        {"colour": "blue"},
    ],
)
def test_bad_profiles_are_refused(bad: dict[str, object]) -> None:
    with pytest.raises(ProfileError):
        Profile.from_json(bad)
