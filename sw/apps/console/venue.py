"""Where the console's card trades: the lab in this process, the exchange daemon behind a TAP,
or the daemon with the real card on a fibre.

The runtime owns one `Venue` and goes through it for everything on the exchange's side of the
cable. The venue has the card model and its NIC, cabled at port 0 to the exchange. It keeps the
clock, and steps the exchange where it can. It returns the fills as they happen. It drives the
bots and manual orders, and reports the exchange's ladders and stats.
- `LabVenue` is the mock mode: the in-process lab on model time (`tools/mock_titan/lab.py`).
- `DaemonVenue` is the netns mode: the daemon (`python -m tools.mock_titan serve --tap`) in its
  namespace, on the wall clock. The card model's port 0 is cabled to the daemon's TAP, so the
  sessions and the feed run over the kernel's TCP/UDP stack. The daemon runs its exchange by
  itself. The venue reads its books, bots, fills and wire capture with `poll` every `POLL_S`,
  and replays the feed so far for a host that joins after the daemon started.
- `HwVenue` is the hw mode: the same daemon, with the real card over PCIe on the other end of a
  fibre to the daemon's interface. There is no TAP and no cable model.
"""

from __future__ import annotations

import os
import select
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.pktio.cable import Cable, Captured, Pump
from sw.pktio.profile import Profile, apply_port_roles
from sw.pktio.tap import TapEnd
from sw.proto.moldudp64 import Packet
from tools.mock_titan.bots import Bot, Players
from tools.mock_titan.control import ControlClient
from tools.mock_titan.engine import Event, Fill
from tools.mock_titan.lab import T0, Lab
from tools.mock_titan.wire import WireFrame

POLL_S = 0.02
WAIT_S = 0.001  # the longest a step waits for the TAP, or sleeps with the card on a fibre
REPLAY_BYTES = 128 << 10  # feed history per request


@dataclass(frozen=True)
class BotState:
    name: str
    kind: str
    enabled: bool
    rate_hz: float
    actions: int
    orders: int
    fills: int
    traded: int


class Venue(Protocol):
    @property
    def card(self) -> MockNic | None:
        """The card model; None when the card is real."""
        ...

    nic: Nic
    profile: Profile

    @property
    def cable(self) -> Pump | None:
        """The cable model; None when the card is real, as nothing is cabled here."""
        ...

    captured: list[Captured]  # the cable's copy of each frame; the runtime drains it
    start_ns: int  # the time the card's cycle counter counts from
    modelled: bool  # model time, not the wall clock

    @property
    def t(self) -> int: ...

    def step(self) -> list[Fill]:
        """Move the clock, the cable and the exchange; every fill since the last step."""
        ...

    def take_wire(self) -> list[WireFrame]:
        """The exchange's own capture of the wire since the last call (none in the lab)."""
        ...

    def bots(self) -> list[BotState]: ...

    def set_bot(self, name: str, enabled: bool | None, rate_hz: float | None) -> BotState: ...

    def enter(self, order_book_id: int, side: str, quantity: int, price: int, tif: int) -> None: ...

    def depth(self, order_book_id: int, side: str) -> list[tuple[int, int, int]]:
        """(price, quantity, orders) per level, best first, as deep as `book_depth`."""
        ...

    @property
    def book_depth(self) -> int | None:
        """How many levels `depth` gives: None for all of them."""
        ...

    def stats(self) -> dict[str, int]: ...

    def partner_rx_crc_errors(self) -> tuple[int | None, str]:
        """The partner's receive CRC errors, and where the figure comes from."""
        ...

    def ladder_seq(self) -> int | None:
        """The last feed message `depth` includes, or None if that is not known. A modelled venue
        is read at the same instant as the host book, so it never needs it."""
        ...

    def replay(self) -> Iterator[Packet]:
        """The feed from its first message, for a host book that joins late."""
        ...

    def close(self) -> None: ...


def _bot_state(b: Bot) -> BotState:
    s = b.stats
    return BotState(b.name, type(b).__name__, b.enabled, b.rate_hz, s.actions, s.orders, s.fills,
                    s.traded)  # fmt: skip


class LabVenue:
    """The lab in this process, on model time: each step is a millisecond."""

    modelled = True
    start_ns = T0
    book_depth = None

    def __init__(self, lab: Lab, players: Players) -> None:
        self.lab, self.players = lab, players
        self.card, self.nic, self.profile = lab.card, lab.nic, lab.profile
        self.cable, self.captured = lab.cable, lab.captured
        self._fills: list[Fill] = []
        lab.before_step.append(players.step)
        lab.exchange.listeners.append(self._on_events)

    @property
    def t(self) -> int:
        return self.lab.t

    def _on_events(self, events: list[Event]) -> None:
        self._fills += (e for e in events if isinstance(e, Fill))

    def step(self) -> list[Fill]:
        self.lab.step()
        fills, self._fills = self._fills, []
        return fills

    def take_wire(self) -> list[WireFrame]:
        return []

    def bots(self) -> list[BotState]:
        return [_bot_state(b) for b in self.players.bots.values()]

    def set_bot(self, name: str, enabled: bool | None, rate_hz: float | None) -> BotState:
        bot = self.players.bots[name]
        if enabled is not None:
            bot.enabled = enabled
        if rate_hz is not None:
            bot.rate_hz = rate_hz
        return _bot_state(bot)

    def enter(self, order_book_id: int, side: str, quantity: int, price: int, tif: int) -> None:
        self.players.enter(self.lab.t, order_book_id, side, quantity, price, tif)

    def depth(self, order_book_id: int, side: str) -> list[tuple[int, int, int]]:
        return self.lab.exchange.engine.books[order_book_id].depth(side)

    def stats(self) -> dict[str, int]:
        return asdict(self.lab.exchange.stats)

    def replay(self) -> Iterator[Packet]:
        return iter(())  # the host is cabled from the exchange's first message

    def partner_rx_crc_errors(self) -> tuple[int | None, str]:
        return self.cable.stats.rx_crc_errors, "the cable model"

    def ladder_seq(self) -> int | None:
        return None

    def close(self) -> None:
        pass


class _DaemonSide:
    """What a venue backed by the exchange daemon shares: its control client, the poll with its
    cursors, the bots, the orders, the books, the feed replay and the fills, on the wall clock."""

    modelled = False
    control: ControlClient

    def _attach(self, profile: Profile, nic: Nic, depth: int, clock: Callable[[], int]) -> None:
        self.clock = clock
        self.profile, self.nic = profile, nic
        apply_port_roles(self.nic, profile)
        self._t = self.start_ns = clock()
        self.book_depth = depth
        self.fills_lost = self.frames_lost = 0
        self._cursors = {"fills": 0, "frames": 0}
        self._last: dict[str, Any] = {}
        self._fills: list[Fill] = []
        self._wire: list[WireFrame] = []
        self._next_poll = 0

    def _start_polling(self) -> None:
        # the daemon kept the fills and frames of earlier runs: start from where it is now
        heads = self.control.call("poll", depth=0)
        self._cursors = {"fills": heads["fills_head"], "frames": heads.get("frames_head", 0)}
        self.poll()

    @property
    def t(self) -> int:
        return self._t

    def poll(self) -> None:
        """The daemon's books, bots and stats now, and its fills and frames since the last poll."""
        r = self.control.call("poll", depth=self.book_depth, **self._cursors)
        self._last = r
        self._fills += (Fill(**f) for f in r["fills"])
        self._wire += (
            WireFrame(s, t, out, bytes.fromhex(h)) for s, t, out, h in r.get("frames", [])
        )
        self.fills_lost += r["fills_lost"]
        self.frames_lost += r.get("frames_lost", 0)  # out of its ring before a poll took them
        self._cursors = {"fills": r["fills_next"], "frames": r.get("frames_next", 0)}
        self._next_poll = self._t + int(POLL_S * 1e9)

    def take_wire(self) -> list[WireFrame]:
        wire, self._wire = self._wire, []
        return wire

    def bots(self) -> list[BotState]:
        return [BotState(**b) for b in self._last["bots"]]

    def set_bot(self, name: str, enabled: bool | None, rate_hz: float | None) -> BotState:
        changes: dict[str, object] = {}
        if enabled is not None:
            changes["enabled"] = enabled
        if rate_hz is not None:
            changes["rate_hz"] = rate_hz
        self.control.call("bot", name=name, **changes)
        self.poll()
        return next(b for b in self.bots() if b.name == name)

    def enter(self, order_book_id: int, side: str, quantity: int, price: int, tif: int) -> None:
        self.control.call("order", order_book_id=order_book_id, side=side, quantity=quantity,
                          price=price, time_in_force=tif)  # fmt: skip

    def depth(self, order_book_id: int, side: str) -> list[tuple[int, int, int]]:
        return [(p, q, n) for p, q, n in self._last["books"][str(order_book_id)][side]]

    def stats(self) -> dict[str, int]:
        return {**self._last["stats"], "fills_lost": self.fills_lost,
                "frames_lost": self.frames_lost}  # fmt: skip

    def replay(self) -> Iterator[Packet]:
        at = 1
        while True:
            r = self.control.call("feed", **{"from": at, "max_bytes": REPLAY_BYTES})
            if not r["messages"]:
                return
            messages = tuple(bytes.fromhex(m) for m in r["messages"])
            yield Packet(r["session"], at, messages)
            at += len(messages)

    def ladder_seq(self) -> int | None:
        seq = self._last.get("feed_seq")
        return seq if isinstance(seq, int) else None

    def partner_rx_crc_errors(self) -> tuple[int | None, str]:
        iface = self._last.get("iface")
        if not iface:
            return None, "the exchange daemon has no capture interface"
        return iface["rx_crc_errors"], f"{iface['name']} statistics"


class DaemonVenue(_DaemonSide):
    """The exchange daemon at control socket `path`, cabled through its TAP, on the wall clock."""

    def __init__(
        self,
        path: str,
        profile: Profile,
        card: MockNic,
        depth: int,
        clock: Callable[[], int] = time.time_ns,
    ) -> None:
        self.control = ControlClient(path)
        self.fd = -1
        try:
            self.fd = self.control.take_tap()
            self.card = card
            self._attach(profile, Nic(card), depth, clock)
            self.captured: list[Captured] = []
            self.cable = Cable(card, 0, TapEnd(self.fd), lambda: self._t, [self.captured.append])
            self._start_polling()
        except BaseException:  # the TAP must not stay held: the next console could not take it
            self.close()
            raise

    def step(self) -> list[Fill]:
        # wait for the kernel only when the card has nothing to send itself
        select.select([self.fd], [], [], 0 if self.card.wire[0] else WAIT_S)
        self._t = max(self._t, self.clock())
        self.cable.pump()
        if self._t >= self._next_poll:
            self.poll()
        fills, self._fills = self._fills, []
        return fills

    def partner_rx_crc_errors(self) -> tuple[int | None, str]:
        return self.cable.stats.rx_crc_errors, "the cable model"

    def close(self) -> None:
        """Let go of the TAP and the control channel; again is a no-op."""
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        self.control.close()


class HwVenue(_DaemonSide):
    """The exchange daemon at control socket `path`, with the real card on the other end of the
    fibre. Nothing is cabled here: the card's frames reach the daemon over the wire, and the
    daemon's capture of that wire is the only record (`captured` stays empty)."""

    card = None
    cable = None

    def __init__(
        self,
        path: str,
        profile: Profile,
        nic: Nic,
        depth: int,
        clock: Callable[[], int] = time.time_ns,
    ) -> None:
        self.nic = nic  # its bus holds the card's vfio group: close() lets go of it
        try:
            self.control = ControlClient(path)
        except BaseException:
            self._let_go_of_the_card()
            raise
        self.captured: list[Captured] = []
        try:
            self._attach(profile, nic, depth, clock)
            self._start_polling()
        except BaseException:
            self.close()
            raise

    def step(self) -> list[Fill]:
        self._t = max(self._t, self.clock())
        if self._t >= self._next_poll:
            self.poll()
        elif not self.nic.rx_waiting(0):  # frames waiting: the runtime reads them at once
            time.sleep(WAIT_S)
        fills, self._fills = self._fills, []
        return fills

    def replay(self) -> Iterator[Packet]:
        """The card's ring filled while no console read it, and the frames it dropped since make
        a gap between those and the live feed: a gap disarms the rules. They go before the replay,
        which covers what they held, so the block's feed starts at the first live frame."""
        while self.nic.receive(0):
            pass
        return super().replay()

    def close(self) -> None:
        try:
            self.control.close()
        finally:
            self._let_go_of_the_card()

    def _let_go_of_the_card(self) -> None:
        close = getattr(self.nic.bus, "close", None)  # a real card's bus; a model has none
        if close is not None:
            close()
