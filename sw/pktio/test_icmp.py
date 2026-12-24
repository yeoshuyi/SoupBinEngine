from __future__ import annotations

import pytest

from sw.pktio import icmp
from sw.pktio.udp import FrameError

CARD_MAC, PEER_MAC = bytes.fromhex("025342450002"), bytes.fromhex("b4969116fda0")
REQUEST = icmp.Echo(PEER_MAC, CARD_MAC, "10.10.0.1", "10.10.0.2", icmp.ECHO_REQUEST, 0x1234, 7,
                    b"abcdefg", ip_id=0x55)  # fmt: skip


def ones_sum(data: bytes) -> int:
    total = 0
    for i in range(0, len(data) + len(data) % 2, 2):
        total += int.from_bytes(data[i : i + 2].ljust(2, b"\0"), "big")
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return total


def test_a_built_echo_parses_back_and_both_checksums_sum_to_all_ones() -> None:
    frame = icmp.build(REQUEST)
    assert len(frame) == 14 + 20 + 8 + 7
    assert frame[12:14] == b"\x08\x00" and frame[23] == icmp.IP_PROTO_ICMP
    assert ones_sum(frame[14:34]) == 0xFFFF
    assert ones_sum(frame[34:]) == 0xFFFF  # odd length: padded with a zero byte for the sum
    assert icmp.parse(frame) == REQUEST


def test_ethernet_padding_after_the_ip_packet_is_ignored() -> None:
    frame = icmp.build(REQUEST)
    assert icmp.parse(frame + b"\0" * (60 - len(frame))) == REQUEST


def test_the_reply_swaps_addresses_and_echoes_identifier_sequence_and_data() -> None:
    reply = icmp.reply_to(REQUEST, ip_id=9)
    assert (reply.src_mac, reply.dst_mac, reply.src_ip, reply.dst_ip) == (
        CARD_MAC, PEER_MAC, "10.10.0.2", "10.10.0.1",
    )  # fmt: skip
    assert (reply.kind, reply.ident, reply.sequence, reply.data, reply.ip_id) == (
        icmp.ECHO_REPLY, 0x1234, 7, b"abcdefg", 9,
    )  # fmt: skip
    assert icmp.parse(icmp.build(reply)) == reply


@pytest.mark.parametrize(
    ("at", "why"),
    [(24, "IPv4 header checksum"), (36, "ICMP checksum"), (40, "ICMP checksum")],
)
def test_a_corrupted_byte_is_refused(at: int, why: str) -> None:
    frame = bytearray(icmp.build(REQUEST))
    frame[at] ^= 0x01
    with pytest.raises(FrameError, match=why):
        icmp.parse(bytes(frame))


def test_frames_that_are_not_echoes_are_refused() -> None:
    frame = icmp.build(REQUEST)
    unreachable = bytearray(frame)
    unreachable[34] = 3  # destination unreachable
    with pytest.raises(FrameError, match="not an echo"):
        icmp.parse(bytes(unreachable))
    udp_proto = bytearray(frame)
    udp_proto[23] = 17
    with pytest.raises(FrameError, match="not ICMP"):
        icmp.parse(bytes(udp_proto))
    with pytest.raises(FrameError, match="too short"):
        icmp.parse(frame[:41])
    with pytest.raises(FrameError, match="does not fit"):
        icmp.parse(frame[:45])
