"""A card port as a Linux network interface: frames move between a TAP device and the port's rings.

    python -m sw.pktio.tap --serial <JTAG serial> [--bitstream top_nic.bit] [--ports 0 1]

creates `sbe0` and `sbe1` (needs CAP_NET_ADMIN), then bridges until interrupted. Bring them up
with `ip link set sbe0 up` and use them as any NIC: ping, arping, tcpdump. `--pcie` reaches the
card over PCIe instead of JTAG (the card bound to vfio-pci, see docs/host.md); `--mock` bridges to
the mock card, with its two ports joined by a cable.

Frames with a bad FCS are not passed to the kernel; frames too big for a slot are not sent. Both
are counted.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import select
import struct
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sw.hal.csr import CsrBus
from sw.hal.nic import SLOT_BYTES, Nic
from sw.pktio.port import FramePort

TUNSETIFF = 0x400454CA
IFF_TAP = 0x0002
IFF_NO_PI = 0x1000
READ_BYTES = 65536
BACKLOG = 256  # frames from the kernel held while the transmit ring is full


def open_tap(name: str) -> int:
    """A non-blocking TAP device `name` (Ethernet frames, no packet information header)."""
    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK)
    try:
        fcntl.ioctl(fd, TUNSETIFF, struct.pack("16sH", name.encode(), IFF_TAP | IFF_NO_PI))
    except OSError:
        os.close(fd)
        raise
    return fd


@dataclass
class BridgeStats:
    to_card: int = 0
    to_host: int = 0
    dropped_bad: int = 0  # arrived with a bad FCS
    dropped_size: int = 0  # too big for a slot
    dropped_backlog: int = 0  # the transmit ring stayed full


class TapBridge:
    """Moves frames both ways between a datagram file descriptor (a TAP device) and a port."""

    def __init__(self, port: FramePort, fd: int) -> None:
        self.port = port
        self.fd = fd
        self.stats = BridgeStats()
        self._backlog: deque[bytes] = deque()

    def _from_host(self) -> None:
        while True:
            try:
                frame = os.read(self.fd, READ_BYTES)
            except BlockingIOError:
                return
            if not 0 < len(frame) <= SLOT_BYTES:
                self.stats.dropped_size += 1
            elif len(self._backlog) == BACKLOG:
                self.stats.dropped_backlog += 1
            else:
                self._backlog.append(frame)

    def pump(self) -> int:
        """One pass both ways; returns the frames moved."""
        self._from_host()
        sent = self.port.send(list(self._backlog)) if self._backlog else 0
        for _ in range(sent):
            self._backlog.popleft()
        self.stats.to_card += sent
        moved = sent
        for frame in self.port.receive():
            if frame.bad:
                self.stats.dropped_bad += 1
                continue
            os.write(self.fd, frame.data)
            self.stats.to_host += 1
            moved += 1
        return moved


class TapEnd:
    """A TAP device as the far end of a `Cable`: the frames the card sends go to the kernel behind
    the TAP (usually in another network namespace), and the kernel's frames come back."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    def receive(self, frame: bytes) -> None:
        os.write(self.fd, frame)

    def take_frames(self) -> list[bytes]:
        frames = []
        while True:
            try:
                frames.append(os.read(self.fd, READ_BYTES))
            except BlockingIOError:
                return frames


def serve(bridges: Sequence[TapBridge], stop: threading.Event, idle: float = 0.001) -> None:
    """Pump the bridges until `stop` is set, waiting on the host side when nothing moves."""
    fds = [b.fd for b in bridges]
    while not stop.is_set():
        if not sum(b.pump() for b in bridges):
            select.select(fds, [], [], idle)


def _bus(args: argparse.Namespace) -> CsrBus:
    if args.pcie:
        from sw.hal.nic import DMA_REGIONS
        from sw.hal.xdma import XdmaBus

        return XdmaBus.open(args.bdf, dma_regions=DMA_REGIONS)
    if args.mock:
        from sw.hal.mock_nic import MockNic

        card = MockNic()
        card.cable = {0: 1, 1: 0}
        return card
    from sw.hal.jtag import JtagBus

    return JtagBus.open(args.serial, args.bitstream)


def main(
    argv: Sequence[str] | None = None,
    stop: threading.Event | None = None,
    tap: Callable[[str], int] = open_tap,
) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m sw.pktio.tap", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--serial", help="JTAG cable serial (default: $JTAG_SERIAL)")
    parser.add_argument("--bitstream", type=Path, help="load this bitstream first (over JTAG)")
    parser.add_argument("--mock", action="store_true", help="bridge to the mock card")
    parser.add_argument(
        "--pcie", action="store_true", help="reach the card over PCIe (top_nic_pcie)"
    )
    parser.add_argument("--bdf", help="with --pcie: the card's PCI address (default: the first)")
    parser.add_argument("--ports", type=int, nargs="+", choices=(0, 1), default=[0, 1])
    parser.add_argument("--name", default="sbe", help="interface name prefix (default: sbe)")
    args = parser.parse_args(argv)
    stop = stop or threading.Event()
    bus = _bus(args)
    nic = Nic(bus)
    bridges = [TapBridge(FramePort(nic, p), tap(f"{args.name}{p}")) for p in args.ports]
    print(
        f"bridging {', '.join(f'{args.name}{p}' for p in args.ports)}; Ctrl-C to stop", flush=True
    )
    try:
        serve(bridges, stop)
    except KeyboardInterrupt:
        pass
    finally:
        for b in bridges:
            os.close(b.fd)
            print(f"{args.name}{b.port.port}: {b.stats}", flush=True)
        close = getattr(bus, "close", None)
        if close is not None:
            close()


if __name__ == "__main__":
    main()
