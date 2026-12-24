"""The console's web server: the runtime over HTTP, for a browser on the tailnet.

    python -m sw.apps.console                       # mock mode, on this machine's Tailscale IPv4
    python -m sw.apps.console --host 127.0.0.1      # local only (use an SSH tunnel)
    python -m sw.apps.console --netns --exchange unix:/run/soupbin/exch.sock
                                                    # the card model trades the daemon

Only the standard library. It prints the address to open, with a random token:
- API calls and every POST carry the token in an `X-Token` header;
- the page itself and the event stream take it in the query string (`?token=`), since a link
  and `EventSource` cannot set headers.

A request whose Host header is not the address it listens on (or a name given with
`--allow-host`) is refused, so a page elsewhere cannot reach it through DNS rebinding. It will
not listen on 0.0.0.0 without `--allow-any`: the page trades and the traffic is plain HTTP.
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import math
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from sw.apps.t2tctl.image import Problem
from sw.apps.t2tctl.ruleset import RuleSet
from sw.apps.t2tsession.session import SessionError
from sw.flow.tcp import TcpError
from sw.hal.t2t import CREDIT_MAX, T2tError
from tools.mock_titan.control import ControlClient, ControlError

from .capture import Filter
from .page import PAGE
from .rules import problem_dict
from .runtime import (
    ApplyRules,
    Command,
    Config,
    ConsoleError,
    DisarmAll,
    ExecutorKind,
    GetRules,
    GetTelemetry,
    Kill,
    Mode,
    PlayerOrder,
    Rearm,
    Runtime,
    SessionCancel,
    SessionOrder,
    SetBot,
    SetGlobals,
    SetHeartbeat,
    SetStrategy,
    TopUp,
    Unkill,
    ValidateRules,
    check_config,
)

DEFAULT_PORT = 8410
MAX_BODY = 64 * 1024
STREAM_WAIT = 1.0  # seconds between snapshots on the stream when nothing new comes
STREAM_PERIOD = 0.1  # at most ten snapshots a second: a browser needs no more


class BadRequest(ValueError):
    pass


def tailscale_ipv4() -> str | None:
    """This machine's Tailscale IPv4, if Tailscale is up."""
    exe = shutil.which("tailscale")
    if exe is None:
        return None
    try:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    first = out.stdout.split()
    return first[0] if out.returncode == 0 and first else None


# ---------------------------------------------------------------------------- request bodies


def _int(body: dict[str, object], key: str, lo: int, hi: int) -> int:
    v = body.get(key)
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise BadRequest(f"{key} must be an integer from {lo} to {hi}")
    return v


def _num(body: dict[str, object], key: str, lo: float, hi: float) -> float:
    v = body.get(key)
    if not isinstance(v, int | float) or isinstance(v, bool) or not lo <= v <= hi:
        raise BadRequest(f"{key} must be a number from {lo} to {hi}")
    return float(v)


def _str(body: dict[str, object], key: str, choices: tuple[str, ...] | None = None) -> str:
    v = body.get(key)
    if not isinstance(v, str) or (choices is not None and v not in choices):
        allowed = f" one of {', '.join(choices)}" if choices else " a string"
        raise BadRequest(f"{key} must be{allowed}")
    return v


def _bool(body: dict[str, object], key: str) -> bool:
    v = body.get(key)
    if not isinstance(v, bool):
        raise BadRequest(f"{key} must be true or false")
    return v


PRICE = (1, 2**31 - 1)
QUANTITY = (1, 1_000_000)


def _order(body: dict[str, object]) -> tuple[int, str, int, int, int]:
    return (
        _int(body, "order_book_id", 1, 2**32 - 1),
        _str(body, "side", ("B", "S")),
        _int(body, "quantity", *QUANTITY),
        _int(body, "price", *PRICE),
        _int(body, "time_in_force", 0, 99999) if "time_in_force" in body else 0,
    )


DAEMON_TIMEOUT = 1.0  # seconds: the telemetry poll must not wait long on a daemon
MAX_ROWS = 1000
PUTS = ("/api/rules", "/api/rules/globals")  # the paths that also take a PUT
TOKEN_ENV = "CONSOLE_TOKEN"  # keeps the page's link across restarts, out of ps
FILTERS = {
    "protocol": ("itch", "ouch", "soupbintcp", "mold", "tcp", "udp", "arp", "other"),
    "direction": ("to_card", "from_card", "to_host"),
    "source": ("cable", "host"),
}


def capture_filter(q: dict[str, str]) -> Filter:
    """The capture filter a query asks for; ValueError if a value is not one it can be."""
    for key, allowed in FILTERS.items():
        if q.get(key, "") not in ("", *allowed):
            raise ValueError(f"{key} is one of {', '.join(allowed)}")
    flow = q.get("flow", "")
    if len(flow) > 64:
        raise ValueError("flow is at most 64 characters")
    book = q.get("book", "")
    return Filter(
        protocol=q.get("protocol", ""), direction=q.get("direction", ""),
        source=q.get("source", ""), flow=flow, book=int(book) if book else None,
    )  # fmt: skip


def command_for(path: str, body: dict[str, object]) -> Command:
    """The runtime command a POST asks for."""
    if path == "/api/kill":
        return Kill()
    if path == "/api/unkill":
        return Unkill(_str(body, "confirm"))
    if path == "/api/disarm":
        return DisarmAll()
    if path == "/api/strategy":
        return SetStrategy(_bool(body, "on"))
    if path == "/api/heartbeat":
        return SetHeartbeat(_bool(body, "on"))
    if path == "/api/bot":
        return SetBot(
            _str(body, "name"),
            _bool(body, "enabled") if "enabled" in body else None,
            _num(body, "rate_hz", 0.01, 1000) if "rate_hz" in body else None,
        )
    if path == "/api/player_order":
        return PlayerOrder(*_order(body))
    if path == "/api/order":
        return SessionOrder(_int(body, "partition", 0, 15), *_order(body))
    if path == "/api/cancel":
        return SessionCancel(_int(body, "partition", 0, 15), _str(body, "token"))
    if path == "/api/rules":
        return ApplyRules(_rules(body.get("rules")))
    if path == "/api/rules/validate":
        return ValidateRules(_rules(body.get("rules")))
    if path == "/api/rules/globals":
        given = body.get("globals")
        if not isinstance(given, dict) or not given:
            raise BadRequest("globals must be an object naming the fields to change")
        parsed = asdict(_rules({"globals": given}).globals)  # checks names and types
        return SetGlobals(tuple((k, parsed[k]) for k in given))
    if path == "/api/rules/rearm":
        names = body.get("names")
        if names is not None and not (
            isinstance(names, list) and names and all(isinstance(n, str) for n in names)
        ):
            raise BadRequest("names must be a non-empty list of rule names")
        return Rearm(None if names is None else tuple(names))
    if path == "/api/rules/topup":
        return TopUp(_str(body, "name"), _int(body, "credits", 1, CREDIT_MAX))
    raise LookupError(path)


def _rules(data: object) -> RuleSet:
    try:
        return RuleSet.from_dict(data)
    except ValueError as e:
        raise BadRequest(str(e)) from e


# ---------------------------------------------------------------------------- the server


@dataclass
class Console:
    """The runtime the server drives; `reset` starts a new one with a new seed or executor."""

    config: Config
    speed: float = 1.0
    exchange: str = ""  # an exchange daemon's control socket: its status, and in netns mode
    # the counterparty

    def __post_init__(self) -> None:
        self.lock = threading.Lock()
        self.runtime = Runtime(self.config)
        self.runtime.start(self.speed)

    def reset(self, seed: int, executor: ExecutorKind) -> None:
        """A new runtime in place of the running one, which carries on if the new one cannot be
        built. Refused while KILL is set: a restart must not clear it without the confirmation."""
        with self.lock:
            old = self.runtime
            config = Config(
                mode=self.config.mode, executor=executor, seed=seed,
                instruments=self.config.instruments, accounts=self.config.accounts,
                exchange=self.config.exchange, pci_address=self.config.pci_address,
                budget_period_s=self.config.budget_period_s,
            )  # fmt: skip
            if config.mode is not Mode.MOCK:
                self._reset_daemon(old, config)
                return
            new = Runtime(config)
            old.stop()  # from here on nothing changes the old runtime: its state is final
            if old.controller.t2t.killed:  # a KILL that ran a moment ago counts too
                old.start(self.speed)
                raise ConsoleError("clear KILL before a restart")
            new.follow(old.snapshot().version)
            new.capture.follow(old.capture.total)
            self.config, self.runtime = config, new
            new.start(self.speed)

    def _reset_daemon(self, old: Runtime, config: Config) -> None:
        """The daemon keeps each account to one session, and in netns mode has one TAP: the old
        runtime lets go of them before the new one takes them. A config no runtime could run is
        refused first, with the old one still running; if the new one fails after that, nothing
        runs, and the page shows the old one stopped with the reason."""
        check_config(config)
        old.stop()
        if old.controller.t2t.killed:
            old.start(self.speed)
            raise ConsoleError("clear KILL before a restart")
        old.close()
        try:
            new = Runtime(config)
        except Exception as e:
            old._error(f"the restart failed: {type(e).__name__}: {e}")
            old._publish()
            raise ConsoleError(f"the restart failed: {e}") from e
        new.follow(old.snapshot().version)
        new.capture.follow(old.capture.total)
        self.config, self.runtime = config, new
        new.start(self.speed)

    def daemon(self) -> dict[str, object] | None:
        """The exchange daemon's status, or why it could not be read."""
        if not self.exchange:
            return None
        try:
            client = ControlClient(self.exchange, timeout=DAEMON_TIMEOUT)
            try:
                return {"path": self.exchange, "status": client.call("status")}
            finally:
                client.close()
        except (OSError, ValueError, ControlError) as e:
            return {"path": self.exchange, "error": str(e) or type(e).__name__}

    def close(self) -> None:
        self.runtime.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    console: Console

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(address, handler)
        self.closing = threading.Event()  # ends the event streams, which never end on their own

    def shutdown(self) -> None:
        self.closing.set()
        super().shutdown()

    def server_close(self) -> None:
        self.closing.set()
        super().server_close()


def make_server(
    console: Console, host: str, port: int, token: str, allow_hosts: tuple[str, ...] = ()
) -> Server:
    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # a client that never finishes its request cannot hold a thread

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if not self._host_ok():
                self._json(HTTPStatus.FORBIDDEN, {"error": "unexpected Host header"})
            elif url.path == "/":
                if self._authorised(query=True):
                    self._send(HTTPStatus.OK, "text/html; charset=utf-8", PAGE.encode())
                else:
                    self._json(HTTPStatus.FORBIDDEN, {"error": "missing or wrong token"})
            elif url.path == "/api/stream":
                if self._authorised(query=True):
                    self._stream()
                else:
                    self._json(HTTPStatus.FORBIDDEN, {"error": "missing or wrong token"})
            elif not self._authorised(query=False):
                self._json(HTTPStatus.FORBIDDEN, {"error": "missing or wrong token"})
            elif url.path == "/api/snapshot":
                self._json(HTTPStatus.OK, console.runtime.snapshot().to_dict())
            elif url.path == "/api/rules":
                self._query(GetRules())
            elif url.path == "/api/telemetry":
                self._query(GetTelemetry(), with_daemon=True)
            elif url.path in ("/api/capture", "/api/capture.pcap"):
                self._capture(url.path, parse_qs(url.query))
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_PUT(self) -> None:
            self.do_POST()  # the same checks; only the rules take a PUT

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            if not self._host_ok():
                self._json(HTTPStatus.FORBIDDEN, {"error": "unexpected Host header"})
                return
            if not self._authorised(query=False):
                self._json(HTTPStatus.FORBIDDEN, {"error": "missing or wrong token"})
                return
            if self.command == "PUT" and path not in PUTS:
                self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "PUT is for the rules"})
                return
            try:
                body = json.loads(self._read_body() or b"{}")
                if not isinstance(body, dict):
                    raise BadRequest("the body must be a JSON object")
                if path == "/api/reset":
                    executor = _str(body, "executor", tuple(e.value for e in ExecutorKind))
                    console.reset(_int(body, "seed", 0, 2**31 - 1), ExecutorKind(executor))
                    self._json(HTTPStatus.OK, {"ok": True})
                    return
                result = console.runtime.submit(command_for(path, body)).wait()
                if isinstance(result, list) and result:  # a rule set's problems
                    self._json(
                        HTTPStatus.CONFLICT, {"error": "refused", "problems": _plain(result)}
                    )
                    return
                self._json(HTTPStatus.OK, {"ok": True, "result": _plain(result)})
            except LookupError:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            except (BadRequest, json.JSONDecodeError) as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except (ConsoleError, SessionError, TcpError, T2tError, ControlError) as e:  # refused
                self._json(HTTPStatus.CONFLICT, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(e).__name__}: {e}"})

        def _stream(self) -> None:
            """Server-sent events: one `snapshot` event per new snapshot, its version as the id.
            A reconnecting `EventSource` sends `Last-Event-ID`, and gets what is newer."""
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.close_connection = True
            last = self.headers.get("Last-Event-ID") or ""
            seen = int(last) if last.isdigit() else 0
            try:
                while not server.closing.is_set():
                    snap = console.runtime.wait_snapshot(seen, STREAM_WAIT)
                    if snap.version <= seen:
                        self.wfile.write(b": keep-alive\n\n")
                    else:
                        data = json.dumps(snap.to_dict(), separators=(",", ":"))
                        self.wfile.write(
                            f"id: {snap.version}\nevent: snapshot\ndata: {data}\n\n".encode()
                        )
                        seen = snap.version
                    self.wfile.flush()
                    server.closing.wait(STREAM_PERIOD)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _read_body(self) -> bytes:
            text = self.headers.get("Content-Length") or "0"
            if not text.isdigit() or int(text) > MAX_BODY:
                raise BadRequest(f"Content-Length must be a number up to {MAX_BODY}")
            return self.rfile.read(int(text))

        def _host_ok(self) -> bool:
            given = (self.headers.get("Host") or "").lower()
            bare = given.rsplit(":", 1)[0] if given.count(":") == 1 else given
            bound = server.server_address[1]  # the port given may be 0: the system picks one
            listening = {host.lower(), f"{host.lower()}:{bound}"}
            return given in listening or bare in {h.lower() for h in allow_hosts}

        def _authorised(self, query: bool) -> bool:
            given = self.headers.get("X-Token") or ""
            if not given and query:
                given = parse_qs(urlsplit(self.path).query).get("token", [""])[0]
            return hmac.compare_digest(given.encode(), token.encode())

        def log_message(self, format: str, *args: object) -> None:
            # The default line has the query string, which can carry the token.
            path = urlsplit(getattr(self, "path", "")).path  # none if the request line was bad
            sys.stderr.write(f"{self.address_string()} {getattr(self, 'command', '-')} {path}\n")

        def _query(self, command: Command, with_daemon: bool = False) -> None:
            """A read the owner thread answers; the daemon's status is read here, outside it."""
            try:
                view = console.runtime.submit(command).wait()
            except ConsoleError as e:  # stopped, failed, or between two in a restart
                self._json(HTTPStatus.CONFLICT, {"error": str(e)})
            except TimeoutError:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "the runtime is busy"})
            else:
                plain = cast(dict[str, Any], view if isinstance(view, dict) else _plain(view))
                if with_daemon:
                    plain["exchange"]["daemon"] = console.daemon()
                self._json(HTTPStatus.OK, plain)

        def _capture(self, path: str, query: dict[str, list[str]]) -> None:
            try:
                q = {k: v[-1] for k, v in query.items()}
                match = capture_filter(q)
                limit = int(q.get("limit", "200"))
                after = int(q["after"]) if "after" in q else None
                if not 0 <= limit <= MAX_ROWS or (after is not None and after < 0):
                    raise ValueError(f"limit is 0 to {MAX_ROWS}, after is not negative")
            except ValueError as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return
            ring = console.runtime.capture
            if path.endswith(".pcap"):
                self._send(HTTPStatus.OK, "application/vnd.tcpdump.pcap", ring.pcap(match))
                return
            total = ring.total  # before the rows: every row up to it is in the ring's copy
            if after is not None and after > total:  # a cursor from before the server restarted
                after = None
            rows = ring.last(limit, match) if after is None else ring.rows(after, limit, match)
            self._json(HTTPStatus.OK, {"total": total, "rows": [r.to_dict() for r in rows]})

        def _json(self, code: HTTPStatus, body: dict[str, object]) -> None:
            self._send(code, "application/json", json.dumps(body).encode())

        def _send(self, code: HTTPStatus, kind: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none';"
                " form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(data)

    server = Server((host, port), Handler)
    server.console = console
    return server


def _plain(value: object) -> object:
    """A command's result as JSON can carry it."""
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, list):
        return [problem_dict(v) if isinstance(v, Problem) else str(v) for v in value]
    to_dict = getattr(value, "to_dict", None)
    return to_dict() if callable(to_dict) else str(value)


def prepare(
    argv: list[str] | None = None, pick_host: Callable[[], str | None] = tailscale_ipv4
) -> tuple[Server, str]:
    """The server the command line asks for, and the address to open; ConsoleError if it may not
    run as asked."""
    parser = argparse.ArgumentParser(
        prog="python -m sw.apps.console",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--mock", action="store_true", help="mock mode, the default")
    parser.add_argument(
        "--netns", action="store_true",
        help="the card model trades the exchange daemon given by --exchange, through its TAP",
    )  # fmt: skip
    parser.add_argument(
        "--hw", action="store_true",
        help="the card over PCIe trades the exchange daemon given by --exchange, over the fibre",
    )  # fmt: skip
    parser.add_argument(
        "--pci", metavar="BDF",
        help="with --hw, the card's PCIe address (default: the first card)",
    )  # fmt: skip
    parser.add_argument(
        "--self-test", action="store_true",
        help="run a console of its own on localhost for 10 s of model time, check every "
        "endpoint, and exit 0 if all pass",
    )  # fmt: skip
    parser.add_argument(
        "--exchange", metavar="unix:PATH",
        help="an exchange daemon's control socket: its status shows in the telemetry, and with "
        "--netns or --hw it is the exchange",
    )  # fmt: skip
    parser.add_argument("--host", help="address to listen on (default: the Tailscale IPv4)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--token",
        help=f"access token (default: ${TOKEN_ENV}, else a random one); a given one shows in ps",
    )
    parser.add_argument(
        "--allow-host", action="append", default=[],
        help="another Host name the page may be opened by, e.g. the MagicDNS name",
    )  # fmt: skip
    parser.add_argument(
        "--allow-any", action="store_true",
        help="allow listening on 0.0.0.0; give --allow-host for the name the page is opened by",
    )  # fmt: skip
    parser.add_argument("--executor", choices=["model", "host"], default="model")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument(
        "--budget-period", type=float, default=60.0, metavar="S",
        help="the strategy's budget of orders per book comes back every S seconds (0: once per "
        "trading phase)",
    )  # fmt: skip
    parser.add_argument("--speed", type=float, default=1.0, help="model time per real time")
    args = parser.parse_args(argv)
    if args.self_test:
        raise SelfTest(args.seed)
    host = args.host or pick_host()
    if host is None:
        raise ConsoleError("Tailscale is not up; give --host (127.0.0.1 with an SSH tunnel)")
    if _every_address(host) and not args.allow_any:
        raise ConsoleError("refusing to listen on every address without --allow-any")
    exchange = ""
    if args.exchange:
        if not args.exchange.startswith("unix:") or len(args.exchange) == len("unix:"):
            raise ConsoleError("--exchange is unix:PATH, the daemon's control socket")
        exchange = args.exchange.removeprefix("unix:")
    mode = Mode.MOCK
    if args.netns:
        if args.mock or not exchange:
            raise ConsoleError("--netns trades the daemon: give --exchange unix:PATH, not --mock")
        if args.speed != 1.0:
            raise ConsoleError("--netns runs on the wall clock: --speed is for mock mode")
        mode = Mode.NETNS
    if args.hw:
        if args.mock or args.netns or not exchange:
            raise ConsoleError("--hw trades the daemon: give --exchange unix:PATH, not --mock")
        if args.speed != 1.0:
            raise ConsoleError("--hw runs on the wall clock: --speed is for mock mode")
        if args.executor != "host":
            raise ConsoleError("--hw needs --executor host: the card's trigger has no RTL yet")
        mode = Mode.HW
    elif args.pci:
        raise ConsoleError("--pci is the card's address: it goes with --hw")
    config = Config(mode=mode, executor=ExecutorKind(args.executor), seed=args.seed,
                    exchange=exchange if mode is not Mode.MOCK else "",
                    pci_address=args.pci or "", budget_period_s=args.budget_period)  # fmt: skip
    if not math.isfinite(args.budget_period) or args.budget_period < 0:
        raise ConsoleError("--budget-period is seconds, 0 or more")
    console = Console(config, args.speed, exchange)
    token = args.token or os.environ.get(TOKEN_ENV) or secrets.token_urlsafe(16)
    try:
        server = make_server(console, host, args.port, token, tuple(args.allow_host))
    except OSError:
        console.close()
        raise
    return server, f"http://{host}:{server.server_address[1]}/?token={token}"


def _every_address(host: str) -> bool:
    """Whether `host` means every address, however it is spelt ("0", "0.0.0.0", "::")."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False  # it will not bind either
    return any(ipaddress.ip_address(info[4][0]).is_unspecified for info in infos)


class SelfTest(Exception):  # the command line asked for the self-test, not a server
    def __init__(self, seed: int) -> None:
        self.seed = seed


def main(argv: list[str] | None = None) -> int:
    try:
        server, url = prepare(argv)
    except SelfTest as asked:
        from .selftest import run  # the self-test builds on this module

        return run(seed=asked.seed)
    except (ConsoleError, OSError) as e:
        print(f"console: {e}", file=sys.stderr)
        return 1
    print(f"console: {url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.console.close()
    return 0
