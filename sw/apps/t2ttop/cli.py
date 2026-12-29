"""Watch the console in a terminal, or print one frame."""

from __future__ import annotations

import argparse
import curses
import math
import os
import shutil
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from .client import Client, FetchError, Frame
from .render import render


def _token(path: Path | None) -> str:
    try:
        token = path.read_text().strip() if path else os.environ.get("CONSOLE_TOKEN", "")
    except (OSError, UnicodeError):
        raise FetchError("Cannot read token file") from None
    if not token:
        raise FetchError("Set CONSOLE_TOKEN or supply --token-file")
    if not token.isascii() or not token.isprintable():
        raise FetchError("Invalid console token")
    return token


def dashboard(screen: curses.window, fetch: Callable[[], Frame], interval: float) -> None:
    screen.timeout(max(1, round(interval * 1000)))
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
        if screen.getch() == ord("q"):
            return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sw.apps.t2ttop", description=__doc__)
    parser.add_argument(
        "--url", default="http://127.0.0.1:8410", help="console base URL (default: %(default)s)"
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
