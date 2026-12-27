"""Tests for sw.flow.packet: segments and ARP against scapy, and what parse refuses."""

from __future__ import annotations

import pytest
from scapy.layers.inet import IP, TCP
from scapy.layers.l2 import ARP, Ether

from sw.flow.packet import (
    ACK,
    ARP_REPLY,
    ARP_REQUEST,
    BROADCAST,
    FIN,
    PSH,
    SYN,
    Arp,
    Segment,
    build_arp,
    build_segment,
    parse_arp,
    parse_segment,
)
from sw.hal.flows import Flow, FlowTag
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.pktio.udp import FrameError

A, B = b"\x02\x00\x00\x00\x00\x01", b"\x02\x00\x00\x00\x00\x02"
SEG = Segment(A, B, "10.0.0.1", "10.9.0.1", 40000, 9000, 0xFFFFFFF0, 77, PSH | ACK, b"hi" * 33, 5)


def scapy_frame(payload: bytes = SEG.payload, flags: str = "PA") -> bytes:
    return bytes(
        Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02")
        / IP(src="10.0.0.1", dst="10.9.0.1", id=5, flags="DF")
        / TCP(sport=40000, dport=9000, seq=0xFFFFFFF0, ack=77, flags=flags, window=0xFFFF)
        / payload
    )


def test_segments_match_scapy_and_parse_back() -> None:
    frame = build_segment(SEG)
    assert frame == scapy_frame()
    assert parse_segment(frame) == SEG
    assert SEG.length == 66
    assert Segment(A, B, "1.1.1.1", "2.2.2.2", 1, 2, 0, 0, SYN | FIN).length == 2


@pytest.mark.parametrize(
    "fault", ["ip-options", "ip-sum", "tcp-sum", "fragment", "udp", "short", "tcp-offset"]
)
def test_parse_refuses(fault: str) -> None:
    pkt = Ether(scapy_frame())
    if fault == "ip-options":
        pkt[IP].options = b"\x01\x01\x01\x00"
    elif fault == "fragment":
        pkt[IP].flags, pkt[IP].frag = "MF", 0
    elif fault == "udp":
        pkt[IP].proto = 17
    if fault in ("ip-options", "fragment", "udp"):
        del pkt[IP].ihl, pkt[IP].len, pkt[IP].chksum, pkt[TCP].chksum, pkt[TCP].dataofs
    frame = bytearray(bytes(pkt))
    if fault == "ip-sum":
        frame[24] ^= 1
    if fault == "tcp-sum":
        frame[60] ^= 1
    if fault == "short":
        frame = frame[:40]
    if fault == "tcp-offset":  # a header longer than the segment
        short = Ether(scapy_frame(b""))
        short[TCP].dataofs = 15
        del short[TCP].chksum
        frame = bytearray(bytes(short))
    with pytest.raises(FrameError):
        parse_segment(bytes(frame))


def test_a_segment_with_tcp_options_parses_past_them() -> None:
    # a kernel's SYN-ACK always carries the MSS option
    pkt = Ether(scapy_frame())
    pkt[TCP].options = [("MSS", 1460), ("NOP", None), ("NOP", None)]
    del pkt[IP].len, pkt[IP].chksum, pkt[TCP].chksum, pkt[TCP].dataofs
    assert parse_segment(bytes(pkt)) == SEG


def test_arp_matches_scapy_and_parses_back() -> None:
    request = Arp(ARP_REQUEST, A, "10.0.0.1", b"\0" * 6, "10.9.0.1")
    want = Ether(src="02:00:00:00:00:01", dst="ff:ff:ff:ff:ff:ff") / ARP(
        op=1, hwsrc="02:00:00:00:00:01", psrc="10.0.0.1", hwdst="00:00:00:00:00:00", pdst="10.9.0.1"
    )
    frame = build_arp(request)
    assert frame[:42] == bytes(want) and len(frame) == 60 and frame[:6] == BROADCAST
    assert parse_arp(frame) == request
    reply = Arp(ARP_REPLY, B, "10.9.0.1", A, "10.0.0.1")
    assert build_arp(reply)[:6] == A and parse_arp(build_arp(reply)) == reply
    assert parse_arp(scapy_frame()) is None


@pytest.mark.parametrize("payload", [b"", b"abc", b"order" * 30])
def test_a_frame_the_card_stamped_rebuilds_byte_for_byte(payload: bytes) -> None:
    """The host resends a ring copy by parsing it and building it again."""
    nic = Nic(MockNic(flows=1))
    flows = nic.flows()
    local, remote = 0x0A000001, 0x0A090001
    flows.set_up(0, Flow(local, remote, 40000, 9000, seq=0xFFFFFFF0, ack=0xFFFF0000, ip_id=0xFFFF))
    flows.give(0)
    unstamped = Segment(A, B, "10.0.0.1", "10.9.0.1", 40000, 9000, 0, 0, PSH | ACK | FIN, payload)
    assert nic.send(0, [build_segment(unstamped).ljust(60, b"\0")], tags=[FlowTag(0, False)]) == 1
    _, (kept,) = nic.retx_frames()
    assert parse_segment(kept.data).seq == 0xFFFFFFF0
    assert build_segment(parse_segment(kept.data)).ljust(60, b"\0") == kept.data
