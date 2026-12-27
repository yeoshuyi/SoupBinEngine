"""A cable that uses one of the card's own ports as the far end's network card.

The card's port 0 is cabled to its port 1, and the far end, such as the lab exchange's network
stack, sits behind port 1's host rings. This lets the whole lab run against a card in simulation,
with every frame crossing the card's real MAC both ways. It works through the NIC driver, so the
card may be the model or the RTL behind a simulation bus.

`pump()` moves what is waiting, both ways:
- **From the card:** frames port 1 received go to the far end. A frame with a bad FCS (a
  poisoned one) is dropped and counted as the far end's NIC would count it, as `rx_crc_errors`.
- **To the card:** the far end's frames go out of port 1, padded to the 60-byte minimum.

The `drop` hook loses frames either way, as `sw.pktio.cable.Cable`'s does.

Every frame, the dropped ones too, is copied to the capture sinks with its direction and time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from sw.hal.nic import Nic
from sw.pktio.cable import MIN_FRAME, CableStats, Captured, Direction, DropHook, FrameEnd


@dataclass
class PortCable:
    nic: Nic
    port: int
    far: FrameEnd
    now_ns: Callable[[], int]
    sinks: list[Callable[[Captured], None]] = field(default_factory=list)
    stats: CableStats = field(default_factory=CableStats)
    _queued: list[bytes] = field(default_factory=list)
    drop: DropHook | None = None

    def _capture(self, direction: Direction, frame: bytes, bad: bool = False) -> bool:
        """Copy the frame to the sinks; True if the drop hook loses it."""
        lost = not bad and self.drop is not None and self.drop(direction, frame)
        self.stats.dropped += lost
        if self.sinks:
            c = Captured(self.now_ns(), direction, frame, bad, lost)
            for sink in self.sinks:
                sink(c)
        return lost

    def pump(self) -> int:
        """Frames moved this time, both ways. Frames the port cannot take yet wait for the next
        pump, in order."""
        received = self.nic.receive(self.port)
        for f in received:
            lost = self._capture(Direction.FROM_CARD, f.data, f.bad)
            if f.bad:
                self.stats.rx_crc_errors += 1
            elif not lost:
                self.stats.from_card += 1
                self.far.receive(f.data)
        back = [frame.ljust(MIN_FRAME, b"\x00") for frame in self.far.take_frames()]
        self._queued += [f for f in back if not self._capture(Direction.TO_CARD, f)]
        sent = self.nic.send(self.port, self._queued) if self._queued else 0
        self.stats.to_card += sent
        self._queued = self._queued[sent:]
        return len(received) + sent
