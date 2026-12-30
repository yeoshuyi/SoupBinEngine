from dataclasses import replace
from pathlib import Path

import pytest

from sw.flow.packet import ACK, SEQ_MOD, SYN, Segment, build_segment
from sw.pktio import pcap
from tools.seq_audit import Boundary, audit

FLOW = ("10.10.0.2", 40000, "10.10.0.1", 4000)
BASE = Segment(bytes(6), bytes(6), FLOW[0], FLOW[2], FLOW[1], FLOW[3], 100, 0, ACK, b"abc")


def capture(tmp_path: Path, *segments: Segment) -> Path:
    path = tmp_path / "wire.pcap"
    pcap.write(
        path, (pcap.Record(t, build_segment(s).ljust(60, b"\0")) for t, s in enumerate(segments, 1))
    )
    return path


def test_both_directions_and_ack_at_boundary(tmp_path: Path) -> None:
    back = replace(BASE, src_ip=FLOW[2], dst_ip=FLOW[0], src_port=4000, dst_port=40000, ip_id=9)
    path = capture(
        tmp_path,
        BASE,
        back,
        replace(BASE, dst_port=4001),
        replace(BASE, src_ip="10.10.0.5"),
        replace(BASE, seq=103, payload=b"", ip_id=65535),
        replace(BASE, seq=103, ip_id=0),
        replace(BASE, seq=106, ip_id=1),
    )
    result = audit(path, FLOW, [Boundary(6, 103), Boundary(7, 106)])
    assert not result.boundary_errors
    assert result.forward.ip_ids == [0, 65535, 0, 1]
    assert result.reverse.ip_ids == [9]
    assert [s.seq for s in result.forward.data] == [100, 103, 106]
    for side in result.forward, result.reverse:
        assert not side.gaps and not side.resends and not side.changed


def test_gap_then_late_fill(tmp_path: Path) -> None:
    path = capture(
        tmp_path,
        replace(BASE, flags=SYN, seq=96, payload=b""),
        BASE,
        replace(BASE, seq=105),
        replace(BASE, seq=103, payload=b"xy"),
    )
    stream = audit(path, FLOW).forward
    assert [s.seq for s in stream.gaps] == [100, 105]
    assert not stream.resends


def test_resends_compare_first_copy_and_partial_overlap(tmp_path: Path) -> None:
    path = capture(
        tmp_path,
        BASE,
        BASE,
        replace(BASE, payload=b"aBc"),
        BASE,
        replace(BASE, seq=102, payload=b"cd"),
        replace(BASE, seq=103, payload=b"e"),
    )
    stream = audit(path, FLOW).forward
    assert len(stream.resends) == 5
    assert [s.time_ns for s in stream.changed] == [3, 6]
    assert not stream.gaps


def test_wrap(tmp_path: Path) -> None:
    first = replace(BASE, seq=SEQ_MOD - 2)
    path = capture(tmp_path, first, replace(BASE, seq=1, ip_id=1), first)
    result = audit(path, FLOW, [Boundary(2, 1)])
    assert not result.boundary_errors
    assert len(result.forward.resends) == 1
    assert not result.forward.gaps and not result.forward.changed


def test_boundary_errors(tmp_path: Path) -> None:
    path = capture(tmp_path, BASE, replace(BASE, seq=103, ip_id=2))
    result = audit(path, FLOW, [Boundary(2, 104), Boundary(3, 106)])
    assert "SEQ" in result.boundary_errors[0]
    assert "IP ID" in result.boundary_errors[1]
    assert "missing" in result.boundary_errors[2]


def test_offload_and_truncation(tmp_path: Path) -> None:
    frame = bytearray(build_segment(BASE))
    frame[50:52] = bytes(2)
    path = tmp_path / "offload.pcap"
    pcap.write(path, [pcap.Record(1, bytes(frame))])
    assert audit(path, FLOW).forward.data[0].payload == b"abc"
    pcap.write(path, [pcap.Record(1, bytes(frame[:-1]))])
    with pytest.raises(ValueError, match="truncated"):
        audit(path, FLOW)
    frame[46] = 0xF0
    pcap.write(path, [pcap.Record(1, bytes(frame))])
    with pytest.raises(ValueError, match="offset"):
        audit(path, FLOW)
