"""Tests of the console's web server, on localhost with the runtime in mock mode."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest

from sw.apps.console.runtime import Config, ConsoleError, Runtime
from sw.apps.console.server import Console, Server, command_for, make_server, prepare
from sw.pktio import pcap

TOKEN = "s3cret"


@pytest.fixture
def server() -> Iterator[Server]:
    console = Console(Config(seed=3), speed=10)
    srv = make_server(console, "127.0.0.1", 0, TOKEN)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    console.close()


def call(
    srv: Server, method: str, path: str, body: object = None, token: str | None = TOKEN,
    host: str | None = None,
) -> tuple[int, dict[str, object] | str]:  # fmt: skip
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token is not None:
        headers["X-Token"] = token
    data = None if body is None else json.dumps(body)
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    text = r.read().decode()
    conn.close()
    kind = r.getheader("Content-Type") or ""
    return r.status, json.loads(text) if kind.startswith("application/json") else text


def status_of(srv: Server, path: str, host: str) -> int:
    """Only the status of a GET with the token in the query: the body may be a stream."""
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers={"Host": host})
    status = conn.getresponse().status
    conn.close()
    return status


def runtime(srv: Server) -> Runtime:
    return srv.console.runtime


def test_the_page_needs_the_token_and_loads_nothing_from_outside(server: Server) -> None:
    assert call(server, "GET", "/", token=None)[0] == 403
    status, page = call(server, "GET", f"/?token={TOKEN}", token=None)
    assert status == 200 and isinstance(page, str)
    assert "KILL" in page and "EventSource" in page
    for outside in ('src="http', 'href="http', "url(http", "//cdn", "@import"):
        assert outside not in page


def test_api_calls_take_the_token_in_the_header_only(server: Server) -> None:
    assert call(server, "GET", f"/api/snapshot?token={TOKEN}", token=None)[0] == 403
    assert call(server, "GET", "/api/snapshot", token="wrong")[0] == 403
    assert call(server, "POST", f"/api/kill?token={TOKEN}", {}, token=None)[0] == 403
    status, snap = call(server, "GET", "/api/snapshot")
    assert status == 200 and isinstance(snap, dict)
    assert (snap["mode"], snap["executor"]) == ("mock", "model")
    books = snap["books"]
    assert isinstance(books, list) and {b["order_book_id"] for b in books} == {7, 9}
    assert call(server, "GET", "/api/nothing")[0] == 404


def test_a_foreign_host_header_is_refused(server: Server) -> None:
    port = server.server_address[1]
    for host in ("attacker.example", f"127.0.0.1:{port + 1}", "127.0.0.1.attacker.example"):
        for path in ("/api/snapshot", f"/?token={TOKEN}", f"/api/stream?token={TOKEN}"):
            assert status_of(server, path, host=host) == 403, (host, path)
    assert status_of(server, f"/?token={TOKEN}", host=f"127.0.0.1:{port}") == 200
    assert status_of(server, f"/?token={TOKEN}", host="127.0.0.1") == 200
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest("GET", f"/?token={TOKEN}", skip_host=True)  # no Host at all
    conn.endheaders()
    assert conn.getresponse().status == 403
    conn.close()
    assert call(server, "POST", "/api/kill", {}, host="attacker.example")[0] == 403
    assert not runtime(server).controller.t2t.killed


def test_kill_and_its_typed_confirmation(server: Server) -> None:
    assert call(server, "POST", "/api/kill", {}) == (200, {"ok": True, "result": None})
    assert runtime(server).controller.t2t.killed
    status, answer = call(server, "POST", "/api/unkill", {"confirm": "yes"})
    assert status == 409 and "CLEAR KILL" in str(answer)
    assert call(server, "POST", "/api/unkill", {})[0] == 400
    assert runtime(server).controller.t2t.killed
    assert call(server, "POST", "/api/unkill", {"confirm": "CLEAR KILL"})[0] == 200
    assert not runtime(server).controller.t2t.killed
    assert call(server, "POST", "/api/disarm", {})[0] == 200


def test_simulator_controls(server: Server) -> None:
    assert call(server, "POST", "/api/bot", {"name": "NOISE", "enabled": False})[0] == 200
    assert not {b.name: b for b in runtime(server).venue.bots()}["NOISE"].enabled
    assert call(server, "POST", "/api/bot", {"name": "NOISE", "rate_hz": 0})[0] == 400
    assert call(server, "POST", "/api/bot", {"name": "NOBODY", "enabled": True})[0] == 409
    order = {"order_book_id": 7, "side": "S", "quantity": 1, "price": 1100}
    assert call(server, "POST", "/api/player_order", order)[0] == 200
    status, answer = call(
        server, "POST", "/api/order", {"partition": 0, **order, "side": "B", "price": 900}
    )
    assert status == 200 and isinstance(answer, dict) and isinstance(answer["result"], str)
    assert call(server, "POST", "/api/order", {"partition": 0, **order, "side": "X"})[0] == 400
    assert call(server, "POST", "/api/order", {"partition": 0, **order, "quantity": True})[0] == 400
    assert call(server, "POST", "/api/heartbeat", {"on": "yes"})[0] == 400
    assert call(server, "POST", "/api/strategy", {"on": False})[0] == 200
    assert not runtime(server).strategy_on
    first = runtime(server)
    assert call(server, "POST", "/api/reset", {"seed": 9, "executor": "host"})[0] == 200
    assert runtime(server) is not first and runtime(server).config.seed == 9
    assert runtime(server).config.executor.value == "host"


def test_a_refused_restart_leaves_the_console_running(server: Server) -> None:
    before = runtime(server)
    assert call(server, "POST", "/api/reset", {"seed": 9, "executor": "card"})[0] == 409
    assert runtime(server) is before and server.console.config.executor.value == "model"
    assert call(server, "POST", "/api/kill", {})[0] == 200  # it still takes commands
    status, answer = call(server, "POST", "/api/reset", {"seed": 9, "executor": "model"})
    assert status == 409 and "KILL" in str(answer)  # a restart must not clear KILL
    assert runtime(server) is before and before.controller.t2t.killed


def test_rule_sets_from_the_page(server: Server) -> None:
    rule = {
        "name": "lift", "order_book_id": 7, "types": "A", "sides": "S", "price_max": 999,
        "order": {"side": "B", "quantity": 1, "price": 999, "time_in_force": 3},
    }  # fmt: skip
    rules = {"rules": [rule], "globals": {"arm_all": True}}
    assert call(server, "POST", "/api/rules", {"rules": rules})[0] == 200
    assert [r.name for r in runtime(server).controller.rule_stats()] == ["lift"]
    status, answer = call(
        server, "POST", "/api/rules", {"rules": {**rules, "rules": [{**rule, "flow": 7}]}}
    )
    assert status == 409 and isinstance(answer, dict) and answer["problems"]
    assert call(server, "POST", "/api/rules", {"rules": {"bogus": 1}})[0] == 400
    assert call(server, "POST", "/api/rules", "not an object")[0] == 400


def read_event(r: http.client.HTTPResponse) -> tuple[int, dict[str, object]]:
    """The next snapshot event on a stream: its id and data."""
    fields: dict[str, str] = {}
    while True:
        line = r.readline().decode().rstrip("\n")
        if line == "" and "data" in fields:
            return int(fields["id"]), json.loads(fields["data"])
        if line and not line.startswith(":"):
            key, _, value = line.partition(": ")
            fields[key] = value


def test_the_stream_sends_snapshots_and_resumes_after_the_last_seen(server: Server) -> None:
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", f"/api/stream?token={TOKEN}", headers={"Host": f"127.0.0.1:{port}"})
    r = conn.getresponse()
    assert r.status == 200 and r.getheader("Content-Type") == "text/event-stream"
    first, snap = read_event(r)
    second, _ = read_event(r)
    assert second > first == snap["version"]
    conn.close()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(
        "GET", f"/api/stream?token={TOKEN}",
        headers={"Host": f"127.0.0.1:{port}", "Last-Event-ID": str(second)},
    )  # fmt: skip
    again, _ = read_event(conn.getresponse())
    assert again > second
    conn.close()
    for path in ("/api/stream", "/api/stream?token=wrong"):  # only the status: a stream never ends
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
        assert conn.getresponse().status == 403
        conn.close()


def test_it_listens_where_it_is_told_and_nowhere_wider() -> None:
    with pytest.raises(ConsoleError, match="Tailscale"):
        prepare([], pick_host=lambda: None)
    with pytest.raises(ConsoleError, match="allow-any"):
        prepare(["--host", "0.0.0.0"])
    server, url = prepare(
        ["--host", "127.0.0.1", "--port", "0", "--token", "abc"], pick_host=lambda: None
    )
    try:
        assert url == f"http://127.0.0.1:{server.server_address[1]}/?token=abc"
    finally:
        server.server_close()
        server.console.close()
    server, url = prepare(["--port", "0"], pick_host=lambda: "127.0.0.1")
    try:
        assert url.startswith("http://127.0.0.1:") and "token=" in url
    finally:
        server.server_close()
        server.console.close()


def test_netns_mode_needs_a_daemon_and_the_wall_clock(tmp_path: Path) -> None:
    local = ["--host", "127.0.0.1", "--port", "0"]
    for extra, why in (
        ([], "--exchange"),
        (["--mock", "--exchange", "unix:/x"], "not --mock"),
        (["--exchange", "unix:/x", "--speed", "2"], "wall clock"),
        (["--exchange", f"unix:{tmp_path / 'none.sock'}"], "exchange daemon at"),  # none there
    ):
        with pytest.raises(ConsoleError, match=why):
            prepare([*local, "--netns", *extra])


def test_hw_mode_needs_a_daemon_an_explicit_executor_and_the_wall_clock() -> None:
    local = ["--host", "127.0.0.1", "--port", "0"]
    for extra, why in (
        (["--executor", "host"], "--exchange"),
        (["--executor", "host", "--mock", "--exchange", "unix:/x"], "not --mock"),
        (["--executor", "host", "--netns", "--exchange", "unix:/x"], "not --mock"),
        (["--executor", "host", "--exchange", "unix:/x", "--speed", "2"], "wall clock"),
        (["--exchange", "unix:/x"], "--executor host"),
    ):
        with pytest.raises(ConsoleError, match=why):
            prepare([*local, "--hw", *extra])
    with pytest.raises(ConsoleError, match="goes with --hw"):
        prepare([*local, "--pci", "0000:01:00.0"])


def test_the_budget_period_is_a_finite_count_of_seconds() -> None:
    local = ["--host", "127.0.0.1", "--port", "0", "--mock"]
    for bad in ("-1", "nan", "inf"):
        with pytest.raises(ConsoleError, match="--budget-period"):
            prepare([*local, "--budget-period", bad])


def test_the_token_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONSOLE_TOKEN", "from-env")
    for argv, token in ((["--port", "0"], "from-env"), (["--port", "0", "--token", "arg"], "arg")):
        server, url = prepare(argv, pick_host=lambda: "127.0.0.1")
        try:
            assert url.endswith(f"/?token={token}")
        finally:
            server.server_close()
            server.console.close()


def test_an_unknown_post_is_not_found() -> None:
    with pytest.raises(LookupError):
        command_for("/api/nothing", {})


def test_a_quiet_stream_keeps_alive_without_repeating_itself(server: Server) -> None:
    runtime(server).stop()  # nothing new is published from now on
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", f"/api/stream?token={TOKEN}", headers={"Host": f"127.0.0.1:{port}"})
    r = conn.getresponse()
    first, _ = read_event(r)
    while (line := r.readline().decode().strip()) == "":
        pass
    assert line == ": keep-alive", line
    conn.close()
    assert first == runtime(server).snapshot().version


def open_stream(
    srv: Server, last: int | None = None
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Host": f"127.0.0.1:{port}"}
    if last is not None:
        headers["Last-Event-ID"] = str(last)
    conn.request("GET", f"/api/stream?token={TOKEN}", headers=headers)
    return conn, conn.getresponse()


def test_the_stream_carries_on_across_a_restart(server: Server) -> None:
    conn, r = open_stream(server)
    seen, _ = read_event(r)
    last = runtime(server).snapshot().version
    assert call(server, "POST", "/api/reset", {"seed": 4, "executor": "model"})[0] == 200
    assert runtime(server).snapshot().version > last  # never back to the start
    started = time.monotonic()
    after, snap = read_event(r)  # the new runtime's versions go on from the old one's
    assert after > seen and time.monotonic() - started < 2.0
    assert snap["version"] == after
    conn.close()


def test_a_bad_last_event_id_starts_from_the_beginning(server: Server) -> None:
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(
        "GET", f"/api/stream?token={TOKEN}",
        headers={"Host": f"127.0.0.1:{port}", "Last-Event-ID": "abc"},
    )  # fmt: skip
    first, _ = read_event(conn.getresponse())
    assert first > 0
    conn.close()


def test_shutdown_ends_open_streams_and_the_log_keeps_the_token_out(
    capfd: pytest.CaptureFixture[str],
) -> None:
    console = Console(Config(seed=3), speed=10)
    srv = make_server(console, "127.0.0.1", 0, TOKEN)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        conn, r = open_stream(srv)
        read_event(r)
        srv.shutdown()
        started = time.monotonic()
        while r.readline():  # the server ends the stream
            assert time.monotonic() - started < 3.0
        conn.close()
    finally:
        srv.server_close()
        console.close()
    err = capfd.readouterr().err
    assert "/api/stream" in err and TOKEN not in err


def test_a_garbled_request_is_logged_without_a_traceback(
    server: Server, capfd: pytest.CaptureFixture[str]
) -> None:
    with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5) as s:
        s.sendall(b"GARBAGE\r\n\r\n")
        s.recv(1024)
    time.sleep(0.2)
    assert "Traceback" not in capfd.readouterr().err


def test_every_spelling_of_every_address_is_refused() -> None:
    for host in ("0", "0.0.0.0", "::"):
        with pytest.raises(ConsoleError, match="allow-any"):
            prepare(["--host", host])


def test_a_kill_just_before_a_restart_is_never_lost() -> None:
    console = Console(Config(seed=3, snapshot_every=1_000_000), speed=10)  # no snapshot has it
    server = make_server(console, "127.0.0.1", 0, TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        kill_then_restart(server)
    finally:
        server.shutdown()
        server.server_close()
        console.close()


def kill_then_restart(server: Server) -> None:
    for _ in range(5):  # no wait between them: the kill may not be in a snapshot yet
        assert call(server, "POST", "/api/kill", {})[0] == 200
        assert call(server, "POST", "/api/reset", {"seed": 5, "executor": "model"})[0] == 409
        assert runtime(server).controller.t2t.killed
        assert call(server, "POST", "/api/unkill", {"confirm": "CLEAR KILL"})[0] == 200
    seen = runtime(server).snapshot().version
    assert call(server, "POST", "/api/reset", {"seed": 5, "executor": "model"})[0] == 200
    assert runtime(server).snapshot().version > seen  # it goes on from the old one's last


def raw(srv: Server, path: str) -> tuple[int, str, bytes]:
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}", "X-Token": TOKEN})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, r.getheader("Content-Type") or "", data


def capture(srv: Server, query: str) -> dict[str, Any]:
    status, body = call(srv, "GET", f"/api/capture?{query}")
    assert status == 200 and isinstance(body, dict), body
    return body


def wait_frames(srv: Server, count: int) -> None:
    deadline = time.monotonic() + 20
    while runtime(srv).capture.total < count:
        assert time.monotonic() < deadline, "the lab is not making frames"
        time.sleep(0.05)


def test_capture_rows_come_by_cursor_and_filter(server: Server) -> None:
    wait_frames(server, 200)
    assert call(server, "GET", "/api/capture", token=None)[0] == 403
    latest = capture(server, "limit=5")
    rows = latest["rows"]
    assert len(rows) == 5 and [r["index"] for r in rows] == sorted(r["index"] for r in rows)
    assert latest["total"] >= rows[-1]["index"] - 1
    stale = capture(server, "after=999999999&limit=2")["rows"]  # from before a server restart
    assert len(stale) == 2 and stale[-1]["index"] >= rows[-1]["index"]
    first = capture(server, "after=0&limit=3")["rows"]
    assert [r["index"] for r in first] == [1, 2, 3]
    assert set(first[0]) >= {"layers", "hex", "summary", "direction", "protocol", "bad"}
    ouch_rows = capture(server, "protocol=ouch&source=cable&limit=50")["rows"]
    assert ouch_rows and all(r["protocol"] == "ouch" and r["source"] == "cable" for r in ouch_rows)
    book = capture(server, "book=9&limit=50")["rows"]
    assert book and all(9 in r["books"] for r in book)
    host = capture(server, "source=host&limit=20")["rows"]
    assert host and all(r["direction"] == "to_host" for r in host)


@pytest.mark.parametrize(
    "query",
    ["protocol=http", "direction=up", "source=tap", "limit=-1", "limit=5000", "after=-1",
     "book=x", "limit=two", "flow=" + "9" * 65],
)  # fmt: skip
def test_capture_refuses_a_bad_query(server: Server, query: str) -> None:
    status, body = call(server, "GET", f"/api/capture?{query}")
    assert status == 400 and isinstance(body, dict) and body["error"]


def test_the_pcap_download_holds_the_filtered_frames(server: Server, tmp_path: Path) -> None:
    wait_frames(server, 200)
    status, kind, data = raw(server, "/api/capture.pcap?protocol=itch")
    assert status == 200 and kind == "application/vnd.tcpdump.pcap"
    path = tmp_path / "c.pcap"
    path.write_bytes(data)
    records = list(pcap.read(path))
    assert records
    port = runtime(server).venue.profile.feed_udp_port
    assert all(int.from_bytes(r.frame[36:38], "big") == port for r in records)  # all feed
    assert len(records) < runtime(server).capture.total  # and not everything
    assert raw(server, "/api/capture.pcap?protocol=nope")[0] == 400


def test_a_restart_numbers_capture_rows_on(server: Server) -> None:
    wait_frames(server, 50)
    before = runtime(server).capture.total
    assert call(server, "POST", "/api/reset", {"seed": 4, "executor": "model"})[0] == 200
    wait_frames(server, before + 1)
    rows = capture(server, "after=0&limit=5")["rows"]
    assert rows and rows[0]["index"] > before


class FakeRuntime:
    """Stands in for a netns runtime: what a restart does to it, without a daemon."""

    made: ClassVar[list[FakeRuntime]] = []
    fail_next = False

    def __init__(self, config: Config) -> None:
        if FakeRuntime.fail_next:
            FakeRuntime.fail_next = False
            raise ConsoleError("the exchange daemon at /x: gone")
        self.config = config
        self._closed = False
        self.calls: list[str] = []
        self.errors: list[str] = []
        self.killed = False
        self.controller = type("C", (), {"t2t": self})()
        self.capture = type("Cap", (), {"total": 0, "follow": lambda _self, n: None})()
        FakeRuntime.made.append(self)

    def start(self, speed: float) -> None:
        self.calls.append("start")

    def stop(self) -> None:
        self.calls.append("stop")

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True
        self.calls.append("close")

    def snapshot(self) -> Any:
        return type("S", (), {"version": 5})()

    def follow(self, version: int) -> None:
        self.calls.append(f"follow {version}")

    def _error(self, text: str) -> None:
        self.errors.append(text)

    def _publish(self) -> None:
        pass


def test_a_netns_restart_lets_go_before_it_builds_and_survives_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sw.apps.console import server as server_module
    from sw.apps.console.runtime import ExecutorKind, Mode

    FakeRuntime.made = []
    monkeypatch.setattr(server_module, "Runtime", FakeRuntime)
    console = Console(Config(mode=Mode.NETNS, exchange="/x"), 1.0, "/x")
    first = FakeRuntime.made[0]

    first.killed = True  # KILL holds: the old one carries on, nothing new is built
    with pytest.raises(ConsoleError, match="clear KILL"):
        console.reset(2, ExecutorKind.HOST)
    assert first.calls == ["start", "stop", "start"] and len(FakeRuntime.made) == 1
    first.killed = False

    FakeRuntime.fail_next = True  # the daemon is gone: the old one is closed, and says why
    with pytest.raises(ConsoleError, match="restart failed"):
        console.reset(2, ExecutorKind.HOST)
    assert first.calls[-2:] == ["stop", "close"] and "gone" in first.errors[0]
    assert console.runtime is cast(Runtime, first)

    console.reset(3, ExecutorKind.HOST)  # back again: the TAP was let go, so this one starts
    second = FakeRuntime.made[1]
    assert second.config.exchange == "/x" and second.config.seed == 3
    assert second.calls == ["follow 5", "start"] and console.runtime is cast(Runtime, second)
    console.close()
    assert second.calls[-1] == "close"


def test_a_hw_restart_with_an_executor_hw_mode_cannot_run_leaves_the_old_one_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model executor needs the card model, which hw mode has not: refused before the old
    runtime lets go of anything."""
    from sw.apps.console import server as server_module
    from sw.apps.console.runtime import ExecutorKind, Mode

    FakeRuntime.made = []
    monkeypatch.setattr(server_module, "Runtime", FakeRuntime)
    console = Console(Config(mode=Mode.HW, exchange="/x", executor=ExecutorKind.HOST), 1.0, "/x")
    first = FakeRuntime.made[0]
    with pytest.raises(ConsoleError, match="model executor needs the card model"):
        console.reset(2, ExecutorKind.MODEL)
    assert first.calls == ["start"] and len(FakeRuntime.made) == 1
    assert console.runtime is cast(Runtime, first)
