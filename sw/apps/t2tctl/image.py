"""Checking a rule set against what the card and the market allow, and compiling it into the
block's tables (docs/t2tctl.md)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sw.book.market import Instrument
from sw.hal.t2t import (
    CREDIT_MAX,
    HEADER_BYTES,
    TAPS,
    TEMPLATE_BYTES,
    CamEntry,
    T2t,
    header_words,
    pack_bytes,
    word,
)
from sw.hal.t2t import Rule as RuleRow
from sw.proto import ouch, soupbintcp
from sw.proto.model import Value

from .ruleset import INT32_MAX, INT32_MIN, MODES, TYPES, U64_MAX, Globals, Rule, RuleSet

SIDE_BITS = {"B": 0b01, "S": 0b10}
U32_MAX = (1 << 32) - 1
TIME_IN_FORCE = (0, 3, 4)  # day, immediate or cancel, fill or kill
Framer = Callable[[bytes], bytes]  # a SoupBinTCP packet to the order frame on a flow


@dataclass(frozen=True)
class Problem:
    rule: str  # the rule's name, or "" for the whole set
    message: str

    def __str__(self) -> str:
        return f"{self.rule}: {self.message}" if self.rule else self.message


@dataclass(frozen=True)
class Card:
    """What the rules are checked against."""

    cam_entries: int = 64
    slots: int = 64
    flows_up: frozenset[int] = frozenset()  # flows the card owns, open for orders
    instruments: Mapping[int, Instrument] | None = None  # the directory; None skips the check

    @classmethod
    def of(
        cls, t2t: T2t, flows_up: frozenset[int], instruments: Mapping[int, Instrument] | None
    ) -> Card:
        """The block's own geometry."""
        return cls(t2t.cam_entries, t2t.slots, flows_up, instruments)


@dataclass(frozen=True)
class Entry:
    """One CAM entry as the card holds it; equal entries need no re-arming."""

    cam: list[int]
    rule: list[int]
    template: list[int]
    header: list[int]


@dataclass(frozen=True)
class Image:
    """Every table row of a rule set, and what goes beside the tables."""

    entries: tuple[Entry, ...]
    headers: Mapping[int, list[int]]
    confirmed: frozenset[int]  # flows in confirmed mode
    credits: tuple[int, ...]
    ruleset: RuleSet


def enter_order(order_book_id: int, rule: Rule) -> bytes:
    """The SoupBinTCP packet of a rule's order; its token is the card's to stamp."""
    o = rule.order
    values: dict[str, Value] = {
        "order_token": "", "order_book_id": order_book_id, "side": o.side,
        "quantity": o.quantity, "price": o.price, "time_in_force": o.time_in_force,
        "open_close": 0, "client_account": "", "customer_info": "", "exchange_info": "",
        "display_quantity": 0, "client_category": 1, "reserved_1": "",
    }  # fmt: skip
    return soupbintcp.encode("unsequenced_data", payload=ouch.encode("enter_order", values))


def _global_fields(g: Globals) -> dict[str, dict[str, int]]:
    """Each global register's fields, by the globals' names."""
    return {
        "ctrl": {"arm_all": int(g.arm_all), "deadline_margin": g.deadline_margin},
        "hb_timeout": {"hb_timeout": g.hb_timeout},
        "bucket_period": {"bucket_period": g.bucket_period},
        "poison_period": {"poison_period": g.poison_period},
        "limits": {
            "bucket_burst": g.bucket_burst,
            "poison_burst": g.poison_burst,
            "max_outstanding": g.max_outstanding,
            "disarm_ports": g.disarm_ports,
        },
    }


def _field(register: str, name: str) -> str:
    return "value" if name == register else name  # one-field registers name it "value"


def global_problems(g: Globals) -> list[str]:
    """Every global that does not fit its register field."""
    out = []
    for register, values in _global_fields(g).items():
        for name, value in values.items():
            try:
                word(register, **{_field(register, name): value})
            except ValueError:
                out.append(f"globals: {name} {value} does not fit its register")
    return out


def global_words(g: Globals) -> list[tuple[str, int]]:
    """The register writes for the globals; raises ValueError if one does not fit its field."""
    return [
        (register, word(register, **{_field(register, n): v for n, v in values.items()}))
        for register, values in _global_fields(g).items()
    ]


def validate(rules: RuleSet, card: Card) -> list[Problem]:
    problems: list[Problem] = []
    g = rules.globals
    problems += [Problem("", p) for p in global_problems(g)]
    if g.max_quantity < 0 or g.max_notional < 0:
        problems.append(Problem("", "globals: max_quantity and max_notional must not be negative"))
    capacity = min(card.cam_entries, card.slots)
    if len(rules.rules) > capacity:
        problems.append(Problem("", f"{len(rules.rules)} rules; the card holds {capacity}"))
    names = [r.name for r in rules.rules]
    for name in sorted({n for n in names if names.count(n) > 1}):
        problems.append(Problem(name, "the name is used twice"))
    modes: dict[int, str] = {}
    taken: dict[tuple[int, str], str] = {}  # (book, type): the first rule that takes it
    for r in rules.rules:

        def bad(message: str, r: Rule = r) -> None:
            problems.append(Problem(r.name, message))

        if not r.name:
            bad("a rule needs a name")
        if not 0 <= r.order_book_id <= U32_MAX:
            bad("order_book_id must be 32-bit")
        if not r.types or set(r.types) - set(TYPES):
            bad(f"types must be letters of {TYPES}")
        if not r.sides or set(r.sides) - set(SIDE_BITS):
            bad("sides must be letters of BS")
        if not INT32_MIN <= r.price_min <= r.price_max <= INT32_MAX:
            bad("prices must be 32-bit and price_min at most price_max")
        if not 0 <= r.quantity_min <= r.quantity_max <= U64_MAX:
            bad("quantities must be 64-bit and quantity_min at most quantity_max")
        if not 0 <= r.credits <= CREDIT_MAX:
            bad(f"credits must be 0 to {CREDIT_MAX}")
        if r.mode not in MODES:
            bad(f"mode must be one of {', '.join(MODES)}")
        elif modes.setdefault(r.flow, r.mode) != r.mode:
            bad(f"flow {r.flow} is {modes[r.flow]}: one mode per flow")
        # the card fires the first entry for the book whose rule takes the message's type
        for t in sorted(
            {t for t in r.types if taken.setdefault((r.order_book_id, t), r.name) != r.name}
        ):
            first, book = taken[(r.order_book_id, t)], r.order_book_id
            bad(
                f"rule {first} comes first on book {book} for type {t},"
                f" so this rule never fires on {t}"
            )
        if r.flow not in card.flows_up:
            bad(f"flow {r.flow} is not up on the card")
        o = r.order
        if o.side not in SIDE_BITS or o.time_in_force not in TIME_IN_FORCE:
            bad("the order needs side B or S and time_in_force 0, 3 or 4")
        if not 0 < o.quantity <= (g.max_quantity or U64_MAX):
            bad(f"order quantity {o.quantity} is outside 1 to {g.max_quantity or U64_MAX}")
        if not 0 < o.price <= INT32_MAX:
            bad("the order price must be positive")
        elif g.max_notional and o.quantity * o.price > g.max_notional:
            bad(f"order notional {o.quantity * o.price} is over {g.max_notional}")
        if card.instruments is not None:
            instrument = card.instruments.get(r.order_book_id)
            if instrument is None:
                bad(f"order book {r.order_book_id} is not in the directory")
            elif instrument.round_lot_size and o.quantity % instrument.round_lot_size:
                bad(f"quantity {o.quantity} is not in lots of {instrument.round_lot_size}")
    return problems


def compile_image(rules: RuleSet, framers: Mapping[int, Framer]) -> Image:
    """The tables for a rule set that passed `validate`. `framers` gives each flow's order frame.
    Rule i is CAM entry i and template slot i."""
    entries: list[Entry] = []
    headers: dict[int, list[int]] = {}
    for r in rules.rules:
        frame = framers[r.flow](enter_order(r.order_book_id, r))
        if len(frame) > HEADER_BYTES + TEMPLATE_BYTES:
            raise ValueError(f"{r.name}: a {len(frame)}-byte order does not fit a template")
        header = header_words(frame[:HEADER_BYTES], len(frame))
        if headers.setdefault(r.flow, header) != header:
            raise ValueError(f"{r.name}: its frame head differs from flow {r.flow}'s")
        row = RuleRow(
            type_mask=sum(1 << TAPS[ord(t)].bit for t in set(r.types)),
            side_mask=sum(SIDE_BITS[s] for s in set(r.sides)),
            price_min=r.price_min, price_max=r.price_max,
            quantity_min=r.quantity_min, quantity_max=r.quantity_max,
        )  # fmt: skip
        template = pack_bytes(frame[HEADER_BYTES:].ljust(TEMPLATE_BYTES, b"\0"), 48)
        cam = CamEntry(r.order_book_id, r.flow, len(entries)).words()
        entries.append(Entry(cam, row.words(), template, header))
    confirmed = frozenset(r.flow for r in rules.rules if r.mode == "confirmed")
    credits = tuple(r.credits for r in rules.rules)
    return Image(tuple(entries), headers, confirmed, credits, rules)
