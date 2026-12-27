"""Tests of the port cable: the card's port 1 as the far end's network card."""

from __future__ import annotations

from sw.apps.t2tsession.session import OrderSession, SessionState
from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.pktio.cable import Captured, Direction
from sw.pktio.port_cable import PortCable
from tools.mock_titan.engine import InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange
from tools.mock_titan.lab import Lab


class Far:
    """A far end that records what it gets and answers with what it is given."""

    def __init__(self) -> None:
        self.got: list[bytes] = []
        self.out: list[bytes] = []

    def receive(self, frame: bytes) -> None:
        self.got.append(frame)

    def take_frames(self) -> list[bytes]:
        out, self.out = self.out, []
        return out


def cabled() -> tuple[MockNic, Nic]:
    card = MockNic(flows=2)
    card.cable = {0: 1, 1: 0}
    return card, Nic(card)


def frame(n: int, size: int = 80) -> bytes:
    return bytes(6) + bytes([2, 0, 0, 0, 0, n]) + b"\x88\xb5" + bytes(size - 14)


def test_frames_cross_both_ways_and_poisoned_ones_are_dropped() -> None:
    _, nic = cabled()
    far, seen = Far(), list[Captured]()
    cable = PortCable(nic, 1, far, lambda: 5, [seen.append])
    nic.send(0, [frame(1)])
    nic.send(0, [frame(2)], poison=True)
    far.out = [frame(3, size=20)]  # short: padded as a MAC pads it
    assert cable.pump() == 3
    assert far.got == [frame(1)] and cable.stats.rx_crc_errors == 1
    (back,) = nic.receive(0)
    assert back.data == frame(3, size=20).ljust(60, b"\0")
    assert [(c.direction, c.bad_fcs) for c in seen] == [
        (Direction.FROM_CARD, False), (Direction.FROM_CARD, True), (Direction.TO_CARD, False),
    ]  # fmt: skip
    assert (cable.stats.from_card, cable.stats.to_card) == (1, 1)


def test_frames_the_port_cannot_take_yet_wait_in_order() -> None:
    card, nic = cabled()
    card.hold_tx[1] = True  # the port sends nothing, so its ring fills
    far = Far()
    cable = PortCable(nic, 1, far, lambda: 0)
    want = [frame(n) for n in range(nic.tx_free(1) + 5)]
    far.out = list(want)
    cable.pump()
    assert len(cable._queued) == 5
    card.release_tx(1)
    got = [f.data for f in nic.receive(0)]
    cable.pump()
    got += [f.data for f in nic.receive(0)]
    assert got == [f.ljust(60, b"\0") for f in want] and cable.stats.to_card == len(want)


def test_a_session_logs_in_through_the_cards_second_port() -> None:
    card, nic = cabled()
    exchange = Exchange([InstrumentSpec(7, "SIMA", partition=0)], [Account("CARD01", "pw", 0)])
    lab = Lab(
        exchange, nic=nic, cable=lambda stack, now, sinks: PortCable(nic, 1, stack, now, sinks)
    )
    p = lab.profile
    client = TcpClient(
        lab.nic, 0, Endpoint(p.card_mac, p.card_ip, p.local_ports[0]), p.exchange_ip,
        p.session_ports[0], now=lab.now, rto=0.05,
    )  # fmt: skip
    session = OrderSession(client, "CARD01", "pw", lab.now)
    session.login()
    assert session.state is SessionState.OPEN
    assert not hasattr(lab, "card")  # the lab used the card it was given
    assert len(lab.captured) > 2 and not any(card.wire)  # all through the cable


def test_the_drop_hook_loses_frames_both_ways() -> None:
    _, nic = cabled()
    far, seen = Far(), list[Captured]()
    lost = {frame(1), frame(3)}
    cable = PortCable(nic, 1, far, lambda: 0, [seen.append], drop=lambda _, data: data in lost)
    nic.send(0, [frame(1), frame(2)])
    far.out = [frame(3), frame(4)]
    cable.pump()
    assert far.got == [frame(2)] and [f.data for f in nic.receive(0)] == [frame(4)]
    assert (cable.stats.from_card, cable.stats.to_card, cable.stats.dropped) == (1, 1, 2)
    assert [(c.frame, c.dropped) for c in seen] == [
        (frame(1), True), (frame(2), False), (frame(3), True), (frame(4), False),
    ]  # fmt: skip
