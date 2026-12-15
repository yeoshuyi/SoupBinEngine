"""The rule set: what the card trades on, as people write it (JSON) and as the tools pass it.

A rule arms one order book. When a tapped ITCH message for that book passes the rule's filters,
the card sends the rule's order on the rule's flow, up to `credits` times. Rules are tried in
order; the first one whose types take the message is the one that triggers.

    {
      "globals": {"arm_all": true, "max_quantity": 1000, ...},
      "rules": [
        {"name": "lift-sima", "order_book_id": 7, "flow": 0, "types": "A", "sides": "S",
         "price_max": 1001, "order": {"side": "B", "quantity": 1, "price": 1001,
         "time_in_force": 3}, "credits": 1}
      ]
    }
"""

from __future__ import annotations

import json
from dataclasses import MISSING, asdict, dataclass, field, fields
from typing import Any

from sw.hal.t2t import TAPS

INT32_MIN, INT32_MAX = -(1 << 31), (1 << 31) - 1
U64_MAX = (1 << 64) - 1
MODES = ("speculative", "confirmed")
TYPES = "".join(chr(t) for t in sorted(TAPS))


class RuleSetError(ValueError):
    pass


@dataclass(frozen=True)
class Order:
    """The OUCH Enter Order a rule sends; the card stamps its token."""

    side: str = "B"
    quantity: int = 1
    price: int = 0
    time_in_force: int = 3  # 3: immediate or cancel


@dataclass(frozen=True)
class Rule:
    name: str
    order_book_id: int
    order: Order
    flow: int = 0
    types: str = "AECDP"  # tapped message types that trigger
    sides: str = "BS"  # the message's side
    price_min: int = INT32_MIN
    price_max: int = INT32_MAX
    quantity_min: int = 0
    quantity_max: int = U64_MAX
    credits: int = 1  # orders it may commit before it disarms; 1 is one-shot
    mode: str = "speculative"  # or confirmed: wait for the fields the rule checks
    rearm: bool = False  # take credits back when the book returns to continuous trading


@dataclass(frozen=True)
class Globals:
    arm_all: bool = False
    deadline_margin: int = 2  # cycles
    hb_timeout: int = 0  # watchdog, in cycles; 0 is off
    bucket_period: int = 0  # cycles per token of a flow's bucket; 0 is off
    bucket_burst: int = 8
    poison_period: int = 161_130_000  # one poison a second
    poison_burst: int = 4
    max_outstanding: int = 0  # per flow; 0 is no cap
    disarm_ports: int = 0b01
    max_quantity: int = 0  # per order; 0 is no limit (checked here, not by the card)
    max_notional: int = 0  # quantity * price per order, in price units; 0 is no limit


@dataclass(frozen=True)
class RuleSet:
    rules: tuple[Rule, ...] = ()
    globals: Globals = field(default_factory=Globals)

    def to_json(self) -> str:
        return json.dumps(
            {"globals": asdict(self.globals), "rules": [asdict(r) for r in self.rules]}, indent=2
        )

    @classmethod
    def from_json(cls, text: str) -> RuleSet:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise RuleSetError(f"not JSON: {e}") from e
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: Any) -> RuleSet:
        top = _object(data, "the rule set", {"globals", "rules"})
        rules = top.get("rules", [])
        if not isinstance(rules, list):
            raise RuleSetError("rules must be a list")
        parsed = []
        for i, r in enumerate(rules):
            raw = dict(_object(r, f"rule {i}", {f.name for f in fields(Rule)}))
            if "order" not in raw:
                raise RuleSetError(f"rule {i}: order is required")
            raw["order"] = _build(Order, raw["order"], f"rule {i} order")
            parsed.append(_build(Rule, raw, f"rule {i}", skip=frozenset({"order"})))
        return cls(tuple(parsed), _build(Globals, top.get("globals", {}), "globals"))


def _object(data: Any, what: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RuleSetError(f"{what} must be an object")
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise RuleSetError(f"{what}: unknown keys {', '.join(unknown)}")
    return data


def _build[T](cls: type[T], data: Any, what: str, skip: frozenset[str] = frozenset()) -> T:
    """A dataclass from a JSON object. Each value must have its field's JSON type: the
    default's type, or the annotation's for a field without a default."""
    names = {f.name: f for f in fields(cls)}  # type: ignore[arg-type]
    raw = _object(data, what, set(names))
    for name, value in raw.items():
        f = names[name]
        if name in skip:
            continue
        expected = (
            type(f.default) if f.default is not MISSING else {"str": str, "int": int}[str(f.type)]
        )
        if type(value) is not expected:
            raise RuleSetError(f"{what}: {name} must be {expected.__name__}")
    missing = [
        n
        for n, f in names.items()
        if f.default is MISSING and f.default_factory is MISSING and n not in raw
    ]
    if missing:
        raise RuleSetError(f"{what}: {', '.join(missing)} required")
    return cls(**raw)
