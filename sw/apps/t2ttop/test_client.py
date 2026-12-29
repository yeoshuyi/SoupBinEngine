"""Exercise the dashboard against a private console with the model as its card."""

from __future__ import annotations

import curses
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

from sw.apps.console.runtime import Config
from sw.apps.console.server import Console, make_server

from .cli import dashboard, main
from .client import Client, FetchError, Frame
from .render import render

TOKEN = "test-console-token"


@pytest.fixture
def url() -> Iterator[str]:
    console = Console(Config(seed=3), speed=10)
    server = make_server(console, "127.0.0.1", 0, TOKEN)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,))
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not console.runtime.latency.wire:
            assert time.monotonic() < deadline, "no matched order on the model wire"
            time.sleep(0.01)
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        console.close()


def test_once(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CONSOLE_TOKEN", TOKEN)
    monkeypatch.setenv("COLUMNS", "100")
    monkeypatch.setenv("LINES", "30")
    assert main(["--once", "--url", url + "/"]) == 0
    out, err = capsys.readouterr()
    assert "Sessions" in out and "CARD01" in out and "CARD02" in out
    assert "Trigger counters" in out and "RULE_MISS=" in out
    assert "lift-7" in out and "lift-9" in out
    assert "executor=model" in out and "Host orders" not in out
    rows = [" ".join(row.split()) for row in out.splitlines()]
    assert "Fire p50=105 p99=105 max=105" in rows
    assert "Order out p50=248 p99=248 max=248" in rows
    assert "Wire tick-to-trade p50=0 p99=0 max=0" in rows
    assert err.splitlines() == [
        f"127.0.0.1 GET /api/{view}" for view in ("snapshot", "telemetry", "rules")
    ]
    assert TOKEN not in out + err and "\x1b" not in out


def test_token_file_overrides_env(
    url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CONSOLE_TOKEN", TOKEN)
    path = tmp_path / "token"
    path.write_text("incorrect-secret\n")
    args = ["--once", "--url", url, "--token-file", str(path)]
    assert main(args) == 1
    out, err = capsys.readouterr()
    assert not out and "403" in err and "token" in err
    assert "incorrect-secret" not in err and TOKEN not in err and "Traceback" not in err
    path.write_text(TOKEN + "\n")
    assert main(args) == 0
    out, err = capsys.readouterr()
    assert TOKEN not in out + err


def test_unavailable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("CONSOLE_TOKEN", TOKEN)
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{unused.getsockname()[1]}"
        assert main(["--once", "--url", url]) == 1
    out, err = capsys.readouterr()
    assert not out and "connect" in err and "Traceback" not in err and TOKEN not in err


def test_missing_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CONSOLE_TOKEN", raising=False)
    args = ["--once", "--url", "http://127.0.0.1:0"]
    assert main(args) == 1
    assert "CONSOLE_TOKEN" in capsys.readouterr().err
    assert main([*args, "--token-file", str(tmp_path / "missing")]) == 1
    assert "token file" in capsys.readouterr().err


def test_dashboard_repaints_after_error_and_resize() -> None:
    screen = Mock()
    screen.getmaxyx.side_effect = [(24, 80), (2, 30)]
    screen.getch.side_effect = [curses.KEY_RESIZE, ord("q")]
    frame: Frame = ({"mode": "mock"}, {}, {})
    fetch = Mock(side_effect=[FetchError("unavailable"), frame])
    dashboard(screen, fetch, 0.5)
    assert screen.refresh.call_count == 2
    assert [call.args[2] for call in screen.addstr.call_args_list] == [
        "unavailable",
        *render(*frame, 30, 2),
    ]


@pytest.mark.parametrize("ip", ["100.64.0.23", None])
def test_default_url(ip: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONSOLE_TOKEN", TOKEN)
    monkeypatch.setattr("sw.apps.console.server.tailscale_ipv4", lambda: ip)
    client = Mock()
    client.return_value.fetch.return_value = ({}, {}, {})
    monkeypatch.setattr("sw.apps.t2ttop.cli.Client", client)
    assert main(["--once"]) == 0
    client.assert_called_once_with(f"http://{ip or '127.0.0.1'}:8410", TOKEN)


@contextmanager
def endpoint(redirect: str | None = None, body: bytes = b"{}") -> Iterator[tuple[str, list[str]]]:
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            paths.append(self.path)
            if redirect:
                self.send_response_only(302)
                self.send_header("Location", redirect)
            else:
                self.send_response_only(200)
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", paths
        finally:
            server.shutdown()
            thread.join()


def test_refuses_redirect_before_contacting_destination() -> None:
    with endpoint() as (target, received), endpoint(target) as (source, requests):
        with pytest.raises(FetchError, match="console redirected") as error:
            Client(source, TOKEN).fetch()
        assert TOKEN not in str(error.value)
        assert requests == ["/api/snapshot"]
        assert received == []


def test_rejects_a_response_that_is_not_json() -> None:
    with (
        endpoint(body=b"not json") as (source, _),
        pytest.raises(FetchError, match="console response") as error,
    ):
        Client(source, TOKEN).fetch()
    assert TOKEN not in str(error.value)


def test_ignores_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    # Localhost often bypasses proxies by default, which would mask a regression.
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    with socket.socket() as proxy, endpoint() as (source, requests):
        proxy.bind(("127.0.0.1", 0))
        proxy.listen()
        proxy.setblocking(False)
        address = f"http://127.0.0.1:{proxy.getsockname()[1]}"
        monkeypatch.setenv("http_proxy", address)
        monkeypatch.setenv("HTTP_PROXY", address)
        Client(source, TOKEN).fetch()
        assert requests == ["/api/snapshot", "/api/telemetry", "/api/rules"]
        with pytest.raises(BlockingIOError):
            proxy.accept()


@pytest.mark.parametrize("url", ["http://u:p@host", "http://host/?token=secret"])
def test_rejects_unsafe_url(url: str) -> None:
    with pytest.raises(FetchError, match="base URL"):
        Client(url, TOKEN)


@pytest.mark.parametrize("control", ["\n", "\x01"])
def test_invalid_token(
    control: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    token = TOKEN + control + "suffix"
    monkeypatch.setenv("CONSOLE_TOKEN", token)
    with endpoint() as (source, requests):
        assert main(["--once", "--url", source]) == 1
        assert not requests
    out, err = capsys.readouterr()
    assert not out and "Invalid console token" in err
    assert TOKEN not in err and "suffix" not in err
    with pytest.raises(FetchError, match="Invalid console token"):
        Client(source, token)


def test_token_file_rejects_trailing_control(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "token"
    path.write_text(TOKEN + "\t\n")
    with endpoint() as (source, requests):
        assert main(["--once", "--url", source, "--token-file", str(path)]) == 1
        assert not requests
    out, err = capsys.readouterr()
    assert not out and "Invalid console token" in err and TOKEN not in err


def test_dashboard_ignores_keys_until_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = Mock(side_effect=curses.error)
    monkeypatch.setattr(curses, "curs_set", cursor)
    screen = Mock()
    screen.getmaxyx.return_value = (24, 80)
    keys = iter([ord("a"), ord("b"), curses.ERR, ord("q")])
    now = 0.0

    def getch() -> int:
        nonlocal now
        key = next(keys)
        now += 0.25 if key == curses.ERR else 0.125
        return key

    screen.getch.side_effect = getch
    monkeypatch.setattr(time, "monotonic", lambda: now)
    fetch = Mock(return_value=({}, {}, {}))
    dashboard(screen, fetch, 0.5)
    assert fetch.call_count == screen.refresh.call_count == 2
    assert [call.args[0] for call in screen.timeout.call_args_list] == [500, 375, 250, 500]
    cursor.assert_called_once_with(0)
