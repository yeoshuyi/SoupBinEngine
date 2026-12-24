"""The exchange daemon's control and telemetry channel: JSON lines over a Unix socket.

Each request is one JSON object on a line with a `cmd`; each answer is one line,
`{"ok": true, "result": ...}` or `{"ok": false, "error": "..."}`.

| cmd | Fields | Does |
|---|---|---|
| `status` | | The exchange's checks, sessions, participants, bots, book tops, the feed |
| `bot` | `name`, `enabled`?, `rate_hz`? | Switches a bot or sets its rate |
| `order` | `order_book_id`, `side`, `quantity`, `price`, `time_in_force`? | A manual order |
| `cancel` | `token` | Cancels a manual order by the token `order` gave |
| `mid` | `order_book_id`, `price` | Where the bots centre their orders |
| `stop` | | Ends the daemon after answering |

A Unix socket crosses network namespaces, so a console outside `exch` reaches a daemon inside
it. The socket is made mode 0600, and handed to `owner` (uid, gid) if given: the daemon runs as
root inside the namespace and its user is the one who started it.
"""

from __future__ import annotations

import json
import os
import socket
import stat
from collections import Counter
from dataclasses import asdict
from typing import Any

from tools.mock_titan.engine import DAY, Accepted, Event, Fill, Rejected
from tools.mock_titan.kernel import KernelExchange

MAX_LINE = 1 << 16
RATE_HZ = (0.01, 1000.0)  # as the console takes them
QUANTITY = (1, 1_000_000)
PRICE = (1, 2**31 - 1)
TIME_IN_FORCE = (0, 99_999)
SEND_TIMEOUT = 1.0  # seconds a client gets to take an answer


class ControlError(Exception):
    pass


class Tally:
    """Each account's orders, fills and traded quantity, as the exchange saw them."""

    def __init__(self, accounts: list[str]) -> None:
        self.orders: Counter[str] = Counter({a: 0 for a in accounts})
        self.fills: Counter[str] = Counter({a: 0 for a in accounts})
        self.traded: Counter[str] = Counter({a: 0 for a in accounts})

    def __call__(self, events: list[Event]) -> None:
        for e in events:
            if isinstance(e, Accepted) and e.owner in self.orders:
                self.orders[e.owner] += 1
            elif isinstance(e, Fill) and e.owner in self.fills:
                self.fills[e.owner] += 1
                self.traded[e.owner] += e.quantity


class ControlServer:
    def __init__(self, kx: KernelExchange, path: str, owner: tuple[int, int] | None = None) -> None:
        if kx.players is None:
            raise ValueError("the control channel drives the players: give the exchange some")
        self.kx = kx
        self.players = kx.players
        self.path = path
        self.stopped = False
        self.tally = Tally(list(kx.exchange.accounts))
        kx.exchange.listeners.append(self.tally)
        if os.path.lexists(path):  # a stale socket from a daemon that died, and nothing else
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise ControlError(f"{path} exists and is not a socket")
            os.unlink(path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            self.sock.bind(path)
        finally:
            os.umask(old)
        if owner is not None:
            os.chown(path, *owner)
        self.sock.listen(4)
        self.sock.setblocking(False)
        self.clients: dict[socket.socket, bytearray] = {}
        kx.watch(self.sock, self._accept)

    def close(self) -> None:
        for c in list(self.clients):
            self._drop(c)
        self.kx.unwatch(self.sock)
        self.sock.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _accept(self, sock: socket.socket) -> None:
        try:
            client, _ = sock.accept()
        except BlockingIOError:
            return
        client.settimeout(SEND_TIMEOUT)
        self.clients[client] = bytearray()
        self.kx.watch(client, self._read)

    def _read(self, client: socket.socket) -> None:
        try:
            data = client.recv(MAX_LINE)
        except OSError:
            data = b""
        if not data:
            self._drop(client)
            return
        buf = self.clients[client]
        buf += data
        start = 0
        while (end := buf.find(b"\n", start)) != -1:
            line, start = bytes(buf[start:end]), end + 1
            try:
                client.sendall(json.dumps(self._answer(line)).encode() + b"\n")
            except OSError:
                self._drop(client)
                return
        del buf[:start]
        if len(buf) > MAX_LINE:
            self._drop(client)

    def _drop(self, client: socket.socket) -> None:
        self.clients.pop(client, None)
        self.kx.unwatch(client)
        client.close()

    def _answer(self, line: bytes) -> dict[str, object]:
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ControlError("a request is a JSON object")
            return {"ok": True, "result": self.handle(request)}
        except (ControlError, ValueError, KeyError, TypeError, RecursionError) as e:
            return {"ok": False, "error": str(e) or type(e).__name__}

    def handle(self, r: dict[str, Any]) -> object:
        cmd = r.get("cmd")
        now = self.kx.clock()
        if cmd == "status":
            return self.status()
        if cmd == "bot":
            bot = self.players.bots.get(_str(r, "name"))
            if bot is None:
                raise ControlError(f"no bot {r['name']!r}")
            if "enabled" in r:
                bot.enabled = _bool(r, "enabled")
            if "rate_hz" in r:
                rate = r["rate_hz"]
                low, high = RATE_HZ
                if (
                    not isinstance(rate, int | float)
                    or isinstance(rate, bool)
                    or not (low <= rate <= high)
                ):  # a bot due every nanosecond would never let the loop return
                    raise ControlError(f"rate_hz is a number from {low} to {high}")
                bot.rate_hz = float(rate)
            return {"name": bot.name, "enabled": bot.enabled, "rate_hz": bot.rate_hz}
        if cmd == "order":
            book, side = _int(r, "order_book_id"), _str(r, "side")
            if book not in self.kx.exchange.engine.books or side not in ("B", "S"):
                raise ControlError("no such book, or a side that is not B or S")
            # in range before the engine books it: the feed must be able to carry what it books
            tif = _int(r, "time_in_force", *TIME_IN_FORCE) if "time_in_force" in r else DAY
            qty, price = _int(r, "quantity", *QUANTITY), _int(r, "price", *PRICE)
            events = self.players.enter(now, book, side, qty, price, tif)
            for e in events:
                if isinstance(e, Rejected):
                    raise ControlError(f"rejected: {e.code.name}")
                if isinstance(e, Accepted):
                    return {"token": e.token}
            raise ControlError("the engine did not answer the order")
        if cmd == "cancel":
            self.players.cancel(now, _str(r, "token"))
            return {}
        if cmd == "mid":
            self.players.set_mid(_int(r, "order_book_id"), _int(r, "price", *PRICE))
            return {}
        if cmd == "stop":
            self.stopped = True
            return {}
        raise ControlError(f"no command {cmd!r}")

    def status(self) -> dict[str, object]:
        ex = self.kx.exchange
        return {
            "time_ns": self.kx.clock(),
            "session": ex.session,
            "ports": self.kx.ports,
            "feed": {
                "to": list(self.kx.feed_to),
                "packets": self.kx.feed_packets,
                "errors": self.kx.feed_errors,
                "next_sequence": ex.publisher.next_sequence,
            },
            "stats": asdict(ex.stats),
            "dropped_slow": self.kx.dropped_slow,
            "sessions": [
                {
                    "partition": c.partition,
                    "username": c.session.username,
                    "state": c.session.state.value,
                }
                for c in self.kx.conns
            ],
            "participants": [
                *(
                    {
                        "name": b.name,
                        "ours": False,
                        "orders": b.stats.orders,
                        "fills": b.stats.fills,
                        "traded": b.stats.traded,
                    }
                    for b in self.players.bots.values()
                ),
                *(
                    {
                        "name": a,
                        "ours": True,
                        "orders": self.tally.orders[a],
                        "fills": self.tally.fills[a],
                        "traded": self.tally.traded[a],
                        "resting": len(ex.engine.live_orders(a)),
                    }
                    for a in ex.accounts
                ),
            ],
            "bots": [
                {"name": b.name, "enabled": b.enabled, "rate_hz": b.rate_hz}
                for b in self.players.bots.values()
            ],
            "books": {
                str(i): {"bid": b.best("B"), "ask": b.best("S")} for i, b in ex.engine.books.items()
            },
        }


def _str(r: dict[str, Any], key: str) -> str:
    v = r[key]
    if not isinstance(v, str):
        raise ControlError(f"{key} is a string")
    return v


def _int(r: dict[str, Any], key: str, low: int = 0, high: int = 2**32 - 1) -> int:
    v = r[key]
    if not isinstance(v, int) or isinstance(v, bool) or not low <= v <= high:
        raise ControlError(f"{key} is an integer from {low} to {high}")
    return v


def _bool(r: dict[str, Any], key: str) -> bool:
    v = r[key]
    if not isinstance(v, bool):
        raise ControlError(f"{key} is true or false")
    return v


class ControlClient:
    """The console's side of the channel."""

    def __init__(self, path: str, timeout: float = 5.0) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(path)
        self._file = self.sock.makefile("rb")

    def call(self, cmd: str, **fields: object) -> Any:
        self.sock.sendall(json.dumps({"cmd": cmd, **fields}).encode() + b"\n")
        line = self._file.readline(MAX_LINE * 16)
        if not line:
            raise ConnectionError("the daemon closed the control channel")
        answer = json.loads(line)
        if not answer["ok"]:
            raise ControlError(answer["error"])
        return answer["result"]

    def close(self) -> None:
        self._file.close()
        self.sock.close()
