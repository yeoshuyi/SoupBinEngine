"""Several TCP clients on one NIC port. Each sends through the NIC and receives only what was
routed to it, since a client reading the ring itself would take all of it, the others'
segments included."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence

from sw.hal.flows import FlowTag, RetxFrame
from sw.hal.nic import Nic, RxFrame

ETHERTYPE_ARP_BYTES = b"\x08\x06"


class PortShare:
    """One client's share of a port (a `PortIo`). `pump`, run before each receive, reads the port
    and routes what it holds; without one the owner of the port does that itself."""

    def __init__(self, nic: Nic, pump: Callable[[], None] | None = None) -> None:
        self.nic = nic
        self.pump = pump
        self.inbox: list[RxFrame] = []

    def send(
        self, port: int, frames: Sequence[bytes], *, tags: Sequence[FlowTag | None] | None = None
    ) -> int:
        return self.nic.send(port, frames, tags=tags)

    def receive(self, port: int) -> list[RxFrame]:
        if self.pump is not None:
            self.pump()
        out, self.inbox = self.inbox, []
        return out

    def tx_mark(self, port: int) -> int:
        return self.nic.tx_mark(port)

    def tx_done(self, port: int, mark: int) -> bool:
        return self.nic.tx_done(port, mark)

    def retx_head(self) -> int:
        return self.nic.retx_head()

    def retx_frames(self, since: int = 0) -> tuple[int, list[RetxFrame]]:
        return self.nic.retx_frames(since)


def route(rx: RxFrame, shares: Iterable[tuple[PortShare, int]]) -> None:
    """Gives `rx` to the share whose client's local TCP port it is for; ARP is for everyone."""
    arp = rx.data[12:14] == ETHERTYPE_ARP_BYTES
    dst_port = int.from_bytes(rx.data[36:38], "big")
    for share, local_port in shares:
        if arp or local_port == dst_port:
            share.inbox.append(rx)
