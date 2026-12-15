"""The strategy API: a strategy watches the market and says what the card should trade on.

A strategy gets every book update from the host's copy of the feed, and every fill of the card's
orders. Whenever it wants different rules it returns a new `RuleSet`; the runner validates it,
compiles it and applies it to the block (docs/strategy.md). The card does the trading: the
strategy only moves the limits, so its speed is not on the hot path.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Protocol

from sw.apps.t2tctl.control import Controller
from sw.apps.t2tctl.image import Card, Framer, Problem, compile_image, validate
from sw.apps.t2tctl.ruleset import Globals, Order, Rule, RuleSet
from sw.apps.t2tsession.session import Fill
from sw.book.market import MarketBook, Update

IOC = 3


class Strategy(Protocol):
    def on_update(self, update: Update, market: MarketBook) -> RuleSet | None:
        """A book update; a new rule set to trade on, or None to keep the current one."""
        ...

    def on_fill(self, fill: Fill, order_book_id: int) -> RuleSet | None:
        """A fill of one of the card's orders."""
        ...


@dataclass
class Book:
    """One book the example strategy trades, and its budget of orders."""

    order_book_id: int
    flow: int = 0
    edge: int = 0  # buy offers at least this far under the BBO mid
    quantity: int = 1
    orders: int = 1  # orders the card may send per trading phase; each sent uses one
    mode: str = "speculative"  # or "confirmed": no frame starts until the rule's fields are in


@dataclass
class BboLifter:
    """Buy any new offer at or under the BBO mid less an edge, re-centred as the BBO moves.

    A rule's credits are the book's budget; the runner applies with `keep_spent`, so a
    re-centred rule carries on with what the card has left. The rule re-arms when the book
    returns to continuous trading, which starts a new budget."""

    books: list[Book]
    globals: Globals = field(default_factory=lambda: Globals(arm_all=True))
    limits: dict[int, int] = field(default_factory=dict)  # by book, the limit traded on
    filled: dict[int, int] = field(default_factory=dict)  # by book, orders filled

    def on_update(self, update: Update, market: MarketBook) -> RuleSet | None:
        book = self._book(update.order_book_id)
        if book is None or not update.top_changed:
            return None
        bid, offer = market.top(book.order_book_id)
        if bid is None or offer is None:
            return None
        limit = (bid.price + offer.price) // 2 - book.edge
        if self.limits.get(book.order_book_id) == limit:
            return None
        self.limits[book.order_book_id] = limit
        return self.rules()

    def on_fill(self, fill: Fill, order_book_id: int) -> RuleSet | None:
        if self._book(order_book_id) is None:
            return None
        self.filled[order_book_id] = self.filled.get(order_book_id, 0) + 1
        return None  # the card took the credit when it sent the order: nothing to change

    def rules(self) -> RuleSet:
        rules = []
        for b in self.books:
            limit = self.limits.get(b.order_book_id)
            if limit is None or limit <= 0:
                continue
            order = Order("B", b.quantity, limit, IOC)
            name = f"lift-{b.order_book_id}"
            rule = Rule(name, b.order_book_id, order, flow=b.flow, types="A", sides="S")
            rules.append(replace(rule, price_max=limit, credits=b.orders, rearm=True, mode=b.mode))
        return RuleSet(tuple(rules), self.globals)

    def _book(self, order_book_id: int) -> Book | None:
        return next((b for b in self.books if b.order_book_id == order_book_id), None)


@dataclass
class Runner:
    """Feeds a strategy and puts its rule sets on the block.

    `card` says what the card can take at the moment (the flows it owns change with hand-offs).
    A refused rule set is kept in `refused` with the reasons, and the card carries on with the
    last one applied."""

    strategy: Strategy
    controller: Controller
    framers: Mapping[int, Framer]
    card: Callable[[], Card]
    applied: int = 0
    refused: list[tuple[RuleSet, list[Problem]]] = field(default_factory=list)

    def on_update(self, update: Update, market: MarketBook) -> None:
        self._put(self.strategy.on_update(update, market))
        self.controller.on_update(update, market)

    def on_fill(self, fill: Fill, order_book_id: int) -> None:
        self._put(self.strategy.on_fill(fill, order_book_id))

    def _put(self, rules: RuleSet | None) -> None:
        if rules is None:
            return
        problems = validate(rules, self.card())
        if problems:
            self.refused.append((rules, problems))
            return
        self.controller.apply(compile_image(rules, self.framers), keep_spent=True)
        self.applied += 1
