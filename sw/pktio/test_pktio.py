"""Tests of pcap files and Ethernet/IPv4/UDP framing, cross-checked with scapy."""

from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from scapy.layers.inet import IP, UDP
from scapy.layers.l2 import Ether
from scapy.utils import rdpcap, wrpcap

from sw.pktio import pcap, udp

DATAGRAM = udp.Datagram(
    src_mac=bytes.fromhex("020000000001"),
    dst_mac=udp.multicast_mac("239.129.2.3"),
    src_ip="10.0.0.1",
    dst_ip="239.129.2.3",
    src_port=50000,
    dst_port=31001,
    payload=b"hello, feed",
    ip_id=7,
)


def test_multicast_mac() -> None:
    assert udp.multicast_mac("239.129.2.3") == bytes.fromhex("01005e010203")
    with pytest.raises(ValueError):
        udp.multicast_mac("10.0.0.1")


@pytest.mark.parametrize("size", [0, 1, 11, 1472])
def test_udp_frame_matches_scapy(size: int) -> None:
    d = replace(DATAGRAM, payload=(bytes(range(256)) * 6)[:size])
    frame = udp.build(d)
    pkt = Ether(frame)
    assert pkt[IP].dst == "239.129.2.3" and pkt[UDP].dport == 31001
    del pkt[IP].chksum
    del pkt[UDP].chksum
    assert bytes(pkt) == frame, "scapy computes the same headers and checksums"
    assert udp.parse(frame) == d
    assert udp.parse(frame + bytes(20)) == d, "Ethernet padding after the datagram is allowed"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda f: f[:30], "too short"),
        (lambda f: f[:12] + b"\x86\xdd" + f[14:], "ethertype"),
        (lambda f: f[:24] + bytes([f[24] ^ 1]) + f[25:], "IPv4 header checksum"),
        (lambda f: f[:-1] + bytes([f[-1] ^ 1]), "UDP checksum"),
        (lambda f: f[:23] + b"\x06" + f[24:], "not UDP"),
    ],
)
def test_udp_parse_rejects(change: Callable[[bytes], bytes], message: str) -> None:
    frame = udp.build(DATAGRAM)
    with pytest.raises(udp.FrameError, match=message):
        udp.parse(change(frame))


def test_pcap_round_trip_and_scapy_reads_it(tmp_path: Path) -> None:
    path = tmp_path / "x.pcap"
    records = [pcap.Record(1_700_000_000_123_456_789 + i, udp.build(DATAGRAM)) for i in range(3)]
    assert pcap.write(path, records) == 3
    assert list(pcap.read(path)) == records
    packets = rdpcap(str(path))
    assert len(packets) == 3 and bytes(packets[0]) == records[0].frame


def test_pcap_bytes_are_the_file_write_makes(tmp_path: Path) -> None:
    path = tmp_path / "x.pcap"
    records = [pcap.Record(1_700_000_000_000_000_000 + i, udp.build(DATAGRAM)) for i in range(2)]
    pcap.write(path, records)
    assert pcap.dumps(records) == path.read_bytes()


def test_pcap_reads_microsecond_files_from_scapy(tmp_path: Path) -> None:
    path = tmp_path / "us.pcap"
    pkt = Ether(udp.build(DATAGRAM))
    pkt.time = 1_700_000_000.25
    wrpcap(str(path), [pkt])
    (record,) = pcap.read(path)
    assert record.frame == udp.build(DATAGRAM)
    assert record.time_ns == 1_700_000_000_250_000_000


def test_pcap_rejects_other_files(tmp_path: Path) -> None:
    path = tmp_path / "bad.pcap"
    path.write_bytes(b"not a pcap file, just 24 bytes of text.")
    with pytest.raises(ValueError, match="magic"):
        list(pcap.read(path))
    path.write_bytes(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 101))
    with pytest.raises(ValueError, match="link type"):
        list(pcap.read(path))


@pytest.mark.parametrize("flags_offset", [0x2000, 0x0003, 0x2003])
def test_fragments_are_refused(flags_offset: int) -> None:
    """A fragment holds only part of a datagram; a later one has no UDP header at all."""
    frame = bytearray(udp.build(DATAGRAM))
    frame[20:22] = flags_offset.to_bytes(2, "big")
    frame[24:26] = b"\0\0"
    frame[24:26] = udp.checksum(bytes(frame[14:34])).to_bytes(2, "big")
    with pytest.raises(udp.FrameError, match="fragment"):
        udp.parse(bytes(frame))
    frame[20:22] = (0x4000).to_bytes(2, "big")  # don't-fragment alone is a whole datagram
    frame[24:26] = b"\0\0"
    frame[24:26] = udp.checksum(bytes(frame[14:34])).to_bytes(2, "big")
    assert udp.parse(bytes(frame)).payload == DATAGRAM.payload
