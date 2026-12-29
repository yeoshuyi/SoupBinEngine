"""Frames built from the same JSON shapes as the console's three GETs."""

from __future__ import annotations

from typing import Any

import pytest

from .render import render

SNAPSHOT = {
    "mode": "mock", "executor": "host", "killed": False, "watchdog_expired": False,
    "heartbeat": True, "heartbeats": 43, "frames": 123,
    "sessions": [
        {"partition": 0, "username": "TRADER", "state": "open", "on_card": True,
         "orders": 9, "live": 3, "by_trigger": 7, "fills": 4, "heartbeats_sent": 16}
    ],
    "books": [{"order_book_id": 99, "symbol": "D05"}, {"order_book_id": 7, "symbol": "U11"}],
    "rules": [
        {"name": "lift", "credits": 8, "triggers": 10, "committed": 7, "poisoned": 1,
         "stopped": [["BUSY", 2]]},
        {"name": "sell", "credits": 0, "triggers": 1, "committed": 1, "poisoned": 0,
         "stopped": []},
    ],
    "counters": [["COMMITTED", 8], ["BUSY", 2]],
    "actions": [[1_798_675_200_338_000_000, "started"], [1_798_678_923_456_999_999, "rearmed"]],
    "errors": ["first failure", "second failure"],
}  # fmt: skip
RULES = {
    "rules": {
        "globals": {"arm_all": True},
        "rules": [{"name": "sell", "order_book_id": 7}, {"name": "lift", "order_book_id": 99}],
    }
}
TELEMETRY = {
    "risk": {"events": [{"order_book_id": 7, "reason": "DISARM_STATE", "sequence": 21}]},
    "triggers": {"FIRED": 9},
    "latency": {"orders": [{"total_ns": 1234}]},
}


def test_all_panels() -> None:
    lines = render(SNAPSHOT, TELEMETRY, RULES, 100, 40)
    assert (
        lines[0]
        == "t2ttop  mode=mock executor=host killed=no watchdog=OK heartbeat=on/43 frames=123"
    )
    rows = [" ".join(line.split()) for line in lines]
    assert "P0 TRADER open yes 9 3 7 4 16" in rows
    assert "D05 99 armed 8 lift 10 7 1 BUSY=2" in rows
    assert "U11 7 disarmed 0 sell 1 1 0 -" in rows
    assert any("U11" in row and "DISARM_STATE" in row and "21" in row for row in rows)
    assert any("COMMITTED=8" in row and "BUSY=2" in row and "FIRED=9" in row for row in rows)
    assert any("p50=1234" in row for row in rows)
    assert lines[-4:] == [
        "  00:00:00.338 started",
        "  01:02:03.456 rearmed",
        "  ERROR first failure",
        "  ERROR second failure",
    ]


@pytest.mark.parametrize("risk", [{"arm_all": False}, {"killed": True}, {"watchdog_expired": True}])
def test_global_gates_and_live_stats(risk: dict[str, bool]) -> None:
    rules = {**RULES, "stats": [{"name": "lift", "credits": 3}]}
    lines = render(SNAPSHOT, {"risk": risk}, rules, 100, 40)
    assert any("D05 99 disarmed 3 lift" in " ".join(line.split()) for line in lines)


def test_latency_uses_each_reported_percentile() -> None:
    latency: dict[str, Any] = {
        "fire_ns": {"count": 200, "min": 90, "p50": 100, "p99": 130, "max": 140},
        "order_out_ns": None,
        "wire_tick_to_trade_ns": {"count": 200, "min": 0, "p50": 1, "p99": 2, "max": 3},
        "orders": [],
    }
    lines = render({}, {"latency": latency}, {}, 80, 30)
    assert [" ".join(line.split()) for line in lines if "p50=" in line] == [
        "Fire p50=100 p99=130 max=140",
        "Order out p50=- p99=- max=-",
        "Wire tick-to-trade p50=1 p99=2 max=3",
    ]


def test_histogram_uses_recent_totals_and_console_percentile_indices() -> None:
    times = [999, 1000, 1999, 2000, 4999, 5000, 5010, 9999, 10000, 19000]
    latency: dict[str, Any] = {
        "orders": [{"total_ns": t} for t in reversed(times)] + [{}, {"total_ns": None}],
        "order_ns": {"total": {"p50": 55}},
    }
    lines = render({}, {"latency": latency}, {}, 80, 30)
    i = lines.index("Host orders (ns)  p50=5000 p99=19000 max=19000")
    assert [" ".join(row.split()) for row in lines[i + 1 : -1]] == [
        "0.5-<1 us 1 #",
        "1-<2 us 2 ##",
        "2-<5 us 2 ##",
        "5-<10 us 3 ###",
        "10-<20 us 2 ##",
    ]
    latency["orders"] = [{"total_ns": t} for t in range(200)]
    lines = render({}, {"latency": latency}, {}, 80, 30)
    assert "Host orders (ns)  p50=100 p99=198 max=199" in lines
    assert "0-<0.001 us 1 #" in [" ".join(row.split()) for row in lines]
    assert " ".join(lines[-2].split()) == "0.1-<0.2 us 100 " + "#" * 59


def test_priority_and_latest_events_on_resize() -> None:
    full = render(SNAPSHOT, TELEMETRY, RULES, 100, 40)
    titles = [
        "t2ttop",
        "Sessions",
        "Instruments",
        "Disarm reasons",
        "Trigger counters",
        "Latency",
        "Event log",
    ]
    starts = [next(i for i, line in enumerate(full) if line.startswith(t)) for t in titles]
    assert starts == sorted(starts)
    for height in starts[1:]:
        assert render(SNAPSHOT, TELEMETRY, RULES, 100, height) == full[:height]
    short = render(SNAPSHOT, TELEMETRY, RULES, 100, starts[-1] + 3)
    assert short[-2:] == ["  01:02:03.456 rearmed", "  ERROR second failure"]


def test_limits_and_terminal_control_characters() -> None:
    for width in (0, 1, 13, 42, 80):
        for height in (0, 1, 2, 7, 24):
            lines = render(SNAPSHOT, TELEMETRY, RULES, width, height)
            assert len(lines) <= height
            assert all(len(line) <= width for line in lines)
    lines = render({"errors": ["bad\n\t\x1b[31m界"]}, {}, {}, 80, 30)
    assert all(line.isascii() and line.isprintable() for line in lines)


def test_empty_views() -> None:
    lines = render(
        {"sessions": [], "errors": [], "books": []},
        {"latency": {}},
        {"rules": None, "stats": []},
        100,
        30,
    )
    assert lines == [
        "t2ttop  mode=- executor=- killed=- watchdog=- heartbeat=-/- frames=-",
        "Sessions  -",
        "Instruments  -",
        "Disarm reasons  -",
        "Trigger counters  -",
        "Latency (ns)",
        "  Fire               p50=- p99=- max=-",
        "  Order out          p50=- p99=- max=-",
        "  Wire tick-to-trade p50=- p99=- max=-",
        "Event log  -",
    ]


def test_busy_console_keeps_large_counts_readable_at_80_columns() -> None:
    snap = {**SNAPSHOT, "frames": 87654321, "watchdog_expired": True}
    triggers = {"DISARM_SESSION": 345, "NO_CREDIT": 123, "DISARM_LINK": 1, "FIRED": 456}
    lines = render(snap, {"triggers": triggers}, RULES, 80, 24)
    assert any("frames=87654321" in line for line in lines)
    assert any("BUSY=2" in line for line in lines)
    assert any("DISARM_LINK=1" in line for line in lines)
    assert all(len(line) <= 80 for line in lines)


def test_latest_disarm_per_book_and_reason() -> None:
    events = [
        {"reason": "DISARM_STATE", "sequence": 11, "order_book_id": 7},
        {"reason": "DISARM_STATE", "sequence": 12, "order_book_id": 99},
        {"reason": "DISARM_STATE", "sequence": 13, "order_book_id": 7},
    ]
    lines = render(SNAPSHOT, {"risk": {"events": events}}, RULES, 100, 40)
    assert [line for line in lines if "DISARM_STATE" in line] == [
        "  U11 OBID=7 DISARM_STATE seq=13",
        "  D05 OBID=99 DISARM_STATE seq=12",
    ]


def test_global_disarm_and_book_zero() -> None:
    events = [
        {"reason": "DISARM_STATE", "sequence": 7, "order_book_id": 0},
        {"reason": "DISARM_LINK", "sequence": 8, "order_book_id": 0},
    ]
    lines = render(SNAPSHOT, {"risk": {"events": events}}, RULES, 100, 40)
    assert [line for line in lines if "DISARM_" in line] == [
        "  all DISARM_LINK seq=8",
        "  - OBID=0 DISARM_STATE seq=7",
    ]


def test_event_log_shares_rows_and_gives_the_odd_row_to_errors() -> None:
    snap = {
        "actions": [[0, "a"], [1_000_000_000, "b"], [2_000_000_000, "c"]],
        "errors": ["x", "y", "z"],
    }
    height = render(snap, {}, {}, 100, 40).index("Event log") + 1
    assert render(snap, {}, {}, 100, height + 3)[height:] == [
        "  00:00:02.000 c",
        "  ERROR y",
        "  ERROR z",
    ]
    assert render({**snap, "errors": ["z"]}, {}, {}, 100, height + 4)[height:] == [
        "  00:00:00.000 a",
        "  00:00:01.000 b",
        "  00:00:02.000 c",
        "  ERROR z",
    ]
    assert render({**snap, "actions": []}, {}, {}, 100, height + 3)[height:] == [
        "  ERROR x",
        "  ERROR y",
        "  ERROR z",
    ]
