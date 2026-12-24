"""`python -m sw.apps.console --mock --self-test`: a console of its own on localhost, 10 s of
model time with the bots and the strategy's rules, then every endpoint and the stream checked.

It prints one line per check and returns 0 only if all of them pass.
"""

from __future__ import annotations

import http.client
import json
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from sw.apps.console.runtime import UNKILL_CONFIRM, Config
from sw.apps.console.server import Console, Server, make_server

PCAP_MAGIC = bytes.fromhex("4d3cb2a1")  # nanosecond pcap, little-endian
MODEL_SECONDS = 10
SPEED = 10.0
WALL_LIMIT = 120.0  # seconds
STREAM_LINES = 10_000  # far more than a snapshot event takes


class Failed(Exception):
    pass


def expect(ok: object, what: object) -> None:
    """A check that holds under `python -O` too."""
    if not ok:
        raise Failed(str(what))


class Client:
    def __init__(self, server: Server, token: str) -> None:
        self.port = server.server_address[1]
        self.token = token

    def _connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)

    def request(
        self, method: str, path: str, body: object = None, token: bool = True
    ) -> tuple[int, bytes]:
        conn = self._connect()
        headers = {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if token:
            headers["X-Token"] = self.token
        try:
            conn.request(method, path, None if body is None else json.dumps(body), headers)
            r = conn.getresponse()
            return r.status, r.read()
        finally:
            conn.close()

    def json(self, method: str, path: str, body: object = None) -> Any:
        status, data = self.request(method, path, body)
        expect(status == 200, f"{method} {path}: {status} {data[:200]!r}")
        return json.loads(data)

    def first_event(self) -> dict[str, Any]:
        """The stream's first event, which is a snapshot."""
        conn = self._connect()
        try:
            conn.request("GET", f"/api/stream?token={self.token}",
                         headers={"Host": f"127.0.0.1:{self.port}"})  # fmt: skip
            r = conn.getresponse()
            expect(r.status == 200, f"GET /api/stream: {r.status}")
            fields: dict[str, str] = {}
            for _ in range(STREAM_LINES):
                raw = r.readline()
                expect(raw, "the stream ended before its first event")
                line = raw.decode().rstrip("\r\n")
                if line == "" and "data" in fields:
                    expect(fields.get("event") == "snapshot", fields.get("event"))
                    return dict(json.loads(fields["data"]))
                if ": " in line and not line.startswith(":"):
                    key, value = line.split(": ", 1)
                    fields[key] = value
            raise Failed(f"no event in {STREAM_LINES} lines")
        finally:
            conn.close()


def checks(c: Client) -> list[tuple[str, Callable[[], None]]]:
    def page() -> None:
        status, data = c.request("GET", f"/?token={c.token}", token=False)
        expect(status == 200 and b"<title>SoupBinEngine" in data, f"the page: {status}")
        expect(c.request("GET", "/api/snapshot", token=False)[0] == 403, "no token, no snapshot")

    def snapshot() -> None:
        s = c.json("GET", "/api/snapshot")
        expect(all(x["state"] == "open" for x in s["sessions"]), s["sessions"])
        expect(all(b["match"] for b in s["books"]), "a host book differs from the exchange's")
        expect(s["trades"], "no trades")
        expect(not s["errors"], s["errors"])
        ex = dict(s["exchange"])
        clean = (ex["duplicate_tokens"], ex["throttle_breaches"], ex["malformed"]) == (0, 0, 0)
        expect(clean, ex)

    def stream() -> None:
        event = c.first_event()
        expect({"version", "sessions", "books", "rules"} <= set(event), sorted(event))

    def capture() -> None:
        rows = c.json("GET", "/api/capture?limit=1000")["rows"]
        protocols = {r["protocol"] for r in rows}
        expect({"itch", "ouch"} <= protocols, protocols)
        status, data = c.request("GET", "/api/capture.pcap?protocol=itch")
        expect(status == 200 and data[:4] == PCAP_MAGIC, f"the pcap: {status} {data[:4]!r}")

    def rules() -> None:
        view = c.json("GET", "/api/rules")
        expect(view["source"] == "strategy" and view["rules"]["rules"], view["source"])
        expect(sum(s["committed"] for s in view["stats"]) > 0, "the rules never committed")
        proposal = c.json("POST", "/api/rules/validate", {"rules": view["rules"]})["result"]
        expect(proposal["problems"] == [], proposal)  # changes: the strategy moves its limits

    def telemetry() -> None:
        t = c.json("GET", "/api/telemetry")
        expect(t["modelled"] and t["card"]["ports"][0]["up"], "port 0 down")
        expect(t["triggers"].get("COMMITTED", 0) > 0, t["triggers"])
        expect(t["latency"]["fire_ns"], "no fire latency")
        expect(t["latency"]["wire_tick_to_trade_ns"], "no wire latency")
        ours = [p for p in t["exchange"]["participants"] if p["ours"]]
        expect(ours and sum(p["fills"] for p in ours) > 0, "our accounts have no fills")
        expect(not t["risk"]["killed"] and not t["risk"]["watchdog_expired"], t["risk"])

    def kill() -> None:
        c.json("POST", "/api/kill", {})
        expect(c.json("GET", "/api/telemetry")["risk"]["killed"], "KILL did not set")
        c.json("POST", "/api/unkill", {"confirm": UNKILL_CONFIRM})
        expect(not c.json("GET", "/api/telemetry")["risk"]["killed"], "KILL did not clear")

    def controls() -> None:
        c.json("POST", "/api/heartbeat", {"on": True})
        c.json("POST", "/api/bot", {"name": "NOISE", "enabled": False})
        c.json("POST", "/api/bot", {"name": "NOISE", "enabled": True, "rate_hz": 5})
        c.json("POST", "/api/player_order",
               {"order_book_id": 7, "side": "S", "quantity": 1, "price": 999_999})  # fmt: skip
        order = {"partition": 0, "order_book_id": 7, "side": "B", "quantity": 1, "price": 1}
        token = c.json("POST", "/api/order", order)["result"]
        c.json("POST", "/api/cancel", {"partition": 0, "token": token})
        c.json("POST", "/api/disarm", {})
        c.json("POST", "/api/strategy", {"on": False})
        live = c.json("GET", "/api/rules")["rules"]
        c.json("PUT", "/api/rules", {"rules": live})
        c.json("PUT", "/api/rules/globals", {"globals": {"max_outstanding": 4}})
        c.json("POST", "/api/rules/rearm", {})
        c.json("POST", "/api/rules/topup", {"name": live["rules"][0]["name"], "credits": 1})
        view = c.json("GET", "/api/rules")
        expect(view["source"] == "fixed", view["source"])
        expect(view["rules"]["globals"]["max_outstanding"] == 4, "the globals did not apply")
        c.json("POST", "/api/strategy", {"on": True})

    def reset() -> None:  # last: it starts a new runtime
        c.json("POST", "/api/reset", {"seed": 2, "executor": "model"})
        expect(c.json("GET", "/api/snapshot")["sessions"], "no sessions after the reset")

    return [("page", page), ("snapshot", snapshot), ("stream", stream), ("capture", capture),
            ("rules", rules), ("telemetry", telemetry), ("kill", kill), ("controls", controls),
            ("reset", reset)]  # fmt: skip


def run(seconds: float = MODEL_SECONDS, speed: float = SPEED, seed: int = 1) -> int:
    console = Console(Config(seed=seed), speed)
    token = secrets.token_urlsafe(16)
    server = make_server(console, "127.0.0.1", 0, token)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        start = console.runtime.snapshot().t_ns
        deadline = time.monotonic() + WALL_LIMIT
        while console.runtime.snapshot().t_ns - start < seconds * 1e9:
            if time.monotonic() > deadline:
                print(f"FAIL run: {seconds} s of model time did not pass in {WALL_LIMIT} s")
                return 1
            time.sleep(0.1)
        print(f"ok   run: {seconds} s of model time with the bots and rules")
        failed = 0
        for name, check in checks(Client(server, token)):
            try:
                check()
                print(f"ok   {name}")
            except Exception as e:
                failed += 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
        print("self-test PASS" if not failed else f"self-test FAIL ({failed})", flush=True)
        return 1 if failed else 0
    finally:
        server.shutdown()
        server.server_close()
        console.close()
