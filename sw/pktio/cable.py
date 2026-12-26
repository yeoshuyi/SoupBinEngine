"""A virtual cable between a port of the NIC model and a frame endpoint, such as the lab exchange's
network stack, for running the whole lab in one process.

`pump()` moves frames both ways until neither side has anything more to send:
- **From the card:** the frames the port transmitted are delivered to the far end. A poisoned
  frame went out with a bad FCS, so the far end's NIC drops it; it is counted as that NIC's
  `rx_crc_errors` and not delivered.
- **To the card:** the far end's frames arrive on the port, padded to the 60-byte minimum as its
  MAC would pad them.

Every frame, the dropped ones too, is copied to the capture sinks with its direction and the time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from sw.hal.mock_nic import MockNic

MAX_ROUNDS = 1000  # a far end that always answers would otherwise keep pump() busy forever
MIN_FRAME = 60  # without the FCS: a MAC pads anything shorter


class Direction(Enum):
    FROM_CARD = "from_card"
    TO_CARD = "to_card"


@dataclass(frozen=True)
class Captured:
    time_ns: int
    direction: Direction
    frame: bytes
    bad_fcs: bool = False


class Pump(Protocol):
    """A cable: it moves frames between a card and a far end, and counts them."""

    stats: CableStats

    def pump(self) -> int: ...


class FrameEnd(Protocol):
    def receive(self, frame: bytes) -> None: ...

    def take_frames(self) -> list[bytes]: ...


@dataclass
class CableStats:
    from_card: int = 0
    to_card: int = 0
    rx_crc_errors: int = 0  # the far end's NIC dropped them


@dataclass
class Cable:
    card: MockNic
    port: int
    far: FrameEnd
    now_ns: Callable[[], int]
    sinks: list[Callable[[Captured], None]] = field(default_factory=list)
    stats: CableStats = field(default_factory=CableStats)

    def _capture(self, direction: Direction, frame: bytes, bad: bool = False) -> None:
        if self.sinks:
            c = Captured(self.now_ns(), direction, frame, bad)
            for sink in self.sinks:
                sink(c)

    def pump(self) -> int:
        """Frames moved, both ways, until both sides are quiet."""
        moved = 0
        for _ in range(MAX_ROUNDS):
            sent, self.card.wire[self.port] = self.card.wire[self.port], []
            for s in sent:
                self._capture(Direction.FROM_CARD, s.data, s.poison)
                if s.poison:
                    self.stats.rx_crc_errors += 1
                else:
                    self.stats.from_card += 1
                    self.far.receive(s.data)
            back = self.far.take_frames()
            for frame in back:
                frame = frame.ljust(MIN_FRAME, b"\x00")
                self._capture(Direction.TO_CARD, frame)
                self.stats.to_card += 1
                self.card.arrive(self.port, frame)
            if not sent and not back:
                return moved
            moved += len(sent) + len(back)
        raise RuntimeError("the cable never went quiet")
