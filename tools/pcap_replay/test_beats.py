"""The testbench source's plain helpers: beats, due cycles and the beats file."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.pcap_replay.source import beat_lines, beats, due_cycles, write_beats


def test_beats_fill_lanes_little_endian_and_mark_the_last() -> None:
    frame = bytes(range(1, 12))  # 11 bytes: a full beat and three lanes
    assert beats(frame) == [(0x0807060504030201, 0xFF, False), (0x0B0A09, 0x07, True)]
    assert beats(bytes(8)) == [(0, 0xFF, True)]


def test_due_cycles_are_the_spacing_in_clock_cycles() -> None:
    t0 = 5_000_000_000
    assert due_cycles([t0, t0 + 6206, t0 + 62060], 6_206_000) == [0, 1, 10]
    assert due_cycles([t0, t0 + 62060], 6_206_000, multiplier=2.0) == [0, 5]
    assert due_cycles([], 6206) == []


def test_beat_lines_carry_a_bad_fcs_on_the_last_beat_only() -> None:
    assert beat_lines(1, bytes(range(1, 10)), idle=2, bad=True) == [
        "1 0 0 ff 807060504030201\n",
        "1 1 1 1 9\n",
        ". 2\n",
    ]
    with pytest.raises(ValueError):
        beat_lines(0, b"")


def test_the_beats_file_ends_with_quit_and_keeps_frames_apart(tmp_path: Path) -> None:
    path = tmp_path / "f.beats"
    assert write_beats(path, [bytes(8), bytes(8)], port=0) == 2
    assert path.read_text() == "0 1 0 ff 0\n. 1\n0 1 0 ff 0\n. 1\nq\n"
    with pytest.raises(ValueError):
        write_beats(path, [bytes(8)], idle=0)
