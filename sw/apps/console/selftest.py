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

from sw.apps.console.runtime import Config
from sw.apps.console.server import Console, Server, make_server

PCAP_MAGIC = bytes.fromhex("4d3cb2a1")  # nanosecond pcap, little-endian
MODEL_SECONDS = 10
SPEED = 10.0
WALL_LIMIT = 120.0  # seconds


class Client:
    def __init__(self, server: Server, token: str) -> None:
        self.port = server.server_address[1]
        self.token = token

    def request(
        self, method: str, path: str, body: object = None, token: bool = True
    ) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if token:
            headers["X-Token"] = self.token
        conn.request(method, path, None if body is None else json.dumps(body), headers)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, data

    def json(self, method: str, path: str, body: object = None) -> Any:
        status, data = self.request(method, path, body)
        if status != 200:
            raise AssertionError(f"{method} {path}: {status} {data[:200]!r}")
        return json.loads(data)

    def first_event(self) -> dict[str, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", f"/api/stream?token={self.token}",
                     headers={"Host": f"127.0.0.1:{self.port}"})  # fmt: skip
        r = conn.getresponse()
        fields: dict[str, str] = {}
        try:
            while True:
                line = r.readline().decode().rstrip("\n")
                if line == "" and "data" in fields:
                    break
                if ": " in line and not line.startswith(":"):
                    key, value = line.split(": ", 1)
                    fields[key] = value
            assert fields.get("event") == "snapshot", fields
            return dict(json.loads(fields["data"]))
        finally:
            conn.close()


def checks(c: Client) -> list[tuple[str, Callable[[], None]]]:
    def page() -> None:
        status, data = c.request("GET", f"/?token={c.token}", token=False)
        assert status == 200 and b"<title>SoupBinEngine" in data
        assert c.request("GET", "/api/snapshot", token=False)[0] == 403

    def snapshot() -> None:
        s = c.json("GET", "/api/snapshot")
        assert all(x["state"] == "open" for x in s["sessions"]), s["sessions"]
        assert all(b["match"] for b in s["books"]), "a host book differs from the exchange's"
        assert s["trades"], "no trades"
        assert not s["errors"], s["errors"]
        ex = dict(s["exchange"])
        assert (ex["duplicate_tokens"], ex["throttle_breaches"], ex["malformed"]) == (0, 0, 0)

    def stream() -> None:
        event = c.first_event()
        assert {"version", "sessions", "books", "rules"} <= set(event)

    def capture() -> None:
        rows = c.json("GET", "/api/capture?limit=1000")["rows"]
        protocols = {r["protocol"] for r in rows}
        assert {"itch", "ouch"} <= protocols, protocols
        status, data = c.request("GET", "/api/capture.pcap?protocol=itch")
        assert status == 200 and data[:4] == PCAP_MAGIC

    def rules() -> None:
        view = c.json("GET", "/api/rules")
        assert view["source"] == "strategy" and view["rules"]["rules"]
        assert sum(s["committed"] for s in view["stats"]) > 0, "the rules never committed"
        proposal = c.json("POST", "/api/rules/validate", {"rules": view["rules"]})["result"]
        assert proposal["problems"] == [], proposal  # changes: the strategy moves its limits

    def telemetry() -> None:
        t = c.json("GET", "/api/telemetry")
        assert t["modelled"] and t["card"]["ports"][0]["up"]
        assert t["triggers"].get("COMMITTED", 0) > 0, t["triggers"]
        assert t["latency"]["fire_ns"]["count"] > 0
        assert t["latency"]["wire_tick_to_trade_ns"] is not None
        ours = [p for p in t["exchange"]["participants"] if p["ours"]]
        assert ours and sum(p["fills"] for p in ours) > 0
        assert not t["risk"]["killed"] and not t["risk"]["watchdog_expired"]

    def kill() -> None:
        assert c.json("POST", "/api/kill", {})["ok"]
        assert c.json("GET", "/api/telemetry")["risk"]["killed"]
        assert c.json("POST", "/api/unkill", {"confirm": "CLEAR KILL"})["ok"]
        assert not c.json("GET", "/api/telemetry")["risk"]["killed"]

    return [("page", page), ("snapshot", snapshot), ("stream", stream), ("capture", capture),
            ("rules", rules), ("telemetry", telemetry), ("kill", kill)]  # fmt: skip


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
