"""The lab exchange: the matching engine, its market data and its SoupBinTCP/OUCH order sessions.

`Exchange` owns the engine and the publisher. Every order, whether from a session or from a player
inside the exchange, goes through `apply`. The book events go to the market data, and each
participant event becomes an OUCH reply in its owner's sequenced stream.

A `ServerSession` is one TCP connection's SoupBinTCP server, with no I/O of its own:
- `receive(now, data)` takes the bytes the client sent;
- `poll(now)` runs the timers: a server heartbeat after a second of silence, and the end of a client
  that has been quiet too long;
- `take()` returns the bytes to send.

The same session runs over the virtual cable, over kernel sockets, and in tests.

The order server makes the checks an exchange makes on a client:
- **Tokens:** an Order Token that repeats within the day is rejected and counted.
- **Throttle:** more than `throttle` orders, cancels and replaces in any one second is a breach. The
  message is rejected (or, for a cancel, ignored) and counted.

Both counts are what the tests of the card's order path look at.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from sw.proto import ouch, soupbintcp
from sw.proto.codec import Decoded, UnknownMessage
from sw.proto.model import Value
from sw.proto.moldudp64 import Packet
from tools.mock_titan.engine import (
    BOOK_EVENTS,
    Accepted,
    Added,
    Canceled,
    CancelReason,
    Engine,
    Event,
    Fill,
    InstrumentSpec,
    RejectCode,
    Rejected,
)
from tools.mock_titan.publisher import NS_PER_SECOND, Publisher

NS_PER_DAY = 86_400 * NS_PER_SECOND
ORDER_ON_BOOK, ORDER_NOT_ON_BOOK = 1, 2


@dataclass(frozen=True)
class Account:
    username: str
    password: str
    partition: int


@dataclass
class Stats:
    logins: int = 0
    login_rejects: int = 0
    orders: int = 0
    duplicate_tokens: int = 0
    throttle_breaches: int = 0
    malformed: int = 0
    timeouts: int = 0


class State(Enum):
    LOGIN = "login"  # connected, waiting for a login request
    OPEN = "open"
    CLOSED = "closed"


@dataclass
class Stream:
    """An owner's sequenced OUCH messages for the day, kept for a re-login to replay."""

    messages: list[bytes] = field(default_factory=list)


class Exchange:
    def __init__(
        self,
        instruments: list[InstrumentSpec],
        accounts: list[Account],
        session: str = "SIM0000001",
        throttle: int = 100,
        heartbeat_ns: int = NS_PER_SECOND,
        timeout_ns: int = 15 * NS_PER_SECOND,
        cancel_on_disconnect: bool = True,
    ) -> None:
        self.instruments = instruments
        self.engine = Engine(instruments)
        self.publisher = Publisher(session)
        self.session = session
        self.accounts = {a.username: a for a in accounts}
        self.throttle = throttle
        self.heartbeat_ns = heartbeat_ns
        self.timeout_ns = timeout_ns
        self.cancel_on_disconnect = cancel_on_disconnect
        self.stats = Stats()
        self.streams: dict[str, Stream] = {}
        self.sessions: list[ServerSession] = []
        self.listeners: list[Callable[[list[Event]], None]] = []  # see every event, e.g. a console

    def start(self, now_ns: int) -> None:
        self.publisher.start(now_ns, self.instruments)

    def connect(self, partition: int, now_ns: int | None = None) -> ServerSession:
        """A new TCP connection to the partition's order port, made at `now_ns` if given: a
        connection that then never sends a byte times out like a silent client."""
        self.sessions = [s for s in self.sessions if not s.closed]
        s = ServerSession(self, partition)
        s._last_in = now_ns
        self.sessions.append(s)
        return s

    def stream(self, owner: str) -> Stream:
        return self.streams.setdefault(owner, Stream())

    def apply(self, events: list[Event]) -> None:
        """Publish the book events and answer each participant event in its owner's stream."""
        self.publisher.on_events([e for e in events if isinstance(e, BOOK_EVENTS)])
        rested = {e.order_id for e in events if isinstance(e, Added)}
        for e in events:
            answer = _reply(e, rested)
            if answer is not None:
                owner, reply = answer
                self.stream(owner).messages.append(reply)
                for s in self.sessions:
                    if s.username == owner and s.state is State.OPEN:
                        s.push_sequenced(reply)
            if isinstance(e, Rejected) and e.code is RejectCode.DUPLICATE_TOKEN:
                self.stats.duplicate_tokens += 1
        for listener in self.listeners:
            listener(events)

    def end_of_day(self, now_ns: int) -> list[Packet]:
        """Cancels every order left, ends every session with SoupBinTCP's end of session, and
        closes the market data: returns its last packets, ending with MoldUDP64's end of session."""
        for owner in sorted({o.owner for o in self.engine.orders.values()}):
            self.apply(self.engine.cancel_all(now_ns, owner))
        for s in self.sessions:
            if s.state is State.OPEN:
                s.out += soupbintcp.encode("end_of_session")
            s.close(now_ns, "end of session", cancel=False)
        return self.publisher.end(now_ns)


def _reply(e: Event, rested: set[int]) -> tuple[str, bytes] | None:
    """(owner, OUCH message) for a participant event."""
    ts = e.time_ns % NS_PER_DAY
    if isinstance(e, Accepted):
        return e.owner, ouch.encode(
            "order_accepted",
            {
                "timestamp": ts,
                "order_token": e.token,
                "order_book_id": e.order_book_id,
                "side": e.side,
                "order_id": e.order_id,
                "quantity": e.quantity,
                "price": e.price,
                "time_in_force": e.time_in_force,
                "open_close": 0,
                "client_account": "",
                "order_state": ORDER_ON_BOOK if e.order_id in rested else ORDER_NOT_ON_BOOK,
                "customer_info": "",
                "exchange_info": "",
                "pre_trade_quantity": e.quantity,
                "display_quantity": 0,
                "client_category": 1,
                "reserved_1": "",
            },
        )
    if isinstance(e, Rejected):
        values: dict[str, Value] = {"timestamp": ts, "order_token": e.token, "reject_code": e.code}
        return e.owner, ouch.encode("order_rejected", values)
    if isinstance(e, Fill):
        return e.owner, ouch.encode(
            "order_executed",
            {
                "timestamp": ts,
                "order_token": e.token,
                "order_book_id": e.order_book_id,
                "traded_quantity": e.quantity,
                "trade_price": e.price,
                "execution_number": e.match_id,
                "match_group_number": 0,
                "deal_source": 1,
                "match_attributes": int(e.aggressor),
            },
        )
    if isinstance(e, Canceled):
        return e.owner, ouch.encode(
            "order_canceled",
            {
                "timestamp": ts,
                "order_token": e.token,
                "order_book_id": e.order_book_id,
                "side": e.side,
                "order_id": e.order_id,
                "reason": e.reason,
            },
        )
    return None


class ServerSession:
    def __init__(self, exchange: Exchange, partition: int) -> None:
        self.exchange = exchange
        self.partition = partition
        self.state = State.LOGIN
        self.username = ""
        self.reason = ""  # why it closed
        self.out = b""
        self._buffer = b""
        self._traffic = False  # sequenced data queued since the last poll
        self._last_in: int | None = None
        self._last_out: int | None = None
        self._recent: deque[int] = deque()  # arrival times of the last second's order messages

    # The stream

    def receive(self, now_ns: int, data: bytes) -> None:
        if self.state is State.CLOSED:
            return
        self._last_in = now_ns
        if self._last_out is None:
            self._last_out = now_ns
        self._buffer += data
        while len(self._buffer) >= 2:  # each packet is handled before the next is decoded
            end = 2 + int.from_bytes(self._buffer[:2], "big")
            if len(self._buffer) < end:
                return
            raw, self._buffer = self._buffer[:end], self._buffer[end:]
            try:
                packet = soupbintcp.decode(raw)
            except (ValueError, UnknownMessage):
                self.exchange.stats.malformed += 1
                self.close(now_ns, "malformed packet")
                return
            self._packet(now_ns, packet)
            if self.closed:  # the packet ended the session
                return

    def poll(self, now_ns: int) -> None:
        if self.state is State.CLOSED or self._last_in is None:
            return
        if now_ns - self._last_in > self.exchange.timeout_ns:
            self.exchange.stats.timeouts += 1
            self.close(now_ns, "client timeout")
            return
        if self._traffic:  # replies sent since the last poll count as traffic
            self._last_out, self._traffic = now_ns, False
        quiet = now_ns - (self._last_out if self._last_out is not None else now_ns)
        if self.state is State.OPEN and quiet >= self.exchange.heartbeat_ns:
            self._send(now_ns, soupbintcp.encode("server_heartbeat"))

    @property
    def closed(self) -> bool:
        return self.state is State.CLOSED

    def take(self) -> bytes:
        out, self.out = self.out, b""
        return out

    def push_sequenced(self, message: bytes) -> None:
        self.out += soupbintcp.encode("sequenced_data", payload=message)
        self._traffic = True

    def close(self, now_ns: int, reason: str, cancel: bool = True) -> None:
        if self.state is State.CLOSED:
            return
        was_open = self.state is State.OPEN
        self.state, self.reason = State.CLOSED, reason
        if was_open and cancel and self.exchange.cancel_on_disconnect:
            self.exchange.apply(self.exchange.engine.cancel_all(now_ns, self.username))

    # Packets

    def _send(self, now_ns: int, packet: bytes) -> None:
        self.out += packet
        self._last_out = now_ns

    def _packet(self, now_ns: int, p: Decoded) -> None:
        if self.state is State.LOGIN:
            if p.name == "login_request":
                self._login(now_ns, p)
            else:
                self.exchange.stats.malformed += 1
                self.close(now_ns, f"{p.name} before login")
            return
        if p.name == "client_heartbeat":
            return
        if p.name == "logout_request":
            self.close(now_ns, "logout")
        elif p.name == "unsequenced_data":
            self._order(now_ns, p.payload)
        elif p.name != "debug":
            self.exchange.stats.malformed += 1
            self.close(now_ns, f"unexpected {p.name}")

    def _login(self, now_ns: int, p: Decoded) -> None:
        ex = self.exchange
        account = ex.accounts.get(p.text("username"))
        busy = any(
            s is not self and s.state is State.OPEN and s.username == p.text("username")
            for s in ex.sessions
        )
        code = ""
        if (
            account is None
            or account.password != p.text("password")
            or account.partition != self.partition
        ):
            code = "A"
        elif p.text("requested_session") not in ("", ex.session) or busy:
            code = "S"
        if code:
            ex.stats.login_rejects += 1
            self._send(now_ns, soupbintcp.encode("login_rejected", {"reject_reason_code": code}))
            self.close(now_ns, "login rejected")
            return
        assert account is not None
        stream = ex.stream(account.username)
        value = p["requested_sequence_number"]  # blank means "the next one"
        requested = value if isinstance(value, int) else 0
        first = (
            requested if 1 <= requested <= len(stream.messages) + 1 else len(stream.messages) + 1
        )
        ex.stats.logins += 1
        self.state, self.username = State.OPEN, account.username
        accepted: dict[str, Value] = {"session": ex.session, "sequence_number": first}
        self._send(now_ns, soupbintcp.encode("login_accepted", accepted))
        for message in stream.messages[first - 1 :]:
            self.push_sequenced(message)

    def _order(self, now_ns: int, payload: bytes) -> None:
        ex = self.exchange
        try:
            msg = ouch.decode(payload)
        except (ValueError, UnknownMessage):
            ex.stats.malformed += 1
            return
        if msg.name not in ("enter_order", "replace_order", "cancel_order"):
            ex.stats.malformed += 1  # a server message sent by the client
            return
        while self._recent and now_ns - self._recent[0] >= NS_PER_SECOND:
            self._recent.popleft()
        throttled = len(self._recent) >= ex.throttle
        self._recent.append(now_ns)
        if throttled:
            ex.stats.throttle_breaches += 1
        ex.stats.orders += 1
        who = self.username
        if msg.name == "enter_order":
            token = msg.text("order_token")
            if throttled:
                ex.apply([Rejected(now_ns, who, token, RejectCode.THROTTLED)])
                return
            ex.apply(
                ex.engine.enter(
                    now_ns, who, token, msg.number("order_book_id"), msg.text("side"),
                    msg.number("quantity"), msg.number("price"), msg.number("time_in_force"),
                    self.partition,
                )
            )  # fmt: skip
        elif msg.name == "replace_order":
            new = msg.text("replacement_order_token")
            if throttled:
                ex.apply([Rejected(now_ns, who, new, RejectCode.THROTTLED)])
                return
            ex.apply(
                ex.engine.replace(
                    now_ns, who, msg.text("existing_order_token"), new,
                    msg.number("quantity"), msg.number("price"), self.partition,
                )
            )  # fmt: skip
        elif not throttled:  # a cancel; a throttled one is dropped: OUCH has no reply for it
            ex.apply(ex.engine.cancel(now_ns, who, msg.text("order_token"), CancelReason.USER))
