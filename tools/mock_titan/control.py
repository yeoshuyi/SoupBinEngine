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
| `poll` | `fills`?, `frames`?, `depth`? | Books, bots, fills and wire frames after the cursors |
| `feed` | `from`, `max_bytes`? | The feed's messages already sent, from sequence number `from` |
| `tap` | | The TAP device's file descriptor, passed with the answer (`--tap`) |
| `stop` | | Ends the daemon after answering |

`poll` is what a console in netns mode runs every few milliseconds: the exchange's ladders `depth`
levels deep, every fill (a trade is two, one per side) numbered from 0, and the wire frames
`WireCapture` took, each list from its cursor on, with the cursors for the next call.

A Unix socket crosses network namespaces, so a console outside `exch` reaches a daemon inside
it. The socket is made mode 0600, and handed to `owner` (uid, gid) if given: the daemon runs as
root inside the namespace and its user is the one who started it.
"""

from __future__ import annotations

import json
import os
import socket
import stat
from collections import Counter, deque
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sw.pktio.tap import open_tap
from tools.mock_titan.engine import DAY, Accepted, Event, Fill, Rejected
from tools.mock_titan.kernel import KernelExchange
from tools.mock_titan.wire import WireCapture

NET_SYSFS = Path("/sys/class/net")

MAX_LINE = 1 << 16
RATE_HZ = (0.01, 1000.0)  # as the console takes them
QUANTITY = (1, 1_000_000)
PRICE = (1, 2**31 - 1)
TIME_IN_FORCE = (0, 99_999)
SEND_TIMEOUT = 1.0  # seconds a client gets to take an answer
IFNAMSIZ = 16  # with the terminating NUL
FILLS = 10_000  # fills kept for `poll`
POLL_FILLS = 1000  # fills per `poll` answer
DEPTH = (0, 50)
FRAME_BYTES = 128 << 10  # frame data per `poll` answer: hex doubles it, under the client's limit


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


class FillLog:
    """Every fill, numbered, the latest FILLS kept: what the console matches its commits to and
    builds its trade list from."""

    def __init__(self) -> None:
        self.fills: deque[tuple[int, Fill]] = deque(maxlen=FILLS)
        self.next_seq = 0

    def __call__(self, events: list[Event]) -> None:
        for e in events:
            if isinstance(e, Fill):
                self.fills.append((self.next_seq, e))
                self.next_seq += 1

    def since(self, seq: int, limit: int = POLL_FILLS) -> tuple[list[Fill], int, int]:
        """Up to `limit` fills from number `seq` on, the cursor for the next call, and how many
        after `seq` were already pushed out."""
        first = self.fills[0][0] if self.fills else self.next_seq
        out = [f for n, f in self.fills if n >= seq][:limit]
        return out, max(seq, first) + len(out), max(0, first - seq)


class _WithFd:
    """An answer that carries a file descriptor, which the server closes once it is passed."""

    def __init__(self, result: object, fd: int) -> None:
        self.result = result
        self.fd = fd


class ControlServer:
    def __init__(
        self,
        kx: KernelExchange,
        path: str,
        owner: tuple[int, int] | None = None,
        capture: WireCapture | None = None,
        tap: str | None = None,
        net_sysfs: Path = NET_SYSFS,
    ) -> None:
        """`capture` gives `poll` the wire frames; `tap` names the TAP device `tap` hands out;
        `net_sysfs` is where the capture interface's statistics are read."""
        if kx.players is None:
            raise ValueError("the control channel drives the players: give the exchange some")
        self.kx = kx
        self.players = kx.players
        self.path = path
        self.stopped = False
        if tap is not None:  # opening a TAP that is not there would make a new one, unplugged
            if len(tap.encode()) >= IFNAMSIZ:
                raise ControlError(f"{tap!r} is too long for an interface name")
            try:
                socket.if_nametoindex(tap)
            except OSError as e:
                raise ControlError(
                    f"no interface {tap}: make it with exch_netns.sh up --tap"
                ) from e
        self.capture = capture
        self.net_sysfs = net_sysfs
        self.tap = tap
        self.tally = Tally(list(kx.exchange.accounts))
        self.fill_log = FillLog()
        kx.exchange.listeners += [self.tally, self.fill_log]
        if capture is not None:
            kx.watch(capture.sock, lambda _: capture.read())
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
        if self.capture is not None:
            self.kx.unwatch(self.capture.sock)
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
            answer, fd = self._answer(line)
            data = json.dumps(answer).encode() + b"\n"
            try:
                if fd is None:
                    client.sendall(data)
                else:  # the descriptor rides on the answer's first byte; the rest follows
                    try:
                        sent = socket.send_fds(client, [data], [fd])
                    finally:
                        os.close(fd)
                    client.sendall(data[sent:])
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

    def _answer(self, line: bytes) -> tuple[dict[str, object], int | None]:
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ControlError("a request is a JSON object")
            result = self.handle(request)
        except (ControlError, ValueError, KeyError, TypeError, RecursionError) as e:
            return {"ok": False, "error": str(e) or type(e).__name__}, None
        if isinstance(result, _WithFd):
            return {"ok": True, "result": result.result}, result.fd
        return {"ok": True, "result": result}, None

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
        if cmd == "poll":
            return self.poll(
                _int(r, "fills") if "fills" in r else 0,
                _int(r, "frames", 0, 2**63 - 1) if "frames" in r else 0,
                _int(r, "depth", *DEPTH) if "depth" in r else 5,
            )
        if cmd == "feed":
            return self.feed(
                _int(r, "from", 1, 2**63 - 1),
                _int(r, "max_bytes", 1, FRAME_BYTES) if "max_bytes" in r else FRAME_BYTES,
            )
        if cmd == "tap":
            if self.tap is None:
                raise ControlError("this daemon has no TAP device (--tap)")
            try:
                fd = open_tap(self.tap)
            except OSError as e:  # EBUSY: a console holds it already
                raise ControlError(f"cannot open {self.tap}: {e.strerror}") from e
            return _WithFd({"name": self.tap}, fd)
        if cmd == "stop":
            self.stopped = True
            return {}
        raise ControlError(f"no command {cmd!r}")

    def poll(self, fills: int, frames: int, depth: int) -> dict[str, object]:
        ex = self.kx.exchange
        taken_fills, fills_next, fills_lost = self.fill_log.since(fills)
        out: dict[str, object] = {
            "time_ns": self.kx.clock(),
            "stats": asdict(ex.stats),
            "bots": [
                {
                    "name": b.name,
                    "kind": type(b).__name__,
                    "enabled": b.enabled,
                    "rate_hz": b.rate_hz,
                    **asdict(b.stats),
                }
                for b in self.players.bots.values()
            ],
            "books": {
                str(i): {side: b.depth(side)[:depth] for side in "BS"}
                for i, b in ex.engine.books.items()
            },
            # the last feed message the ladders include; None while some wait to be sent, as
            # then no packet boundary the host could stop at matches them
            "feed_seq": ex.publisher.next_sequence - 1 if ex.publisher.sent_all else None,
            "fills": [asdict(f) for f in taken_fills],
            "fills_next": fills_next,
            "fills_lost": fills_lost,
            "fills_head": self.fill_log.next_seq,  # where a poller that joins now starts
        }
        if self.capture is not None:
            taken, cursor, lost = self.capture.ring.since(frames, FRAME_BYTES)
            out["frames"] = [[f.seq, f.time_ns, f.outgoing, f.frame.hex()] for f in taken]
            out["frames_next"] = cursor
            out["frames_lost"] = lost
            out["frames_head"] = self.capture.ring.next_seq
            out["capture_errors"] = self.capture.errors
            out["capture_truncated"] = self.capture.truncated
            out["iface"] = {
                "name": self.capture.iface,
                "rx_crc_errors": self._rx_crc_errors(self.capture.iface),
            }
        return out

    def _rx_crc_errors(self, iface: str) -> int | None:
        """The interface's receive CRC error count; None if the kernel does not say."""
        try:
            return int((self.net_sysfs / iface / "statistics" / "rx_crc_errors").read_text())
        except (OSError, ValueError):
            return None

    def feed(self, first: int, max_bytes: int) -> dict[str, object]:
        """As a retransmission server answers: the messages sent from `first` on, up to
        `max_bytes` of them (at least one), for a host that joins after the start."""
        publisher = self.kx.exchange.publisher
        # every message is a byte at least: no more than max_bytes of them can fit
        end = min(publisher.next_sequence - 1, first - 1 + max_bytes)
        sent = publisher.history[first - 1 : end]
        out: list[str] = []
        size = 0
        for m in sent:
            if out and size + len(m) > max_bytes:
                break
            out.append(m.hex())
            size += len(m)
        return {"session": publisher.session, "first": first, "messages": out}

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


def _result(line: bytes) -> Any:
    answer = json.loads(line)
    if not answer["ok"]:
        raise ControlError(answer["error"])
    return answer["result"]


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
        return _result(line)

    def take_tap(self) -> int:
        """The daemon's TAP device, opened for this process: frames written to it reach the
        exchange's kernel. The caller owns the descriptor."""
        self.sock.sendall(b'{"cmd": "tap"}\n')
        # read past the line buffer: the descriptor comes with the answer's first bytes, and
        # nothing else is in flight, so the buffer holds nothing
        data, fds, _, _ = socket.recv_fds(self.sock, MAX_LINE, 1)
        line = bytearray(data)
        try:
            while line and not line.endswith(b"\n"):
                more = self.sock.recv(MAX_LINE)
                if not more:
                    break
                line += more
            if not line:
                raise ConnectionError("the daemon closed the control channel")
            _result(bytes(line))
            if not fds:
                raise ControlError("the daemon sent no descriptor")
        except Exception:
            for fd in fds:
                os.close(fd)
            raise
        return fds[0]

    def close(self) -> None:
        self._file.close()
        self.sock.close()
