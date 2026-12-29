"""Plain text frames, in display priority order."""

from __future__ import annotations

from bisect import bisect_left
from textwrap import wrap
from typing import Any

type View = dict[str, Any]


def _text(value: object) -> str:
    if value is None or value == "":
        return "-"
    # Console messages and rule names can contain control or double-width characters.
    return "".join(c if " " <= c <= "~" else "?" for c in str(value))


def _flag(value: object, yes: str = "yes", no: str = "no") -> str:
    if value is True:
        return yes
    return no if value is False else "-"


def _header(snap: View) -> str:
    return (
        f"t2ttop  mode={_text(snap.get('mode'))} executor={_text(snap.get('executor'))} "
        f"killed={_flag(snap.get('killed'))} "
        f"watchdog={_flag(snap.get('watchdog_expired'), 'EXPIRED', 'OK')} "
        f"heartbeat={_flag(snap.get('heartbeat'), 'on', 'off')}/{_text(snap.get('heartbeats'))} "
        f"frames={_text(snap.get('frames'))}"
    )


def _table(headings: str, rows: list[list[object]]) -> list[str]:
    titles = headings.split()
    if not rows:
        return [titles[0] + "  -"]
    data = [titles, *[[_text(v) for v in row] for row in rows]]
    widths = [max(map(len, column)) for column in zip(*data, strict=True)]
    return [" ".join(v.ljust(w) for v, w in zip(row, widths, strict=True)).rstrip() for row in data]


def _sessions(snap: View) -> list[str]:
    return _table(
        "Sessions User State Card Orders Live Trigger Fills HB",
        [
            [
                f"P{_text(s.get('partition'))}",
                s.get("username"),
                s.get("state"),
                _flag(s.get("on_card")),
                s.get("orders"),
                s.get("live"),
                s.get("by_trigger"),
                s.get("fills"),
                s.get("heartbeats_sent"),
            ]
            for s in snap.get("sessions") or []
        ],
    )


def _counts(counts: View) -> str:
    return " ".join(f"{_text(k)}={_text(v)}" for k, v in counts.items()) or "-"


def _instruments(snap: View, risk: View, rules: View, symbols: dict[int, str]) -> list[str]:
    live = rules.get("rules") or {}
    definitions = {r.get("name"): r for r in live.get("rules") or []}
    stats = rules.get("stats") or snap.get("rules") or []
    # The configured credits are the initial budget. RuleStats has the live balance.
    arm_all = risk.get("arm_all", (live.get("globals") or {}).get("arm_all"))
    blocked = (
        arm_all is False
        or risk.get("killed", snap.get("killed"))
        or risk.get("watchdog_expired", snap.get("watchdog_expired"))
    )
    rows = []
    for stat in stats:
        name = stat.get("name")
        book = definitions.get(name, {}).get("order_book_id")
        credits = stat.get("credits")
        state = "-"
        if blocked or credits == 0:
            state = "disarmed"
        elif credits:
            state = "armed"
        rows.append(
            [
                symbols.get(book),
                book,
                state,
                credits,
                name,
                stat.get("triggers"),
                stat.get("committed"),
                stat.get("poisoned"),
                _counts(dict(stat.get("stopped") or [])),
            ]
        )
    return _table("Instruments OBID State Credits Rule Triggers Committed Poisoned Stopped", rows)


def _disarms(risk: View, symbols: dict[int, str]) -> list[str]:
    # Repeated events for the same book and reason only need their latest sequence.
    latest: dict[tuple[int, str], str] = {}
    for event in reversed(risk.get("events") or []):
        book, reason = event.get("order_book_id"), event.get("reason")
        latest.setdefault((book, reason), _text(event.get("sequence")))
    if not latest:
        return ["Disarm reasons  -"]
    lines = ["Disarm reasons"]
    for (book, reason), seq in latest.items():
        target = f"{_text(symbols.get(book))} OBID={_text(book)}"
        if book == 0 and reason != "DISARM_STATE":
            target = "all"
        lines.append(f"  {target} {_text(reason)} seq={seq}")
    return lines


def _latency(latency: View, width: int) -> list[str]:
    lines = ["Latency (ns)"]
    for label, key in (
        ("Fire", "fire_ns"),
        ("Order out", "order_out_ns"),
        ("Wire tick-to-trade", "wire_tick_to_trade_ns"),
    ):
        spread = latency.get(key) or {}
        stats = " ".join(f"{k}={_text(spread.get(k))}" for k in ("p50", "p99", "max"))
        lines.append(f"  {label:18} {stats}")

    times = sorted(
        t
        for order in latency.get("orders") or []
        if isinstance(t := order.get("total_ns"), int) and t >= 0
    )
    if not times:
        return lines
    # Match the console's Spread.of indices, over just the orders on this page.
    n = len(times)
    lines.append(
        f"Host orders (ns)  p50={times[n // 2]} p99={times[n * 99 // 100]} max={times[-1]}"
    )
    lines.extend(_histogram(times, width))
    return lines


def _histogram(times: list[int], width: int) -> list[str]:
    """Bin sorted nanoseconds at 1, 2, 5 times each power of ten."""
    bins = []
    lower = start = 0
    decade = 1
    while lower <= times[-1]:
        for upper in (decade, 2 * decade, 5 * decade):
            if upper > times[0] and lower <= times[-1]:
                end = bisect_left(times, upper, start)
                bins.append((f"{lower / 1000:g}-<{upper / 1000:g} us", end - start))
                start = end
            lower = upper
        decade *= 10

    space = max(1, width - 21)
    scale = max(space, max(count for _, count in bins))
    lines = []
    for label, count in bins:
        bar = "#" * ((count * space + scale - 1) // scale)
        lines.append(f"  {label:13} {count:4} {bar}".rstrip())
    return lines


def _model_time(ns: int) -> str:
    seconds, ms = divmod(ns // 1_000_000, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours % 24:02}:{minutes:02}:{seconds:02}.{ms:03}"


def _events(snap: View, room: int) -> list[str]:
    actions, errors = snap.get("actions") or [], snap.get("errors") or []
    if not actions and not errors:
        return ["Event log  -"]
    # Errors have no timestamp. Keep the tail of each stream in its own order.
    error_count = min(len(errors), max((room + 1) // 2, room - len(actions)))
    action_count = min(len(actions), room - error_count)
    return [
        "Event log",
        *(f"  {_model_time(t)} {_text(msg)}" for t, msg in actions[len(actions) - action_count :]),
        *(f"  ERROR {_text(msg)}" for msg in errors[len(errors) - error_count :]),
    ]


def render(snapshot: View, telemetry: View, rules: View, width: int, height: int) -> list[str]:
    """Fit a frame to the terminal, leaving the lowest priority panels off the bottom."""
    if width <= 0 or height <= 0:
        return []
    risk = telemetry.get("risk") or {}
    symbols = {
        b["order_book_id"]: b.get("symbol")
        for b in snapshot.get("books") or []
        if "order_book_id" in b
    }
    counters = dict(snapshot.get("counters") or [])
    counters.update(telemetry.get("triggers") or {})
    lines = [
        *wrap(_header(snapshot), width, break_long_words=False),
        *_sessions(snapshot),
        *_instruments(snapshot, risk, rules, symbols),
        *_disarms(risk, symbols),
        *wrap("Trigger counters  " + _counts(counters), width, break_long_words=False),
        *_latency(telemetry.get("latency") or {}, width),
    ]
    if len(lines) < height:
        lines.extend(_events(snapshot, height - len(lines) - 1))
    return [line[:width] for line in lines[:height]]
