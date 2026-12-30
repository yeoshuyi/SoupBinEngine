"""Shared PCIe board setup. The caller owns the bus for the duration of the run."""

import os
import subprocess

from sw.hal.csr import CsrBus
from sw.hal.nic import DMA_REGIONS, Nic
from sw.hal.xdma import XdmaBus
from sw.pktio.board import FEED_PORT, counters, prepare

BDF = "0000:00:11.0"
EXCH = ([] if os.geteuid() == 0 else ["sudo", "-n"]) + ["ip", "netns", "exec", "exch"]
IFACE = "ens16f0"


def tx_packets() -> int:
    path = f"/sys/class/net/{IFACE}/statistics/tx_packets"
    return int(subprocess.check_output([*EXCH, "cat", path], text=True, timeout=5))


def preflight(
    bus: CsrBus, *, feed_udp_port: int = FEED_PORT, mirror: bool = True
) -> dict[str, int]:
    nic = Nic(bus)
    prepare(nic, feed_udp_port, mirror)
    return counters(nic, tx_packets())


if __name__ == "__main__":
    with XdmaBus.open(BDF, dma_regions=DMA_REGIONS) as bus:
        print(preflight(bus))
