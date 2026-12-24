"""Players inside the lab exchange: bots and manual orders the card can trade against.

Each bot trades under its own owner name, at its own rate, from its own seed:
- `MarketMaker` quotes a bid and an ask around a mid price that drifts. It re-quotes a side as soon
  as that side has traded away, and moves both sides when the mid moves.
- `Taker` sends immediate-or-cancel orders that hit the best bid or lift the best offer.
- `Noise` adds day orders around the mid and cancels its own at random.
- `Seller` offers inside the spread, a tick over the best bid, and leaves the offer resting.

A bot acts at times drawn from its seed (exponential gaps at its rate), and `Players.step(now)`
runs every action due by `now` in time order, at the time it was due. So a seeded run gives the
same orders, and the same market data byte for byte, however often `step` is called.
`Players.enter` and `Players.cancel` are orders typed by a person, under the owner `MANUAL`.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from tools.mock_titan.engine import DAY, IOC, Event, Fill, InstrumentSpec
from tools.mock_titan.exchange import Exchange
from tools.mock_titan.publisher import NS_PER_SECOND

MANUAL = "MANUAL"


@dataclass
class BotStats:
    actions: int = 0
    orders: int = 0
    fills: int = 0
    traded: int = 0


@dataclass
class Bot:
    name: str  # also the owner of its orders; at most 6 characters keeps tokens within 14
    instruments: list[InstrumentSpec]
    rate_hz: float = 10.0
    seed: int = 1
    enabled: bool = True
    stats: BotStats = field(default_factory=BotStats)

    def __post_init__(self) -> None:
        if not 0 < len(self.name) <= 6:
            raise ValueError("a bot's name is 1 to 6 characters")
        if self.rate_hz <= 0:
            raise ValueError("a bot's rate must be positive")
        self.rng = random.Random(self.seed)
        self.next_ns: int | None = None
        self._tokens = 0
        self.mids: dict[int, int] = {}  # shared by all the bots once they join Players
        self._check()

    def _check(self) -> None:
        pass

    def token(self) -> str:
        self._tokens += 1
        return f"{self.name}{self._tokens:08d}"

    def schedule(self, now_ns: int) -> None:
        self.next_ns = now_ns + max(1, int(self.rng.expovariate(self.rate_hz) * NS_PER_SECOND))

    def mid(self, spec: InstrumentSpec) -> int:
        return self.mids.setdefault(spec.order_book_id, 10_000)

    def act(self, now_ns: int, ex: Exchange) -> list[Event]:
        raise NotImplementedError

    def enter(
        self, now_ns: int, ex: Exchange, spec: InstrumentSpec, side: str, lots: int, price: int,
        time_in_force: int = DAY,
    ) -> list[Event]:  # fmt: skip
        self.stats.orders += 1
        return ex.engine.enter(
            now_ns, self.name, self.token(), spec.order_book_id, side,
            lots * spec.round_lot, price, time_in_force,
        )  # fmt: skip


@dataclass
class MarketMaker(Bot):
    spread: int = 2  # ticks from the mid to each quote
    lots: int = 5
    drift: float = 0.2  # chance per action that the mid moves a tick

    def _check(self) -> None:
        if self.spread < 1 or self.lots < 1:
            raise ValueError("a market maker needs a spread and a size of at least 1")

    def act(self, now_ns: int, ex: Exchange) -> list[Event]:
        spec = self.rng.choice(self.instruments)
        mid = self.mid(spec)
        events: list[Event] = []
        if self.rng.random() < self.drift:
            self.mids[spec.order_book_id] = mid = mid + self.rng.choice((-1, 1))
        quotes = {
            o.side: o
            for o in ex.engine.live_orders(self.name)
            if o.order_book_id == spec.order_book_id
        }
        wanted = {"B": mid - self.spread, "S": mid + self.spread}
        stale = [q for side, q in quotes.items() if q.price != wanted[side]]
        for quote in stale:  # both stale quotes go before either new one: never trade with itself
            events += ex.engine.cancel(now_ns, self.name, quote.token)
        for side, price in wanted.items():
            if side not in quotes or quotes[side] in stale:
                events += self.enter(now_ns, ex, spec, side, self.lots, price)
        return events


@dataclass
class Taker(Bot):
    max_lots: int = 3

    def _check(self) -> None:
        if self.max_lots < 1:
            raise ValueError("a taker's size must be at least 1")

    def act(self, now_ns: int, ex: Exchange) -> list[Event]:
        spec = self.rng.choice(self.instruments)
        side = self.rng.choice("BS")
        best = ex.engine.books[spec.order_book_id].best("S" if side == "B" else "B")
        if best is None:
            return []
        return self.enter(now_ns, ex, spec, side, self.rng.randint(1, self.max_lots), best, IOC)


@dataclass
class Noise(Bot):
    reach: int = 10  # ticks from the mid
    max_lots: int = 4
    cancel_share: float = 0.4

    def _check(self) -> None:
        if self.reach < 1 or self.max_lots < 1:
            raise ValueError("a noise trader's reach and size must be at least 1")

    def act(self, now_ns: int, ex: Exchange) -> list[Event]:
        mine = ex.engine.live_orders(self.name)
        if mine and self.rng.random() < self.cancel_share:
            return ex.engine.cancel(now_ns, self.name, self.rng.choice(mine).token)
        spec = self.rng.choice(self.instruments)
        side = self.rng.choice("BS")
        offset = self.rng.randint(1, self.reach)
        price = self.mid(spec) - offset if side == "B" else self.mid(spec) + offset
        return self.enter(now_ns, ex, spec, side, self.rng.randint(1, self.max_lots), price)


@dataclass
class Seller(Bot):
    """A seller in a hurry: it offers a tick over the best bid, inside the spread, and leaves
    the order resting. These are the offers a strategy that lifts cheap offers trades on."""

    max_lots: int = 2

    def _check(self) -> None:
        if self.max_lots < 1:
            raise ValueError("a seller's size must be at least 1")

    def act(self, now_ns: int, ex: Exchange) -> list[Event]:
        spec = self.rng.choice(self.instruments)
        book = ex.engine.books[spec.order_book_id]
        bid, offer = book.best("B"), book.best("S")
        if bid is None or offer is None or offer - bid < 2:
            return []  # no room inside the spread
        return self.enter(now_ns, ex, spec, "S", self.rng.randint(1, self.max_lots), bid + 1)


class Players:
    def __init__(self, exchange: Exchange, bots: list[Bot], start_ns: int) -> None:
        names = {b.name for b in bots}
        taken = {MANUAL, *exchange.accounts}  # an owner name is a book of positions and replies
        if len(names) != len(bots) or names & taken:
            raise ValueError(f"bot names must be unique and not one of {sorted(taken)}")
        self.exchange = exchange
        self.bots = {b.name: b for b in bots}
        self.mids: dict[int, int] = {}  # one mid per instrument, for every bot
        self._manual_tokens = 0
        for bot in bots:
            bot.mids = self.mids
            bot.schedule(start_ns)

    def step(self, now_ns: int) -> None:
        """Every bot action due by `now_ns`, in time order."""
        while True:
            due = [b for b in self.bots.values() if b.next_ns is not None and b.next_ns <= now_ns]
            if not due:
                return
            bot = min(due, key=lambda b: (b.next_ns, b.name))
            at = bot.next_ns
            assert at is not None
            bot.schedule(at)
            if bot.enabled:
                bot.stats.actions += 1
                self._apply(bot.act(at, self.exchange))

    def _apply(self, events: list[Event]) -> None:
        for e in events:
            if isinstance(e, Fill) and e.owner in self.bots:
                stats = self.bots[e.owner].stats
                stats.fills += 1
                stats.traded += e.quantity
        self.exchange.apply(events)

    def set_mid(self, order_book_id: int, price: int) -> None:
        """Where the bots centre their orders on an instrument."""
        self.mids[order_book_id] = price

    def enter(
        self, now_ns: int, order_book_id: int, side: str, quantity: int, price: int,
        time_in_force: int = DAY,
    ) -> list[Event]:  # fmt: skip
        """A manual order; returns its events (they are applied too)."""
        self._manual_tokens += 1
        events = self.exchange.engine.enter(
            now_ns, MANUAL, f"MANUAL{self._manual_tokens:08d}", order_book_id, side, quantity,
            price, time_in_force,
        )  # fmt: skip
        self.exchange.apply(events)
        return events

    def cancel(self, now_ns: int, token: str) -> list[Event]:
        events = self.exchange.engine.cancel(now_ns, MANUAL, token)
        self.exchange.apply(events)
        return events


def standard_bots(specs: list[InstrumentSpec], seed: int) -> list[Bot]:
    """The other players the lab and the daemon run: a market maker, a taker, noise, and a seller
    of cheap offers, each from its own seed."""
    return [
        MarketMaker("MM", specs, rate_hz=20, seed=seed),
        Taker("TAKER", specs, rate_hz=2, seed=seed + 1),
        Noise("NOISE", specs, rate_hz=10, seed=seed + 2),
        Seller("SELLER", specs, rate_hz=1, seed=seed + 3),
    ]
