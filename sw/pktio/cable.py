"""A virtual cable between a port of the NIC model and a frame endpoint, such as the lab exchange's
network stack, for running the whole lab in one process.

`pump()` moves frames both ways until neither side has anything more to send:
- **From the card:** the frames the port transmitted are delivered to the far end. A poisoned
  frame went out with a bad FCS, so the far end's NIC drops it; it is counted as that NIC's
  `rx_crc_errors` and not delivered.
- **To the card:** the far end's frames arrive on the port, padded to the 60-byte minimum as its
  MAC would pad them.

A cable's `drop` hook loses frames on the way (see sw.pktio.loss): a frame it picks is not
delivered and is counted as `dropped`. A frame with a bad FCS is lost anyway and is not offered to
it.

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


DropHook = Callable[[Direction, bytes], bool]  # True: the cable loses the frame


@dataclass(frozen=True)
class Captured:
    time_ns: int
    direction: Direction
    frame: bytes
    bad_fcs: bool = False
    dropped: bool = False  # by the cable's drop hook


class Pump(Protocol):
    """A cable: it moves frames between a card and a far end, and counts them."""

    stats: CableStats
    drop: DropHook | None

    def pump(self) -> int: ...


class FrameEnd(Protocol):
    def receive(self, frame: bytes) -> None: ...

    def take_frames(self) -> list[bytes]: ...


@dataclass
class CableStats:
    from_card: int = 0
    to_card: int = 0
    rx_crc_errors: int = 0  # the far end's NIC dropped them
    dropped: int = 0  # by the drop hook, either way


@dataclass
class Cable:
    card: MockNic
    port: int
    far: FrameEnd
    now_ns: Callable[[], int]
    sinks: list[Callable[[Captured], None]] = field(default_factory=list)
    stats: CableStats = field(default_factory=CableStats)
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
        """Frames moved, both ways, until both sides are quiet."""
        moved = 0
        for _ in range(MAX_ROUNDS):
            sent, self.card.wire[self.port] = self.card.wire[self.port], []
            for s in sent:
                lost = self._capture(Direction.FROM_CARD, s.data, s.poison)
                if s.poison:
                    self.stats.rx_crc_errors += 1
                elif not lost:
                    self.stats.from_card += 1
                    self.far.receive(s.data)
            back = self.far.take_frames()
            for frame in back:
                frame = frame.ljust(MIN_FRAME, b"\x00")
                if not self._capture(Direction.TO_CARD, frame):
                    self.stats.to_card += 1
                    self.card.arrive(self.port, frame)
            if not sent and not back:
                return moved
            moved += len(sent) + len(back)
        raise RuntimeError("the cable never went quiet")
