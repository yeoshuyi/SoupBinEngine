"""Watch the console in a terminal, or print one frame."""

from __future__ import annotations

import argparse
import curses
import math
import os
import shutil
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from sw.apps.console import server

from .client import Client, FetchError, Frame
from .render import render


def _token(path: Path | None) -> str:
    try:
        token = path.read_text().removesuffix("\n") if path else os.environ.get("CONSOLE_TOKEN", "")
    except (OSError, UnicodeError):
        raise FetchError("Cannot read token file") from None
    if not token:
        raise FetchError("Set CONSOLE_TOKEN or supply --token-file")
    return token


def dashboard(screen: curses.window, fetch: Callable[[], Frame], interval: float) -> None:
    with suppress(curses.error):
        curses.curs_set(0)
    while True:
        try:
            frame = fetch()
        except FetchError as exc:
            lines = [str(exc)[: screen.getmaxyx()[1]]]
        else:
            height, width = screen.getmaxyx()
            lines = render(*frame, width, height)
        screen.erase()
        for i, line in enumerate(lines):
            # A resize during painting or writing the bottom right cell can raise.
            with suppress(curses.error):
                screen.addstr(i, 0, line)
        screen.refresh()
        deadline = time.monotonic() + interval
        while (remaining := deadline - time.monotonic()) > 0:
            screen.timeout(math.ceil(remaining * 1000))
            key = screen.getch()
            if key == ord("q"):
                return
            if key in (curses.ERR, curses.KEY_RESIZE):
                break


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sw.apps.t2ttop", description=__doc__)
    parser.add_argument(
        "--url",
        help=f"console base URL (default: Tailscale IPv4 or 127.0.0.1, port {server.DEFAULT_PORT})",
    )
    parser.add_argument(
        "--token-file", type=Path, help="read the token here instead of $CONSOLE_TOKEN"
    )
    parser.add_argument(
        "--interval", type=float, default=0.5, help="seconds between frames (default: %(default)s)"
    )
    parser.add_argument("--once", action="store_true", help="print one frame and exit")
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be positive and finite")
    try:
        if args.url is None:
            host = server.tailscale_ipv4() or "127.0.0.1"
            args.url = f"http://{host}:{server.DEFAULT_PORT}"
        client = Client(args.url, _token(args.token_file))
        if args.once:
            width, height = shutil.get_terminal_size(fallback=(120, 40))
            print("\n".join(render(*client.fetch(), width, height)))
        else:
            curses.wrapper(dashboard, client.fetch, args.interval)
    except FetchError as exc:
        print(f"t2ttop: {exc}", file=sys.stderr)
        return 1
    except curses.error:
        print("t2ttop: cannot open terminal, try --once", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0
