"""ICMP echo (ping) frames, for checking a port's link to its partner both ways.

The card has no IP stack of its own: the host answers the partner's echo requests through the
port's rings, and sends its own. Only the echo pair is handled (RFC 792 types 8 and 0).
"""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass

from sw.pktio.udp import ETH_LEN, ETHERTYPE_IPV4, IPV4_LEN, FrameError, checksum

IP_PROTO_ICMP = 1
ECHO_REQUEST = 8
ECHO_REPLY = 0
ECHO_LEN = 8  # type, code, checksum, identifier, sequence


@dataclass(frozen=True)
class Echo:
    src_mac: bytes
    dst_mac: bytes
    src_ip: str
    dst_ip: str
    kind: int  # ECHO_REQUEST or ECHO_REPLY
    ident: int
    sequence: int
    data: bytes = b""
    ip_id: int = 0
    ttl: int = 64


def build(e: Echo) -> bytes:
    """The frame for `e`, without the FCS."""
    icmp = struct.pack("!BBHHH", e.kind, 0, 0, e.ident, e.sequence) + e.data
    icmp = icmp[:2] + struct.pack("!H", checksum(icmp)) + icmp[4:]
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, IPV4_LEN + len(icmp), e.ip_id, 0x4000, e.ttl, IP_PROTO_ICMP, 0,
        ipaddress.IPv4Address(e.src_ip).packed, ipaddress.IPv4Address(e.dst_ip).packed,
    )  # fmt: skip
    ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
    return e.dst_mac + e.src_mac + struct.pack("!H", ETHERTYPE_IPV4) + ip + icmp


def parse(frame: bytes) -> Echo:
    """Take an echo request or reply apart, checking both checksums. Padding is allowed."""
    if len(frame) < ETH_LEN + IPV4_LEN + ECHO_LEN:
        raise FrameError(f"{len(frame)}-byte frame is too short for an ICMP echo")
    if struct.unpack("!H", frame[12:14])[0] != ETHERTYPE_IPV4:
        raise FrameError("not IPv4")
    ip = frame[ETH_LEN : ETH_LEN + IPV4_LEN]
    ver_ihl, _, ip_len, ip_id, _, ttl, proto, _, src, dst = struct.unpack("!BBHHHBBH4s4s", ip)
    if ver_ihl != 0x45 or proto != IP_PROTO_ICMP:
        raise FrameError("not ICMP over IPv4 without options")
    if checksum(ip) != 0:
        raise FrameError("bad IPv4 header checksum")
    if ip_len < IPV4_LEN + ECHO_LEN or ETH_LEN + ip_len > len(frame):
        raise FrameError(f"IPv4 length {ip_len} does not fit the frame")
    icmp = frame[ETH_LEN + IPV4_LEN : ETH_LEN + ip_len]
    kind, code, _, ident, sequence = struct.unpack("!BBHHH", icmp[:ECHO_LEN])
    if kind not in (ECHO_REQUEST, ECHO_REPLY) or code != 0:
        raise FrameError(f"ICMP type {kind} code {code} is not an echo")
    if checksum(icmp) != 0:
        raise FrameError("bad ICMP checksum")
    return Echo(
        frame[6:12], frame[0:6], str(ipaddress.IPv4Address(src)), str(ipaddress.IPv4Address(dst)),
        kind, ident, sequence, icmp[ECHO_LEN:], ip_id, ttl,
    )  # fmt: skip


def reply_to(request: Echo, ip_id: int = 0) -> Echo:
    """The reply to `request`: addresses swapped, identifier, sequence and data echoed."""
    return Echo(
        request.dst_mac, request.src_mac, request.dst_ip, request.src_ip, ECHO_REPLY,
        request.ident, request.sequence, request.data, ip_id,
    )  # fmt: skip
