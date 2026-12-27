"""Tests for several clients sharing one NIC port."""

from __future__ import annotations

from sw.flow.port_share import PortShare, route
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic, RxFrame


def rx(ethertype: int, dst_port: int) -> RxFrame:
    data = bytearray(60)
    data[12:14] = ethertype.to_bytes(2, "big")
    data[36:38] = dst_port.to_bytes(2, "big")
    return RxFrame(bytes(data), 0, False, 0)


def test_each_share_receives_only_its_own_segments_and_every_arp() -> None:
    nic = Nic(MockNic())
    a, b = PortShare(nic), PortShare(nic)
    for_a, for_b, arp = rx(0x0800, 40000), rx(0x0800, 40001), rx(0x0806, 0)
    for frame in (for_a, for_b, arp):
        route(frame, [(a, 40000), (b, 40001)])
    assert a.receive(0) == [for_a, arp] and b.receive(0) == [for_b, arp]
    assert a.receive(0) == []


def test_a_share_with_a_pump_reads_the_port_before_it_receives() -> None:
    nic = Nic(MockNic())
    frame = rx(0x0800, 40000)
    share = PortShare(nic, lambda: route(frame, [(share, 40000)]))
    assert share.receive(0) == [frame]


def test_a_share_offers_the_drivers_transmit_and_ring_calls() -> None:
    card = MockNic(flows=1)
    nic = Nic(card)
    share = PortShare(nic)
    card.hold_tx[0] = True
    assert share.send(0, [bytes(60)]) == 1
    mark = share.tx_mark(0)
    assert mark == 1 and not share.tx_done(0, mark)
    card.release_tx(0)
    assert share.tx_done(0, mark)
    assert share.retx_head() == 0 and share.retx_frames() == (0, [])
