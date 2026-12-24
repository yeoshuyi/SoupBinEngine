"""The rules editor's view of a rule set: what a proposed set changes against the live one.

Rules are matched by name. A rule only in one set is added or removed; a rule in both lists each
field whose value differs. Globals are compared field by field under the name "globals".
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from sw.apps.t2tctl.image import Problem
from sw.apps.t2tctl.ruleset import RuleSet

GLOBALS = "globals"


@dataclass(frozen=True)
class Change:
    rule: str  # a rule's name, or "globals"
    change: str  # "added", "removed" or "changed"
    field: str = ""  # for "changed": e.g. "credits" or "order.price"
    old: object = None
    new: object = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _flat(values: dict[str, object], prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in values.items():
        if isinstance(v, dict):
            out.update(_flat(v, f"{prefix}{k}."))
        else:
            out[prefix + k] = v
    return out


def _fields(rule: str, old: dict[str, object], new: dict[str, object]) -> list[Change]:
    a, b = _flat(old), _flat(new)
    return [Change(rule, "changed", k, a.get(k), b.get(k)) for k in a | b if a.get(k) != b.get(k)]


def diff(live: RuleSet | None, proposed: RuleSet) -> list[Change]:
    """What applying `proposed` changes, against `live` (None: no rules yet)."""
    before = {} if live is None else {r.name: asdict(r) for r in live.rules}
    after = {r.name: asdict(r) for r in proposed.rules}
    changes = [Change(name, "removed") for name in before if name not in after]
    for name, rule in after.items():
        if name not in before:
            changes.append(Change(name, "added"))
        else:
            changes += _fields(name, before[name], rule)
    old_globals = asdict(live.globals) if live is not None else asdict(RuleSet().globals)
    return changes + _fields(GLOBALS, old_globals, asdict(proposed.globals))


def problem_dict(p: Problem) -> dict[str, str]:
    return {"rule": p.rule, "message": p.message}
