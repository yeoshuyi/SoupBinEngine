"""The exchange's matching engine: price-time books per instrument, and the participants' positions.

Pure logic with no I/O and no clock of its own: every call takes the time in nanoseconds since the
epoch, and returns the events it caused in the order they happened. The ITCH publisher turns the
book events (`Added`, `Executed`, `Deleted`) into market data; the order server turns the
participant events (`Accepted`, `Rejected`, `Fill`, `Canceled`) into OUCH replies to their owners.

Matching is continuous: an incoming order trades against the other side best price first, oldest
first at a price, at the resting order's price. What is left rests on the book (day orders) or is
canceled (immediate-or-cancel). A replace takes the order off the book and enters the new one, so
it always loses its time priority.

`Accepted` comes first in an entry's events, before any matching; whether the order ended up on
the book is told by an `Added` with the same order ID later in the same list.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import IntEnum

DAY, IOC = 0, 3  # OUCH time_in_force values
SIDES = ("B", "S")


class RejectCode(IntEnum):
    UNKNOWN_BOOK = 1
    BAD_QUANTITY = 2
    BAD_PRICE = 3
    DUPLICATE_TOKEN = 4
    WRONG_PARTITION = 5
    BAD_SIDE = 6
    BAD_TIME_IN_FORCE = 7
    UNKNOWN_ORDER = 8
    THROTTLED = 9  # used by the order server
    BAD_TOKEN = 10


class CancelReason(IntEnum):
    USER = 1
    REPLACED = 2
    NOT_FILLED = 3  # the rest of an immediate-or-cancel order
    SESSION_END = 4


@dataclass(frozen=True)
class InstrumentSpec:
    order_book_id: int
    symbol: str
    decimals: int = 2
    round_lot: int = 1
    partition: int = 0


@dataclass
class Resting:
    order_id: int
    owner: str
    token: str
    order_book_id: int
    side: str
    price: int
    quantity: int
    ranking_ns: int


# Book events, published as ITCH.


@dataclass(frozen=True)
class Added:
    time_ns: int
    order_id: int
    order_book_id: int
    side: str
    price: int
    quantity: int
    position: int  # rank at its price, from 1


@dataclass(frozen=True)
class Executed:
    time_ns: int
    order_id: int
    order_book_id: int
    side: str
    quantity: int
    match_id: int


@dataclass(frozen=True)
class Deleted:
    time_ns: int
    order_id: int
    order_book_id: int
    side: str


# Participant events, answered in OUCH.


@dataclass(frozen=True)
class Accepted:
    time_ns: int
    owner: str
    token: str
    order_book_id: int
    side: str
    order_id: int
    quantity: int
    price: int
    time_in_force: int


@dataclass(frozen=True)
class Rejected:
    time_ns: int
    owner: str
    token: str
    code: RejectCode


@dataclass(frozen=True)
class Fill:
    time_ns: int
    owner: str
    token: str
    order_book_id: int
    side: str
    quantity: int
    price: int
    match_id: int
    aggressor: bool


@dataclass(frozen=True)
class Canceled:
    time_ns: int
    owner: str
    token: str
    order_book_id: int
    side: str
    order_id: int
    quantity: int  # what was left
    reason: CancelReason


Event = Added | Executed | Deleted | Accepted | Rejected | Fill | Canceled
BOOK_EVENTS = (Added, Executed, Deleted)


@dataclass
class Book:
    spec: InstrumentSpec
    levels: dict[str, dict[int, deque[Resting]]] = field(
        default_factory=lambda: {side: {} for side in SIDES}
    )

    def prices(self, side: str) -> list[int]:
        """Prices with resting orders, best first."""
        return sorted(self.levels[side], reverse=side == "B")

    def depth(self, side: str) -> list[tuple[int, int, int]]:
        """(price, quantity, orders) per level, best first."""
        return [
            (p, sum(o.quantity for o in self.levels[side][p]), len(self.levels[side][p]))
            for p in self.prices(side)
        ]

    def best(self, side: str) -> int | None:
        prices = self.prices(side)
        return prices[0] if prices else None


@dataclass
class Position:
    quantity: int = 0  # bought minus sold
    cash: int = 0  # in price ticks times quantity: sold minus bought
    traded: int = 0  # quantity bought plus sold


class Engine:
    def __init__(self, instruments: list[InstrumentSpec]) -> None:
        self.books = {i.order_book_id: Book(i) for i in instruments}
        if len(self.books) != len(instruments):
            raise ValueError("two instruments share an Order Book ID")
        self.orders: dict[tuple[str, str], Resting] = {}  # live orders by (owner, token)
        self.tokens: dict[str, set[str]] = {}  # every token an owner has used today
        self.positions: dict[str, dict[int, Position]] = {}
        self._next_order_id = 1
        self._next_match_id = 1

    def position(self, owner: str, order_book_id: int) -> Position:
        return self.positions.setdefault(owner, {}).setdefault(order_book_id, Position())

    def live_orders(self, owner: str) -> list[Resting]:
        return [o for (who, _), o in self.orders.items() if who == owner]

    # Orders

    def enter(
        self,
        now_ns: int,
        owner: str,
        token: str,
        order_book_id: int,
        side: str,
        quantity: int,
        price: int,
        time_in_force: int = DAY,
        partition: int | None = None,
    ) -> list[Event]:
        """A new order; `partition` is the session's, checked against the instrument's."""
        code = self._check(owner, token, order_book_id, side, quantity, price, partition)
        if code is None and time_in_force not in (DAY, IOC):
            code = RejectCode.BAD_TIME_IN_FORCE
        if code is not None:
            return [Rejected(now_ns, owner, token, code)]
        self.tokens.setdefault(owner, set()).add(token)
        order = Resting(
            self._order_id(), owner, token, order_book_id, side, price, quantity, now_ns
        )
        events: list[Event] = [
            Accepted(now_ns, owner, token, order_book_id, side, order.order_id, quantity, price,
                     time_in_force)
        ]  # fmt: skip
        events += self._match(now_ns, order)
        if order.quantity == 0:
            return events
        if time_in_force == IOC:
            events.append(
                Canceled(now_ns, owner, token, order_book_id, side, order.order_id,
                         order.quantity, CancelReason.NOT_FILLED)
            )  # fmt: skip
            return events
        level = self.books[order_book_id].levels[side].setdefault(price, deque())
        level.append(order)
        self.orders[(owner, token)] = order
        events.append(
            Added(now_ns, order.order_id, order_book_id, side, price, order.quantity, len(level))
        )
        return events

    def cancel(
        self, now_ns: int, owner: str, token: str, reason: CancelReason = CancelReason.USER
    ) -> list[Event]:
        """Cancels the rest of a live order; an unknown or finished token is ignored, as in OUCH."""
        order = self.orders.pop((owner, token), None)
        if order is None:
            return []
        level = self.books[order.order_book_id].levels[order.side]
        level[order.price].remove(order)
        if not level[order.price]:
            del level[order.price]
        return [
            Deleted(now_ns, order.order_id, order.order_book_id, order.side),
            Canceled(now_ns, owner, token, order.order_book_id, order.side, order.order_id,
                     order.quantity, reason),
        ]  # fmt: skip

    def replace(
        self,
        now_ns: int,
        owner: str,
        token: str,
        new_token: str,
        quantity: int,
        price: int,
        partition: int | None = None,
    ) -> list[Event]:
        old = self.orders.get((owner, token))
        if old is None:
            return [Rejected(now_ns, owner, new_token, RejectCode.UNKNOWN_ORDER)]
        code = self._check(
            owner, new_token, old.order_book_id, old.side, quantity, price, partition
        )
        if code is not None:
            return [Rejected(now_ns, owner, new_token, code)]
        events = self.cancel(now_ns, owner, token, CancelReason.REPLACED)
        return events + self.enter(
            now_ns, owner, new_token, old.order_book_id, old.side, quantity, price, DAY, partition
        )

    def cancel_all(self, now_ns: int, owner: str) -> list[Event]:
        """Everything an owner has on the book, as when its session ends."""
        events: list[Event] = []
        for order in self.live_orders(owner):
            events += self.cancel(now_ns, owner, order.token, CancelReason.SESSION_END)
        return events

    # Internals

    def _check(
        self,
        owner: str,
        token: str,
        order_book_id: int,
        side: str,
        quantity: int,
        price: int,
        partition: int | None,
    ) -> RejectCode | None:
        book = self.books.get(order_book_id)
        if book is None:
            return RejectCode.UNKNOWN_BOOK
        if partition is not None and partition != book.spec.partition:
            return RejectCode.WRONG_PARTITION
        if side not in SIDES:
            return RejectCode.BAD_SIDE
        if quantity <= 0 or quantity % book.spec.round_lot:
            return RejectCode.BAD_QUANTITY
        if not -(1 << 31) < price < 1 << 31:  # int32, and not the "no price" pattern
            return RejectCode.BAD_PRICE
        if not token:
            return RejectCode.BAD_TOKEN
        if token in self.tokens.get(owner, ()):
            return RejectCode.DUPLICATE_TOKEN
        return None

    def _order_id(self) -> int:
        self._next_order_id += 1
        return self._next_order_id - 1

    def _match(self, now_ns: int, order: Resting) -> list[Event]:
        book = self.books[order.order_book_id]
        other = "S" if order.side == "B" else "B"
        events: list[Event] = []
        while order.quantity:
            best = book.best(other)
            if best is None or (best > order.price if order.side == "B" else best < order.price):
                break
            level = book.levels[other][best]
            resting = level[0]
            quantity = min(order.quantity, resting.quantity)
            match_id = self._next_match_id
            self._next_match_id += 1
            resting.quantity -= quantity
            order.quantity -= quantity
            events += [
                Executed(now_ns, resting.order_id, order.order_book_id, other, quantity, match_id),
                Fill(now_ns, resting.owner, resting.token, order.order_book_id, other, quantity,
                     best, match_id, aggressor=False),
                Fill(now_ns, order.owner, order.token, order.order_book_id, order.side, quantity,
                     best, match_id, aggressor=True),
            ]  # fmt: skip
            self._book_trade(order.owner, order.order_book_id, order.side, quantity, best)
            self._book_trade(resting.owner, order.order_book_id, other, quantity, best)
            if resting.quantity == 0:
                level.popleft()
                del self.orders[(resting.owner, resting.token)]
                if not level:
                    del book.levels[other][best]
        return events

    def _book_trade(
        self, owner: str, order_book_id: int, side: str, quantity: int, price: int
    ) -> None:
        p = self.position(owner, order_book_id)
        sign = 1 if side == "B" else -1
        p.quantity += sign * quantity
        p.cash -= sign * quantity * price
        p.traded += quantity
