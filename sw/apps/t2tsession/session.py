"""One partition's order session: SoupBinTCP over the host's TCP client, handed to the card.

`OrderSession` logs in over a `TcpClient`, keeps the session alive, and tracks every order it sent
from the exchange's replies. Once logged in, `hand_off` gives the TCP connection to a card flow.
From then on:
- **Orders** go through the card's stamp: the host sends them with their Order Token zero, and the
  card fills in the next token from its counter.
- **Heartbeats** go through the stamp too, without a token, since only the card knows SEQ.
- **Replies** still arrive on the host, which reads them and keeps the card's ACK current.

The session predicts the token the card will stamp, so it can file each order under its token
before the reply comes. `take_back` returns the connection to the host, which carries on from the
card's counter.

Tokens are decimal, 14 digits, right after the OUCH type byte. Each partition draws from its own
range (`token_base`), so tokens are unique across partitions.

There is no I/O here beyond the `TcpClient`. `poll()` does the work: it reads replies, answers
timers and sends heartbeats. It is driven by the caller's clock.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from sw.flow.tcp import Counter, State, TcpClient
from sw.hal.flows import CtrFormat, Flows
from sw.proto import ouch, soupbintcp
from sw.proto.codec import Decoded
from sw.proto.model import Value

HEARTBEAT_S = 1.0  # SoupBinTCP: a client heartbeat after a second without sending
SERVER_TIMEOUT_S = 15.0
TOKEN_DIGITS = 14
TOKEN_AT = 4  # SoupBinTCP length (2), packet type (1), OUCH type (1)
OUCH_TYPE_AT = 3
TOKEN = Counter(CtrFormat.DEC, TOKEN_DIGITS, TOKEN_AT, OUCH_TYPE_AT, ord("O"))


class SessionError(RuntimeError):
    pass


class SessionState(Enum):
    CLOSED = "closed"
    LOGGING_IN = "logging in"
    OPEN = "open"
    ENDED = "ended"  # the server sent end of session, or logged us out


class OrderStatus(Enum):
    SENT = "sent"
    LIVE = "live"  # accepted and on the book
    DONE = "done"  # accepted, then filled or canceled, or never rested
    REJECTED = "rejected"
    UNSENT = "unsent"  # sent through the card but never on the line (cut short)


@dataclass
class Order:
    token: str
    order_book_id: int
    side: str
    quantity: int
    price: int
    time_in_force: int
    status: OrderStatus = OrderStatus.SENT
    order_id: int = 0
    filled: int = 0
    reject_code: int = 0
    cancel_reason: int = 0
    by_card: bool = False
    by_trigger: bool = False  # sent by the card's trigger, not by the host


@dataclass
class Fill:
    token: str
    quantity: int
    price: int
    match: int


def token_text(value: int) -> str:
    return f"{value:0{TOKEN_DIGITS}d}"


@dataclass
class OrderSession:
    client: TcpClient
    username: str
    password: str
    now: Callable[[], float]
    token_base: int = 1
    state: SessionState = SessionState.CLOSED
    next_sequence: int = 1  # of the next sequenced message from the server
    session: str = ""  # the server's session name, asked for again on a new login
    next_token: int = 0
    orders: dict[str, Order] = field(default_factory=dict)
    fills: list[Fill] = field(default_factory=list)
    replies: list[Decoded] = field(default_factory=list)  # every OUCH reply, in order
    heartbeats_sent: int = 0
    _reader: soupbintcp.PacketReader = field(default_factory=soupbintcp.PacketReader)
    _last_sent: float = 0.0
    _last_heard: float = 0.0
    _reject: str = ""
    _card_tokens: list[list[int]] = field(default_factory=list)  # [first, end) per hand-off
    _waiting: list[Order] = field(default_factory=list)  # host orders on the card, no token yet
    _host_sent: int = 0  # host orders sent through the card since the hand-off
    _matches: set[int] = field(default_factory=set)  # execution numbers already filed

    def __post_init__(self) -> None:
        if not self.next_token:
            self.next_token = self.token_base

    @property
    def on_card(self) -> bool:
        return self.client.owned

    # Session

    def login(self, timeout: float = 2.0, client: TcpClient | None = None) -> None:
        """Connect if needed, log in, and replay what was missed since `next_sequence`.

        After a logout, or a lost connection, pass a new `client` (same port is fine): the order
        table, `next_sequence` and `next_token` carry over, so the replay updates the orders.
        """
        if client is not None:
            if self.on_card:
                raise SessionError("take the connection back from the card before replacing it")
            self.client, self._reader = client, soupbintcp.PacketReader()
        if self.client.state is State.CLOSED:
            self.client.connect()
        elif self.client.state is not State.ESTABLISHED:
            raise SessionError("this connection is finished: log in with a new client")
        values: dict[str, Value] = {
            "username": self.username,
            "password": self.password,
            "requested_session": self.session,
            "requested_sequence_number": self.next_sequence,
        }
        self.state, self._reject = SessionState.LOGGING_IN, ""
        self._send(soupbintcp.encode("login_request", values))
        self._wait(lambda: self.state is not SessionState.LOGGING_IN, timeout, "no login reply")
        if self.state is not SessionState.OPEN:
            raise SessionError(f"login rejected ({self._reject})")

    def logout(self, timeout: float = 2.0) -> None:
        """Log out and close the connection. The server says nothing more on it: the cancels of
        orders left resting come in the replay of the next login."""
        self._need_open()
        if self.on_card:
            raise SessionError("take the connection back from the card before logging out")
        self._send(soupbintcp.encode("logout_request"))
        self.state = SessionState.CLOSED
        self.client.close(timeout)
        self._read(self.client.take())

    def poll(self) -> None:
        """Read replies, and send a heartbeat after a second without sending."""
        self.client.poll()
        self._read(self.client.take())
        if self.state is SessionState.OPEN and self.now() - self._last_sent >= HEARTBEAT_S:
            self.heartbeats_sent += 1
            self._send(soupbintcp.encode("client_heartbeat"))

    @property
    def server_silent(self) -> bool:
        """The server has sent nothing for longer than its heartbeats allow."""
        return self.state is SessionState.OPEN and self.now() - self._last_heard > SERVER_TIMEOUT_S

    # Hand-off

    def hand_off(self, flows: Flows, flow: int) -> None:
        """Give the connection to card flow `flow`; it stamps tokens from `next_token` on."""
        self._need_open()
        self.client.flush()
        self.client.give_to_fpga(flows, flow, TOKEN, self.next_token)
        self._card_tokens.append([self.next_token, -1])  # open until the take-back
        self._host_sent = 0

    def take_back(self) -> None:
        """Take the connection back; the card's counter is the next token.

        The card stamped one token per order it sent, the trigger's and the host's. Fewer
        tokens than host orders means some of them never went out (a frame cut short on the
        line), so it raises once the connection is back on the host."""
        first, self.next_token = self._card_tokens[-1][0], self.client.take_back()
        self._card_tokens[-1][1] = self.next_token
        if self.next_token - first < self._host_sent:
            stamped = self.next_token - first
            raise SessionError(
                f"the card stamped {stamped} orders; the host sent {self._host_sent}"
            )

    # Orders

    def enter(
        self, order_book_id: int, side: str, quantity: int, price: int, time_in_force: int = 0
    ) -> Order:
        """Send an order; through the card's stamp while the card owns the connection.

        On the card, the trigger may send orders of its own at any moment, so the token is not
        known until the exchange accepts the order: until then `token` is empty."""
        self._need_open()
        on_card = self.on_card
        token = "" if on_card else token_text(self.next_token)
        values: dict[str, Value] = {
            "order_token": token,
            "order_book_id": order_book_id,
            "side": side,
            "quantity": quantity,
            "price": price,
            "time_in_force": time_in_force,
            "open_close": 0,
            "client_account": "",
            "customer_info": "",
            "exchange_info": "",
            "display_quantity": 0,
            "client_category": 1,
            "reserved_1": "",
        }
        packet = soupbintcp.encode("unsequenced_data", payload=ouch.encode("enter_order", values))
        order = Order(
            token, order_book_id, side, quantity, price, time_in_force, by_card=self.on_card
        )
        if on_card:  # a send that fails never reached the card
            self._send(packet, stamp_token=True)
            self._waiting.append(order)
            self._host_sent += 1
            return order
        self.orders[token] = order
        self.next_token += 1
        self._send(packet)  # on the host even a send that raises is queued and retransmitted
        return order

    def cancel(self, token: str) -> None:
        self._need_open()
        payload = ouch.encode("cancel_order", {"order_token": token})
        self._send(soupbintcp.encode("unsequenced_data", payload=payload))

    def live(self) -> list[Order]:
        return [o for o in self.orders.values() if o.status in (OrderStatus.SENT, OrderStatus.LIVE)]

    # Internals

    def _card_sent(self, token: str) -> bool:
        """Whether the card stamped `token` on its own, while it owned the connection."""
        if not token.isdigit():
            return False
        value = int(token)
        live = self.client.card_token() if self.on_card else -1
        return any(first <= value < (end if end >= 0 else live) for first, end in self._card_tokens)

    def _file_card_token(self, m: Decoded) -> Order | None:
        """The order behind the first reply for a token the card stamped.

        The exchange answers in the order the card stamped, so each such token is the oldest
        host order still waiting, if its Accepted matches it, or else the trigger's. A host
        order passed over that way never went out. A Rejected carries only the token: it goes
        to the oldest waiting host order if there is one."""
        token = m.text("order_token")
        if not self._card_sent(token):
            return None
        order: Order | None = None
        if m.name == "order_accepted":
            fields = (
                m.number("order_book_id"), m.text("side"), m.number("quantity"),
                m.number("price"), m.number("time_in_force"),
            )  # fmt: skip
            for k, waiting in enumerate(self._waiting):
                if (waiting.order_book_id, waiting.side, waiting.quantity, waiting.price,
                        waiting.time_in_force) == fields:  # fmt: skip
                    for lost in self._waiting[:k]:
                        lost.status = OrderStatus.UNSENT
                    order, self._waiting = waiting, self._waiting[k + 1 :]
                    break
            else:
                order = Order(token, *fields, by_card=True, by_trigger=True)
        elif m.name == "order_rejected":
            if self._waiting:
                order = self._waiting.pop(0)
            else:
                order = Order(token, 0, "", 0, 0, 0, by_card=True, by_trigger=True)
        if order is not None:
            order.token = token
            self.orders[token] = order
        return order

    def _need_open(self) -> None:
        if self.state is not SessionState.OPEN:
            raise SessionError(f"the session is {self.state.value}")

    def _send(self, packet: bytes, stamp_token: bool = False) -> None:
        """On the card, a packet goes through the stamp: an order with its token zeroed for the
        card to fill in, anything else without a token."""
        if self.on_card:
            self.client.send_order(packet, with_token=stamp_token)
        else:
            self.client.send(packet)
        self._last_sent = self.now()

    def _wait(self, done: Callable[[], bool], timeout: float, what: str) -> None:
        deadline = self.now() + timeout
        while not done():
            if self.now() >= deadline:
                raise SessionError(what)
            self.poll()

    def _read(self, data: bytes) -> None:
        if data:
            self._last_heard = self.now()
            for packet in self._reader.feed(data):
                self._packet(packet)

    def _packet(self, p: Decoded) -> None:
        if p.name == "login_accepted":
            self.state = SessionState.OPEN
            self.session = p.text("session").strip()
            self.next_sequence = p.number("sequence_number")
        elif p.name == "login_rejected":
            self.state, self._reject = SessionState.CLOSED, p.text("reject_reason_code")
        elif p.name == "sequenced_data":
            self.next_sequence += 1
            self._reply(ouch.decode(p.payload))
        elif p.name == "end_of_session":
            self.state = SessionState.ENDED

    def _reply(self, m: Decoded) -> None:
        self.replies.append(m)
        order = self.orders.get(m.text("order_token"))
        if order is None:
            order = self._file_card_token(m)
        if order is None:
            return  # an order from an earlier run of this account, replayed
        if m.name == "order_accepted":
            order.order_id = m.number("order_id")
            order.status = OrderStatus.LIVE if m.number("order_state") == 1 else OrderStatus.DONE
        elif m.name == "order_rejected":
            order.status, order.reject_code = OrderStatus.REJECTED, m.number("reject_code")
        elif m.name == "order_executed":
            if m.number("execution_number") in self._matches:
                return  # replayed after a login that asked for messages already read
            self._matches.add(m.number("execution_number"))
            quantity = m.number("traded_quantity")
            order.filled += quantity
            self.fills.append(
                Fill(order.token, quantity, m.number("trade_price"), m.number("execution_number"))
            )
            if order.filled >= order.quantity:
                order.status = OrderStatus.DONE
        elif m.name == "order_canceled":
            order.status, order.cancel_reason = OrderStatus.DONE, m.number("reason")
