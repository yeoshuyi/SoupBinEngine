"""`DaemonVenue` against the exchange daemon on loopback, with no privileges: a datagram socket
pair stands in for the TAP, so frames keep their edges as on a TAP. The namespace run with a
real TAP is `tools/mock_titan/test_netns.py`."""

from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from sw.apps.console.venue import DaemonVenue, HwVenue
from sw.book.market import MarketBook
from sw.hal.mock_nic import MockNic, SentFrame
from sw.hal.nic import Nic
from sw.pktio.profile import Profile
from tools.mock_titan import control
from tools.mock_titan.test_kernel import Daemon

PROFILE = Profile()


@pytest.fixture
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Daemon, socket.socket]]:
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    ours.setblocking(False)  # as open_tap opens a TAP
    monkeypatch.setattr(control, "open_tap", lambda _name: os.dup(ours.fileno()))
    d = Daemon(tmp_path, tap="lo")
    yield d, theirs
    d.stop()
    ours.close()
    theirs.close()


def test_the_venue_reads_the_daemon_and_drives_it(pair: tuple[Daemon, socket.socket]) -> None:
    daemon, kernel = pair
    venue = DaemonVenue(daemon.path, PROFILE, MockNic(flows=2), depth=3)
    try:
        assert {b.name for b in venue.bots()} == {"MM", "TAKER", "NOISE", "SELLER"}
        venue.enter(7, "S", 2, 1005, 0)
        venue.enter(7, "B", 1, 1005, 0)
        venue.poll()
        fills = venue.step()
        assert sorted((f.side, f.quantity, f.price) for f in fills) == [("B", 1, 1005),
                                                                        ("S", 1, 1005)]  # fmt: skip
        assert venue.step() == []  # each fill once
        assert venue.depth(7, "S") == [(1005, 1, 1)] and venue.book_depth == 3
        assert venue.stats()["fills_lost"] == 0
        frame = bytes(range(60))  # the card's frame comes out of the TAP, at the kernel
        venue.card.wire[0].append(SentFrame(frame, poison=False))
        venue.step()
        assert kernel.recv(100) == frame
        kernel.send(b"\x01" * 70)  # and the kernel's goes into the card's port
        venue.step()
        assert venue.cable.stats.to_card == 1

        market = MarketBook()
        for packet in venue.replay():  # the feed from its first message, in pieces
            market.on_packet(packet)
        assert set(market.instruments) == {7, 9}
        assert market.book(7).depth("S")[0].price == 1005
        state = venue.set_bot("NOISE", True, 40.0)
        assert (state.enabled, state.rate_hz) == (True, 40.0)
    finally:
        venue.close()


def test_a_second_venue_is_refused_while_the_first_holds_the_tap(
    pair: tuple[Daemon, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon, _ = pair
    first = DaemonVenue(daemon.path, PROFILE, MockNic(flows=2), depth=3)
    calls = 0

    def busy(_name: str) -> int:  # as the kernel answers a second open of an attached TAP
        nonlocal calls
        calls += 1
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(control, "open_tap", busy)
    with pytest.raises(control.ControlError, match="busy"):
        DaemonVenue(daemon.path, PROFILE, MockNic(flows=2), depth=3)
    assert calls == 1
    first.close()


def test_a_late_venue_starts_from_the_daemon_now(pair: tuple[Daemon, socket.socket]) -> None:
    daemon, _ = pair
    early = DaemonVenue(daemon.path, PROFILE, MockNic(flows=2), depth=3)
    early.enter(7, "S", 1, 1005, 0)
    early.enter(7, "B", 1, 1005, 0)  # a trade of an earlier run
    early.close()
    early.close()  # again: nothing, and no other descriptor closed
    late = DaemonVenue(daemon.path, PROFILE, MockNic(flows=2), depth=3)
    try:
        late.poll()
        assert late.step() == [] and late.stats()["fills_lost"] == 0
        late.enter(7, "S", 1, 1006, 0)
        late.enter(7, "B", 1, 1006, 0)
        late.poll()
        assert [f.price for f in late.step()] == [1006, 1006]  # only its own time's
    finally:
        late.close()


def test_a_venue_that_fails_to_start_lets_go_of_the_tap(
    pair: tuple[Daemon, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon, _ = pair
    taken: list[int] = []
    take = control.ControlClient.take_tap

    def spy(self: control.ControlClient) -> int:
        taken.append(take(self))
        return taken[-1]

    def no_poll(self: control.ControlServer, *args: object) -> None:
        raise control.ControlError("not now")

    monkeypatch.setattr(control.ControlClient, "take_tap", spy)
    monkeypatch.setattr(control.ControlServer, "poll", no_poll)
    with pytest.raises(control.ControlError, match="not now"):
        DaemonVenue(daemon.path, PROFILE, MockNic(flows=2), depth=3)
    with pytest.raises(OSError):
        os.fstat(taken[0])  # closed


def test_the_hw_venue_reads_the_daemon_with_nothing_cabled(tmp_path: Path) -> None:
    daemon = Daemon(tmp_path)
    venue = HwVenue(daemon.path, PROFILE, Nic(MockNic(flows=2)), depth=3)
    try:
        assert venue.card is None and venue.cable is None and venue.modelled is False
        assert {b.name for b in venue.bots()} == {"MM", "TAKER", "NOISE", "SELLER"}
        venue.enter(7, "S", 2, 1005, 0)
        venue.enter(7, "B", 1, 1005, 0)
        venue.poll()
        fills = venue.step()
        assert sorted((f.side, f.quantity, f.price) for f in fills) == [("B", 1, 1005),
                                                                        ("S", 1, 1005)]  # fmt: skip
        assert venue.step() == [] and venue.captured == [] and venue.take_wire() == []
        assert venue.depth(7, "S") == [(1005, 1, 1)] and venue.book_depth == 3
        assert venue.stats()["fills_lost"] == 0
        market = MarketBook()
        for packet in venue.replay():
            market.on_packet(packet)
        assert market.book(7).depth("S")[0].price == 1005
        assert venue.set_bot("NOISE", True, 40.0).rate_hz == 40.0
        assert venue.partner_rx_crc_errors()[0] is None  # no capture: no interface to read
    finally:
        venue.close()
        daemon.stop()


def test_the_hw_venue_drops_the_frames_the_card_held_before_the_replay(tmp_path: Path) -> None:
    """The card's ring fills while no console reads it: frames older than the replay would come
    before the live feed with a gap between, which disarms the rules."""
    daemon = Daemon(tmp_path)
    card = MockNic(flows=2)
    venue = HwVenue(daemon.path, PROFILE, Nic(card), depth=3)
    try:
        stale = bytes(64)
        for _ in range(3):
            card.arrive(0, stale)
        assert venue.nic.rx_waiting(0) == 3
        list(venue.replay())
        assert venue.nic.rx_waiting(0) == 0
        card.arrive(0, stale)  # what comes after the replay is the live feed: kept
        assert len(venue.nic.receive(0)) == 1
    finally:
        venue.close()
        daemon.stop()


def test_the_hw_venue_reports_the_partner_figure_the_daemon_gives(tmp_path: Path) -> None:
    daemon = Daemon(tmp_path)
    venue = HwVenue(daemon.path, PROFILE, Nic(MockNic(flows=2)), depth=3)
    try:
        venue._last = {**venue._last, "iface": {"name": "ens16f0", "rx_crc_errors": 4}}
        assert venue.partner_rx_crc_errors() == (4, "ens16f0 statistics")
    finally:
        venue.close()
        daemon.stop()


def test_the_daemon_venue_reports_the_cable_models_crc_errors(
    pair: tuple[Daemon, socket.socket],
) -> None:
    daemon, _ = pair
    venue = DaemonVenue(daemon.path, PROFILE, MockNic(flows=2), depth=3)
    try:
        venue.cable.stats.rx_crc_errors = 2
        assert venue.partner_rx_crc_errors() == (2, "the cable model")
    finally:
        venue.close()


def test_closing_the_hw_venue_lets_go_of_the_card(tmp_path: Path) -> None:
    """The bus holds the card's vfio group, which the kernel lets one process open at a time:
    a restart's new venue could not open it otherwise."""
    daemon = Daemon(tmp_path)
    bus = MockNic(flows=2)
    closed: list[bool] = []
    bus.close = lambda: closed.append(True)  # type: ignore[attr-defined]
    venue = HwVenue(daemon.path, PROFILE, Nic(bus), depth=3)
    venue.close()
    daemon.stop()
    assert closed == [True]


def test_a_hw_venue_that_cannot_start_lets_go_of_the_card(tmp_path: Path) -> None:
    bus = MockNic(flows=2)
    closed: list[bool] = []
    bus.close = lambda: closed.append(True)  # type: ignore[attr-defined]
    with pytest.raises(OSError):
        HwVenue(str(tmp_path / "no-daemon.sock"), PROFILE, Nic(bus), depth=3)
    assert closed == [True]


def test_the_hw_venue_does_not_sleep_while_frames_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step sleeps only with the card's ring empty: a waiting feed frame is read at once."""
    daemon = Daemon(tmp_path)
    venue = HwVenue(daemon.path, PROFILE, Nic(MockNic(flows=2)), depth=3)
    slept: list[float] = []
    monkeypatch.setattr("sw.apps.console.venue.time.sleep", slept.append)
    try:
        venue._next_poll = venue._t + 10**12  # no poll due
        monkeypatch.setattr(venue.nic, "rx_waiting", lambda port: 1)
        venue.step()
        assert slept == []
        monkeypatch.setattr(venue.nic, "rx_waiting", lambda port: 0)
        venue.step()
        assert slept == [0.001]
    finally:
        venue.close()
        daemon.stop()
