"""Exercise the dashboard against a private console with the model as its card."""

from __future__ import annotations

import curses
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest

from sw.apps.console.runtime import Config
from sw.apps.console.server import Console, make_server

from .cli import dashboard, main
from .client import FetchError, Frame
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
        while not console.runtime.snapshot().counters:
            assert time.monotonic() < deadline, "mock trigger did not see a message"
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
    screen.timeout.assert_called_with(500)
    assert screen.refresh.call_count == 2
    assert [call.args[2] for call in screen.addstr.call_args_list] == [
        "unavailable",
        *render(*frame, 30, 2),
    ]
