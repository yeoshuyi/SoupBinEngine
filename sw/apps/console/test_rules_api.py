"""Tests of the rules editor's API, on localhost with the runtime in mock mode."""

from __future__ import annotations

from typing import Any

import pytest

from sw.apps.console.rules import Change, diff
from sw.apps.console.runtime import (
    ApplyRules,
    Config,
    ConsoleError,
    GetRules,
    Rearm,
    RulesView,
    Runtime,
    SetStrategy,
)
from sw.apps.console.server import Server
from sw.apps.console.test_server import call, runtime, server
from sw.apps.t2tctl.ruleset import Globals, Order, Rule, RuleSet
from sw.hal.t2t import CREDIT_MAX

__all__ = ["server"]  # the fixture

QUIET: dict[str, Any] = {  # an ask at 1 or under never comes, so its credits stay as set
    "name": "quiet", "order_book_id": 7, "types": "A", "sides": "S", "price_max": 1,
    "credits": 3, "order": {"side": "B", "quantity": 1, "price": 1, "time_in_force": 3},
}  # fmt: skip


def rules_of(*rules: dict[str, Any], **globals: Any) -> dict[str, Any]:
    return {"rules": list(rules), "globals": {"arm_all": True, **globals}}


def live(srv: Server) -> dict[str, Any]:
    status, body = call(srv, "GET", "/api/rules")
    assert status == 200 and isinstance(body, dict), body
    return body


def credits(srv: Server) -> dict[str, int]:
    return {s["name"]: s["credits"] for s in live(srv)["stats"]}


def put(srv: Server, path: str, body: object) -> tuple[int, Any]:
    return call(srv, "PUT", path, body)


def post(srv: Server, path: str, body: object) -> tuple[int, Any]:
    return call(srv, "POST", path, body)


def test_the_strategy_owns_the_rules_at_first(server: Server) -> None:
    view = live(server)
    assert view["source"] == "strategy" and view["rules"]["rules"]
    assert {s["name"] for s in view["stats"]} == {r["name"] for r in view["rules"]["rules"]}
    assert set(view["stats"][0]) >= {"credits", "triggers", "committed", "poisoned"}
    for path, body in (("/api/rules/rearm", {}), ("/api/rules/topup", {"name": "x", "credits": 1})):
        status, answer = post(server, path, body)
        assert status == 409 and "strategy" in answer["error"]
    status, answer = put(server, "/api/rules/globals", {"globals": {"poison_burst": 2}})
    assert status == 409 and "strategy" in answer["error"]


def test_validate_shows_problems_and_changes_and_applies_nothing(server: Server) -> None:
    assert post(server, "/api/strategy", {"on": False})[0] == 200  # it would move its limits
    before = live(server)
    status, answer = post(server, "/api/rules/validate", {"rules": rules_of(QUIET)})
    assert status == 200 and answer["ok"]
    proposal = answer["result"]
    assert proposal["problems"] == []
    kinds = {(c["rule"], c["change"]) for c in proposal["changes"]}
    assert ("quiet", "added") in kinds
    assert all((r["name"], "removed") in kinds for r in before["rules"]["rules"])
    bad = {**QUIET, "flow": 7}
    status, answer = post(server, "/api/rules/validate", {"rules": rules_of(bad)})
    problems = answer["result"]["problems"]
    assert status == 200 and problems and problems[0]["rule"] == "quiet"
    assert "flow" in problems[0]["message"]
    after = live(server)
    assert (after["source"], after["rules"]) == (before["source"], before["rules"])  # unchanged


def test_apply_shows_the_set_live_and_a_refusal_changes_nothing(server: Server) -> None:
    status, _ = put(server, "/api/rules", {"rules": rules_of(QUIET)})
    assert status == 200
    view = live(server)
    assert view["source"] == "fixed" and [r["name"] for r in view["rules"]["rules"]] == ["quiet"]
    assert credits(server) == {"quiet": 3}
    status, answer = put(server, "/api/rules", {"rules": rules_of({**QUIET, "credits": 999})})
    assert status == 409 and answer["problems"][0] == {
        "rule": "quiet", "message": f"credits must be 0 to {CREDIT_MAX}"
    }  # fmt: skip
    assert live(server)["rules"] == view["rules"]
    moved = {**QUIET, "order": {**QUIET["order"], "price": 2}, "price_max": 2}
    status, answer = post(server, "/api/rules/validate", {"rules": rules_of(moved)})
    changes = {(c["rule"], c["field"]): (c["old"], c["new"]) for c in answer["result"]["changes"]}
    assert changes == {("quiet", "order.price"): (1, 2), ("quiet", "price_max"): (1, 2)}
    assert call(server, "PUT", "/api/rules", {"rules": {"bogus": 1}})[0] == 400


def test_top_up_and_re_arm_reach_only_the_rule_named(server: Server) -> None:
    other = {**QUIET, "name": "other", "order_book_id": 9, "credits": 4}
    assert put(server, "/api/rules", {"rules": rules_of(QUIET, other)})[0] == 200
    assert post(server, "/api/rules/topup", {"name": "other", "credits": 5})[0] == 200
    assert credits(server) == {"quiet": 3, "other": 9}
    assert post(server, "/api/rules/topup", {"name": "other", "credits": CREDIT_MAX - 9})[0] == 200
    assert credits(server) == {"quiet": 3, "other": CREDIT_MAX}  # up to the card's limit
    status, answer = post(server, "/api/rules/topup", {"name": "quiet", "credits": CREDIT_MAX})
    assert status == 409 and str(CREDIT_MAX) in answer["error"]
    assert credits(server) == {"quiet": 3, "other": CREDIT_MAX}
    assert post(server, "/api/rules/topup", {"name": "nope", "credits": 1})[0] == 409
    assert post(server, "/api/rules/topup", {"name": "quiet", "credits": 0})[0] == 400
    assert post(server, "/api/disarm", {})[0] == 200
    assert post(server, "/api/rules/rearm", {"names": ["other"]})[0] == 200
    assert credits(server) == {"quiet": 0, "other": 4}  # what it is configured with
    assert post(server, "/api/rules/rearm", {})[0] == 200  # every rule
    assert credits(server) == {"quiet": 3, "other": 4}
    assert post(server, "/api/rules/rearm", {"names": ["nope"]})[0] == 409
    for names in ([], "quiet", [1]):
        assert post(server, "/api/rules/rearm", {"names": names})[0] == 400


def test_the_source_stays_with_who_set_the_rules(server: Server) -> None:
    assert post(server, "/api/strategy", {"on": False})[0] == 200
    assert live(server)["source"] == "strategy"  # its rules, disarmed
    assert put(server, "/api/rules", {"rules": rules_of(QUIET)})[0] == 200
    assert live(server)["source"] == "fixed"
    assert post(server, "/api/strategy", {"on": True})[0] == 200
    assert live(server)["source"] == "strategy"


def test_no_rules_and_an_empty_re_arm() -> None:
    rt = Runtime(Config(seed=3))
    rt.controller.image = None
    ticket = rt.submit(GetRules())
    rt.run(0.002)
    view = ticket.wait()
    assert isinstance(view, RulesView) and view.source == "none" and view.rules is None
    rt.submit(SetStrategy(False))
    rt.submit(ApplyRules(RuleSet.from_dict(rules_of(QUIET))))
    ticket = rt.submit(Rearm(()))
    rt.run(0.002)
    with pytest.raises(ConsoleError, match="name a rule"):
        ticket.wait()


def test_get_rules_answers_while_the_runtime_is_stopped(server: Server) -> None:
    runtime(server).stop()
    try:
        status, answer = call(server, "GET", "/api/rules")
        assert status == 409 and isinstance(answer, dict) and answer["error"]
    finally:
        runtime(server).start(10)


def test_the_globals_editor(server: Server) -> None:
    assert put(server, "/api/rules", {"rules": rules_of(QUIET)})[0] == 200
    assert put(server, "/api/rules/globals", {"globals": {"poison_burst": 2}})[0] == 200
    g = live(server)["rules"]["globals"]
    assert g["poison_burst"] == 2 and g["hb_timeout"] == runtime(server).watchdog
    assert g["arm_all"] is True  # a field not named is kept
    assert [r["name"] for r in live(server)["rules"]["rules"]] == ["quiet"]  # rules kept
    status, answer = put(server, "/api/rules/globals", {"globals": {"hb_timeout": 10}})
    assert status == 409 and "heartbeat" in answer["problems"][0]["message"]
    assert live(server)["rules"]["globals"]["poison_burst"] == 2
    for bad in ({"nope": 1}, {}, "x", {"poison_burst": "two"}):
        assert put(server, "/api/rules/globals", {"globals": bad})[0] == 400


def test_put_only_for_the_rules_and_with_the_token(server: Server) -> None:
    assert put(server, "/api/kill", {})[0] == 405
    assert call(server, "PUT", "/api/rules", {"rules": rules_of(QUIET)}, token=None)[0] == 403
    assert call(server, "GET", "/api/rules", token=None)[0] == 403
    assert not runtime(server).controller.t2t.killed


def test_diff_names_each_change() -> None:
    a = Rule("a", 7, Order(price=5))
    b = Rule("b", 9, Order())
    live = RuleSet((a, b), Globals(poison_burst=4))
    proposed = RuleSet((Rule("a", 7, Order(price=6), credits=2), Rule("c", 7, Order())),
                       Globals(poison_burst=2))  # fmt: skip
    assert sorted(diff(live, proposed), key=lambda c: (c.rule, c.field)) == [
        Change("a", "changed", "credits", 1, 2),
        Change("a", "changed", "order.price", 5, 6),
        Change("b", "removed"),
        Change("c", "added"),
        Change("globals", "changed", "poison_burst", 4, 2),
    ]
    assert diff(None, RuleSet()) == []
