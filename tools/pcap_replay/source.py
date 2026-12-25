"""pcap files into the testbenches: a cocotb driver for an AXI-Stream slave port, and the beats file
that `tb/top/sim_wrap_feed.sv` replays at simulator speed.

Frames are taken as the file holds them, without an FCS, which is how the MAC's receive port gives
them to the hot path. A pcap file cannot say which frames arrived damaged, so `tuser` stays low.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from cocotb.triggers import FallingEdge, RisingEdge

from sw.pktio import pcap

LANES = 8  # bytes per beat: DATA_W 64


def due_cycles(times_ns: Sequence[int], period_ps: int, multiplier: float = 1.0) -> list[int]:
    """Each frame's timestamp, after the first one's, in clock cycles (the spacing divided by
    `multiplier`)."""
    if not times_ns:
        return []
    t0 = times_ns[0]
    return [round((t - t0) * 1000 / multiplier / period_ps) for t in times_ns]


def beats(frame: bytes) -> list[tuple[int, int, bool]]:
    """(tdata, tkeep, tlast) per beat, unused lanes zero."""
    out = []
    for i in range(0, len(frame), LANES):
        chunk = frame[i : i + LANES]
        tdata = int.from_bytes(chunk, "little")
        out.append((tdata, (1 << len(chunk)) - 1, i + LANES >= len(frame)))
    return out


def beat_lines(port: int, frame: bytes, idle: int = 1, bad: bool = False) -> list[str]:
    """One frame in sim_wrap_feed's beats format, then `idle` idle cycles."""
    if not frame:
        raise ValueError("an empty frame has no beats")
    out = [
        f"{port} {int(last)} {int(last and bad)} {keep:x} {data:x}\n"
        for data, keep, last in beats(frame)
    ]
    if idle:
        out.append(f". {idle}\n")
    return out


def write_beats(path: Path, frames: Iterable[bytes], port: int = 0, idle: int = 1) -> int:
    """The beats file for `frames` on `port`, frames `idle` cycles apart; returns the frame
    count. The decode needs at least one idle cycle between frames."""
    if idle < 1:
        raise ValueError(f"frames must be at least a cycle apart, not {idle}")
    n = 0
    with path.open("w") as out:
        for frame in frames:
            out.writelines(beat_lines(port, frame, idle))
            n += 1
        out.write("q\n")
    return n


def pcap_to_beats(src: Path, dst: Path, port: int = 0, idle: int = 1) -> int:
    return write_beats(dst, (r.frame for r in pcap.read(src)), port, idle)


class AxisSource:
    """Drives `<prefix>_tdata/tkeep/tvalid/tlast` (and `tuser`, low, if the port has one) from
    frames, waiting on `<prefix>_tready` when the port has one. Inputs change after the falling
    edge; a beat moves at the rising edge where tvalid and tready are both high."""

    def __init__(self, dut: Any, clk: Any, prefix: str = "s_axis") -> None:
        self.clk = clk
        self.tdata = getattr(dut, f"{prefix}_tdata")
        self.tkeep = getattr(dut, f"{prefix}_tkeep")
        self.tvalid = getattr(dut, f"{prefix}_tvalid")
        self.tlast = getattr(dut, f"{prefix}_tlast")
        self.tuser = getattr(dut, f"{prefix}_tuser", None)
        self.tready = getattr(dut, f"{prefix}_tready", None)
        self.cycle = 0  # clock cycles play() has counted; starts are relative to each call
        self._idle()

    def _idle(self) -> None:
        self.tvalid.value = 0
        self.tlast.value = 0
        if self.tuser is not None:
            self.tuser.value = 0

    async def _tick(self) -> bool:
        """One clock; whether the beat on the port (if any) was taken."""
        await RisingEdge(self.clk)
        taken = self.tready is None or bool(int(self.tready.value))
        await FallingEdge(self.clk)
        self.cycle += 1
        return taken

    async def play(
        self, frames: Iterable[bytes], due: Sequence[int] | None = None, idle: int = 1
    ) -> list[int]:
        """Sends each frame's beats back to back, frames at least `idle` cycles apart, and with
        `due` none before its due cycle (counted from this call). Returns the cycle each frame's
        first beat was offered, counted the same way."""
        await FallingEdge(self.clk)
        origin = self.cycle
        starts = []
        for i, frame in enumerate(frames):
            if not frame:
                raise ValueError(f"frame {i} is empty")
            gap = idle if i else 0
            target = max(self.cycle - origin + gap, due[i] if due is not None else 0)
            while self.cycle - origin < target:
                await self._tick()
            starts.append(self.cycle - origin)
            for data, keep, last in beats(frame):
                self.tdata.value, self.tkeep.value = data, keep
                self.tlast.value, self.tvalid.value = int(last), 1
                while not await self._tick():
                    pass
            self._idle()
        return starts


async def play_pcap(
    source: AxisSource,
    path: Path,
    period_ps: int | None = None,
    multiplier: float = 1.0,
    idle: int = 1,
) -> list[int]:
    """Plays a pcap file: back to back, or with `period_ps` at the file's own spacing (divided by
    `multiplier`). Returns each frame's start cycle."""
    records = list(pcap.read(path))
    due = None
    if period_ps is not None:
        due = due_cycles([r.time_ns for r in records], period_ps, multiplier)
    return await source.play([r.frame for r in records], due, idle)
