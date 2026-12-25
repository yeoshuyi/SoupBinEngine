"""Replay the frames of a pcap file out of an interface: tcpreplay when it is installed, otherwise
a raw socket paced from Python.

The X520's port 0 (`ens16f0`) lives in network namespace `exch`, so both senders run in there:
tcpreplay under `ip netns exec`, the raw sender as this module run again inside the namespace.
"""

from __future__ import annotations

import shutil
import socket
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sw.pktio import pcap

ETH_P_ALL = 0x0003


@dataclass(frozen=True)
class Pace:
    """How fast to send. The default keeps the capture's own spacing."""

    topspeed: bool = False  # as fast as the interface takes them
    multiplier: float = 1.0  # the capture's spacing divided by this
    pps: float | None = None  # a fixed rate, ignoring the capture's timestamps

    def __post_init__(self) -> None:
        if self.multiplier <= 0:
            raise ValueError(f"multiplier must be positive, not {self.multiplier}")
        if self.pps is not None and self.pps <= 0:
            raise ValueError(f"pps must be positive, not {self.pps}")
        if self.topspeed and (self.pps is not None or self.multiplier != 1.0):
            raise ValueError("topspeed takes no rate")
        if self.pps is not None and self.multiplier != 1.0:
            raise ValueError("give pps or multiplier, not both")


def schedule(times_ns: Sequence[int], pace: Pace) -> list[float]:
    """When each frame is due, in seconds after the first one is sent."""
    if pace.topspeed:
        return [0.0] * len(times_ns)
    if pace.pps is not None:
        return [i / pace.pps for i in range(len(times_ns))]
    if not times_ns:
        return []
    t0 = times_ns[0]
    return [max(0, t - t0) / 1e9 / pace.multiplier for t in times_ns]


def looped(records: Sequence[pcap.Record], loops: int) -> Iterator[pcap.Record]:
    """The records `loops` times over, each pass starting one mean gap after the last ended."""
    if loops < 1:
        raise ValueError(f"loops must be at least 1, not {loops}")
    if not records:
        return
    span = records[-1].time_ns - records[0].time_ns
    step = span // (len(records) - 1) if len(records) > 1 else 0
    for k in range(loops):
        shift = k * (span + step)
        for r in records:
            yield pcap.Record(r.time_ns + shift, r.frame)


def tcpreplay_command(
    path: Path, iface: str, pace: Pace, loops: int = 1, netns: str | None = "exch"
) -> list[str]:
    """The tcpreplay command line, run as root in `netns` (or here, with None)."""
    cmd = ["tcpreplay", f"--intf1={iface}"]
    if pace.topspeed:
        cmd.append("--topspeed")
    elif pace.pps is not None:
        cmd.append(f"--pps={pace.pps:g}")
    elif pace.multiplier != 1.0:
        cmd.append(f"--multiplier={pace.multiplier:g}")
    if loops != 1:
        cmd.append(f"--loop={loops}")
    cmd.append(str(path))
    return ["sudo", "-n", "ip", "netns", "exec", netns, *cmd] if netns else cmd


def have_tcpreplay() -> bool:
    return shutil.which("tcpreplay") is not None


class Sender(Protocol):
    def send(self, frame: bytes, /) -> int: ...


def raw_socket(iface: str) -> socket.socket:
    """A socket that puts whole Ethernet frames on `iface` (needs CAP_NET_RAW)."""
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
    s.bind((iface, 0))
    return s


@dataclass(frozen=True)
class Report:
    frames: int
    octets: int
    seconds: float
    late: int  # frames sent after their due time by more than the slack (none at top speed)

    def line(self) -> str:
        mbps = self.octets * 8 / self.seconds / 1e6 if self.seconds > 0 else 0.0
        return (
            f"pcap_replay: {self.frames} frames, {self.octets} bytes in {self.seconds:.3f} s "
            f"({mbps:.1f} Mb/s), {self.late} late"
        )


def send_paced(
    records: Iterable[pcap.Record],
    sender: Sender,
    pace: Pace,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    slack: float = 0.001,
) -> Report:
    """Sends every frame at its due time. It sleeps only for waits longer than `slack` and spins
    on the clock for shorter ones, since a sleep oversleeps by tens of microseconds."""
    rs = list(records)
    due = schedule([r.time_ns for r in rs], pace)
    start = clock()
    octets = late = 0
    for r, at in zip(rs, due, strict=True):
        wait = start + at - clock()
        if wait > slack:
            sleep(wait - slack)
        while clock() < start + at:
            pass
        if not pace.topspeed and clock() - (start + at) > slack:
            late += 1
        if sender.send(r.frame) != len(r.frame):
            raise OSError(f"short send of a {len(r.frame)}-byte frame")
        octets += len(r.frame)
    return Report(len(rs), octets, clock() - start, late)
