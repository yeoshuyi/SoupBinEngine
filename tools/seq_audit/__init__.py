"""Audit one IPv4 TCP connection in an Ethernet capture, in capture order."""

from __future__ import annotations

import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sw.flow.packet import SEQ_MOD, SYN, ip_bytes
from sw.pktio import pcap

type Flow = tuple[str, int, str, int]


@dataclass(frozen=True)
class Boundary:
    time_ns: int  # Unix time, like the kernel's capture timestamps
    seq: int  # next SEQ at the change of owner


@dataclass(frozen=True)
class Segment:
    time_ns: int
    seq: int
    ip_id: int
    payload: bytes
    syn: bool


@dataclass
class Stream:
    saw_syn: bool = False
    next_seq: int | None = None
    data: list[Segment] = field(default_factory=list)
    ip_ids: list[int] = field(default_factory=list)  # includes pure ACKs
    gaps: list[Segment] = field(default_factory=list)
    resends: list[Segment] = field(default_factory=list)
    changed: list[Segment] = field(default_factory=list)


@dataclass(frozen=True)
class Audit:
    forward: Stream
    reverse: Stream
    boundary_errors: list[str]


def _stream(packets: list[Segment]) -> Stream:
    result = Stream()
    # Absolute positions nearest the high-water mark. A gap takes no storage, and a
    # late fill of a gap only counts as a resend where it overlaps bytes already seen.
    first: dict[int, int] = {}
    high: int | None = None
    for packet in packets:
        result.ip_ids.append(packet.ip_id)
        result.saw_syn |= packet.syn
        seq = packet.seq + packet.syn
        if high is None and (packet.syn or packet.payload):
            high = seq
        if not packet.payload:
            continue
        result.data.append(packet)
        assert high is not None
        half = SEQ_MOD // 2
        start = high + (seq - high + half) % SEQ_MOD - half
        if start > high:
            result.gaps.append(packet)
        resent = changed = False
        for pos, byte in enumerate(packet.payload, start):
            if pos in first:
                resent = True
                changed |= first[pos] != byte
            else:
                first[pos] = byte
        if resent:
            result.resends.append(packet)
        if changed:
            result.changed.append(packet)
        high = max(high, start + len(packet.payload))
    if high is not None:
        result.next_seq = high % SEQ_MOD
    return result


def _check_boundaries(packets: list[Segment], marks: Sequence[Boundary]) -> list[str]:
    errors: list[str] = []
    i = 0
    for n, mark in enumerate(marks):
        while i < len(packets) and packets[i].time_ns < mark.time_ns:
            i += 1
        end = marks[n + 1].time_ns if n + 1 < len(marks) else None
        label = f"boundary {n + 1} at {mark.time_ns}"
        if not i or i == len(packets) or (end is not None and packets[i].time_ns >= end):
            errors.append(f"{label} missing adjacent segment")
            continue
        before, after = packets[i - 1], packets[i]
        if after.seq != mark.seq:
            errors.append(f"{label} SEQ {after.seq}, expected {mark.seq}")
        if (after.ip_id - before.ip_id) % 65536 != 1:
            errors.append(f"{label} IP ID {before.ip_id} -> {after.ip_id}")
    return errors


def audit(path: Path, flow: Flow, marks: Sequence[Boundary] = ()) -> Audit:
    """Audit both senders. Ownership boundaries apply to the first sender only.

    Read the lengths and offsets directly. Outgoing packets captured before checksum
    offload can fail the live TCP client's checksum checks.
    """
    src, sport, dst, dport = flow
    forward: list[Segment] = []
    reverse: list[Segment] = []
    directions = {
        (ip_bytes(src) + ip_bytes(dst), sport, dport): forward,
        (ip_bytes(dst) + ip_bytes(src), dport, sport): reverse,
    }
    for record in pcap.read(path):
        frame = record.frame
        if len(frame) < 34 or frame[12:14] != b"\x08\x00" or frame[23] != 6:
            continue
        tcp = 14 + 4 * (frame[14] & 15)
        if frame[14] < 0x45 or tcp + 4 > len(frame):
            raise ValueError("invalid IPv4/TCP header")
        ports = struct.unpack_from("!HH", frame, tcp)
        packets = directions.get((frame[26:34], *ports))
        if packets is None:
            continue
        length, ident, frag = struct.unpack_from("!HHH", frame, 16)
        end = 14 + length
        if frag & 0x3FFF or not tcp + 20 <= end <= len(frame):
            raise ValueError("fragmented or truncated TCP segment")
        payload = tcp + 4 * (frame[tcp + 12] >> 4)
        if not tcp + 20 <= payload <= end:
            raise ValueError("invalid TCP data offset")
        seq = int.from_bytes(frame[tcp + 4 : tcp + 8], "big")
        syn = bool(frame[tcp + 13] & SYN)
        packets.append(Segment(record.time_ns, seq, ident, frame[payload:end], syn))
    return Audit(_stream(forward), _stream(reverse), _check_boundaries(forward, marks))
