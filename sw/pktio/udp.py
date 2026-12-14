"""Ethernet II / IPv4 / UDP frames: build one around a payload, or take one apart.

Multicast destinations get the matching 01:00:5e MAC address. Both checksums are computed on
build and checked on parse.
"""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass

ETHERTYPE_IPV4 = 0x0800
IP_PROTO_UDP = 17
ETH_LEN, IPV4_LEN, UDP_LEN = 14, 20, 8
HEADERS_LEN = ETH_LEN + IPV4_LEN + UDP_LEN


class FrameError(ValueError):
    """The frame is not a well-formed Ethernet/IPv4/UDP datagram."""


@dataclass(frozen=True)
class Datagram:
    src_mac: bytes
    dst_mac: bytes
    src_ip: str
    dst_ip: str
    src_port: int
    dst_port: int
    payload: bytes
    ip_id: int = 0
    ttl: int = 64


def multicast_mac(ip: str) -> bytes:
    """The Ethernet address of an IPv4 multicast group (RFC 1112)."""
    addr = ipaddress.IPv4Address(ip)
    if not addr.is_multicast:
        raise ValueError(f"{ip} is not a multicast address")
    return bytes([0x01, 0x00, 0x5E]) + (int(addr) & 0x7FFFFF).to_bytes(3, "big")


def checksum(data: bytes) -> int:
    """The Internet checksum of `data` (RFC 1071)."""
    if len(data) % 2:
        data += b"\0"
    total = sum(int.from_bytes(data[i : i + 2], "big") for i in range(0, len(data), 2))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def _udp_checksum(src: bytes, dst: bytes, udp: bytes) -> int:
    pseudo = src + dst + struct.pack("!BBH", 0, IP_PROTO_UDP, len(udp))
    value = checksum(pseudo + udp)
    return value or 0xFFFF  # 0 means "no checksum" in IPv4 UDP


def build(d: Datagram) -> bytes:
    """The frame for `d`, without the FCS."""
    src = ipaddress.IPv4Address(d.src_ip).packed
    dst = ipaddress.IPv4Address(d.dst_ip).packed
    udp_len = UDP_LEN + len(d.payload)
    ip_len = IPV4_LEN + udp_len
    if ip_len > 0xFFFF:
        raise FrameError(f"payload of {len(d.payload)} bytes does not fit an IPv4 packet")
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, ip_len, d.ip_id, 0x4000, d.ttl, IP_PROTO_UDP, 0, src, dst
    )
    ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
    udp = struct.pack("!HHHH", d.src_port, d.dst_port, udp_len, 0) + d.payload
    udp = udp[:6] + struct.pack("!H", _udp_checksum(src, dst, udp)) + udp[8:]
    eth = d.dst_mac + d.src_mac + struct.pack("!H", ETHERTYPE_IPV4)
    return eth + ip + udp


def parse(frame: bytes) -> Datagram:
    """Take a frame apart, checking lengths and both checksums. Ethernet padding is allowed."""
    if len(frame) < HEADERS_LEN:
        raise FrameError(f"{len(frame)}-byte frame is too short for IPv4/UDP")
    dst_mac, src_mac = frame[0:6], frame[6:12]
    (ethertype,) = struct.unpack("!H", frame[12:14])
    if ethertype != ETHERTYPE_IPV4:
        raise FrameError(f"ethertype {ethertype:#06x}, not IPv4")
    ip = frame[ETH_LEN : ETH_LEN + IPV4_LEN]
    ver_ihl, _, ip_len, ip_id, frag, ttl, proto, _, src, dst = struct.unpack("!BBHHHBBH4s4s", ip)
    if ver_ihl != 0x45:
        raise FrameError(f"IPv4 version/IHL {ver_ihl:#04x} (options are not expected)")
    if frag & 0x3FFF:  # more-fragments flag or an offset: only part of a datagram
        raise FrameError("an IPv4 fragment (fragments are not reassembled)")
    if proto != IP_PROTO_UDP:
        raise FrameError(f"IP protocol {proto}, not UDP")
    if checksum(ip) != 0:
        raise FrameError("bad IPv4 header checksum")
    if ETH_LEN + ip_len > len(frame):
        raise FrameError("IPv4 length runs past the frame")
    udp = frame[ETH_LEN + IPV4_LEN : ETH_LEN + ip_len]
    sport, dport, udp_len, udp_sum = struct.unpack("!HHHH", udp[:UDP_LEN])
    if udp_len != len(udp):
        raise FrameError(f"UDP length {udp_len}, IPv4 says {len(udp)}")
    if udp_sum and checksum(src + dst + struct.pack("!BBH", 0, IP_PROTO_UDP, udp_len) + udp):
        raise FrameError("bad UDP checksum")
    return Datagram(
        src_mac,
        dst_mac,
        str(ipaddress.IPv4Address(src)),
        str(ipaddress.IPv4Address(dst)),
        sport,
        dport,
        udp[UDP_LEN:],
        ip_id,
        ttl,
    )
