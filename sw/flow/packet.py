"""Ethernet II frames for a TCP connection: IPv4/TCP segments without options, and ARP over IPv4.

Segments are built with both checksums and no options, as the order port's stamper takes them.
`parse_segment` checks both checksums and skips TCP options, which a peer's kernel sends (the MSS
on its SYN-ACK); it refuses IPv4 options and fragments.
"""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass

from sw.pktio.udp import FrameError, checksum

ETHERTYPE_IPV4 = 0x0800
ETHERTYPE_ARP = 0x0806
IP_PROTO_TCP = 6
ETH_LEN, IPV4_LEN, TCP_LEN = 14, 20, 20
HEADERS_LEN = ETH_LEN + IPV4_LEN + TCP_LEN  # 54: where the payload starts
BROADCAST = b"\xff" * 6

FIN, SYN, RST, PSH, ACK = 0x01, 0x02, 0x04, 0x08, 0x10
SEQ_MOD = 1 << 32


class TcpError(RuntimeError):
    pass


def seq_lt(a: int, b: int) -> bool:
    """Whether sequence number `a` is before `b`, across the wrap."""
    return 0 < (b - a) % SEQ_MOD < SEQ_MOD // 2


def ip_bytes(ip: str) -> bytes:
    return ipaddress.IPv4Address(ip).packed


@dataclass(frozen=True)
class Segment:
    src_mac: bytes
    dst_mac: bytes
    src_ip: str
    dst_ip: str
    src_port: int
    dst_port: int
    seq: int
    ack: int
    flags: int
    payload: bytes = b""
    ip_id: int = 0
    window: int = 0xFFFF
    ttl: int = 64

    @property
    def length(self) -> int:
        """Sequence space it takes: its payload, plus one for SYN and for FIN."""
        return len(self.payload) + bool(self.flags & SYN) + bool(self.flags & FIN)


def build_segment(s: Segment) -> bytes:
    """The frame for `s`, without the FCS."""
    src, dst = ip_bytes(s.src_ip), ip_bytes(s.dst_ip)
    ip_len = IPV4_LEN + TCP_LEN + len(s.payload)
    if ip_len > 0xFFFF:
        raise FrameError(f"payload of {len(s.payload)} bytes does not fit an IPv4 packet")
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, ip_len, s.ip_id, 0x4000, s.ttl, IP_PROTO_TCP, 0, src, dst
    )
    ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
    tcp = struct.pack(
        "!HHIIBBHHH", s.src_port, s.dst_port, s.seq, s.ack, 5 << 4, s.flags, s.window, 0, 0
    )
    pseudo = src + dst + struct.pack("!BBH", 0, IP_PROTO_TCP, TCP_LEN + len(s.payload))
    tcp = tcp[:16] + struct.pack("!H", checksum(pseudo + tcp + s.payload)) + tcp[18:]
    return s.dst_mac + s.src_mac + struct.pack("!H", ETHERTYPE_IPV4) + ip + tcp + s.payload


def parse_segment(frame: bytes) -> Segment:
    """The segment in `frame`; FrameError if it is not a whole, plain IPv4/TCP segment."""
    if len(frame) < HEADERS_LEN:
        raise FrameError(f"{len(frame)} bytes: too short for IPv4/TCP")
    if struct.unpack_from("!H", frame, 12)[0] != ETHERTYPE_IPV4:
        raise FrameError("not IPv4")
    ip = frame[ETH_LEN : ETH_LEN + IPV4_LEN]
    ver_ihl, _, ip_len, ip_id, frag, ttl, proto, _, src, dst = struct.unpack("!BBHHHBBH4s4s", ip)
    if ver_ihl != 0x45:
        raise FrameError("IPv4 options")
    if proto != IP_PROTO_TCP:
        raise FrameError("not TCP")
    if frag & 0x3FFF:
        raise FrameError("a fragment")
    if checksum(ip):
        raise FrameError("bad IPv4 checksum")
    if not IPV4_LEN + TCP_LEN <= ip_len <= len(frame) - ETH_LEN:
        raise FrameError(f"IPv4 length {ip_len} does not fit the frame")
    tcp = frame[ETH_LEN + IPV4_LEN : ETH_LEN + ip_len]
    sport, dport, seq, ack, offset, flags, window, _, _ = struct.unpack_from("!HHIIBBHHH", tcp)
    header_len = (offset >> 4) * 4
    if not TCP_LEN <= header_len <= len(tcp):
        raise FrameError(f"TCP header of {header_len} bytes in a {len(tcp)}-byte segment")
    pseudo = src + dst + struct.pack("!BBH", 0, IP_PROTO_TCP, len(tcp))
    if checksum(pseudo + tcp):
        raise FrameError("bad TCP checksum")
    return Segment(
        src_mac=frame[6:12],
        dst_mac=frame[0:6],
        src_ip=str(ipaddress.IPv4Address(src)),
        dst_ip=str(ipaddress.IPv4Address(dst)),
        src_port=sport,
        dst_port=dport,
        seq=seq,
        ack=ack,
        flags=flags,
        payload=bytes(tcp[header_len:]),
        ip_id=ip_id,
        window=window,
        ttl=ttl,
    )


@dataclass(frozen=True)
class Arp:
    op: int  # 1 request, 2 reply
    sender_mac: bytes
    sender_ip: str
    target_mac: bytes
    target_ip: str


ARP_REQUEST, ARP_REPLY = 1, 2


def build_arp(a: Arp) -> bytes:
    dst = BROADCAST if a.op == ARP_REQUEST else a.target_mac
    body = struct.pack(
        "!HHBBH6s4s6s4s", 1, ETHERTYPE_IPV4, 6, 4, a.op,
        a.sender_mac, ip_bytes(a.sender_ip), a.target_mac, ip_bytes(a.target_ip),
    )  # fmt: skip
    frame = dst + a.sender_mac + struct.pack("!H", ETHERTYPE_ARP) + body
    return frame.ljust(60, b"\0")


def parse_arp(frame: bytes) -> Arp | None:
    """The ARP message in `frame`, or None if it isn't IPv4-over-Ethernet ARP."""
    if len(frame) < ETH_LEN + 28 or struct.unpack_from("!H", frame, 12)[0] != ETHERTYPE_ARP:
        return None
    htype, ptype, hlen, plen, op, smac, sip, tmac, tip = struct.unpack_from(
        "!HHBBH6s4s6s4s", frame, ETH_LEN
    )
    if (htype, ptype, hlen, plen) != (1, ETHERTYPE_IPV4, 6, 4) or op not in (1, 2):
        return None
    return Arp(op, smac, str(ipaddress.IPv4Address(sip)), tmac, str(ipaddress.IPv4Address(tip)))
