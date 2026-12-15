"""The lab in one process: the host's TCP client and feed copy on the NIC model's port 0, cabled to
the exchange's own network stack."""

from __future__ import annotations

import random

from sw.book.market import MarketBook
from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.pktio.cable import Cable, Captured, Direction
from sw.pktio.feed import FeedCopy
from sw.pktio.profile import Profile, apply_port_roles
from sw.proto import soupbintcp
from sw.proto.model import Value
from tools.mock_titan.engine import InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange, ServerSession
from tools.mock_titan.netstack import Connection, NetStack

PROFILE = Profile()
EXCHANGE_MAC = bytes.fromhex("b49691000001")
SPECS = [InstrumentSpec(7, "SIMA"), InstrumentSpec(9, "SIMB", partition=1)]
T0 = 1_798_675_200 * 1_000_000_000
MS = 1_000_000


class Lab:
    def __init__(self) -> None:
        self.t = T0
        self.card = MockNic(flows=2)
        self.nic = Nic(self.card)
        apply_port_roles(self.nic, PROFILE)
        self.exchange = Exchange(SPECS, [Account("CARD01", "pw", 0)])
        self.exchange.start(self.t)
        self.stack = NetStack(EXCHANGE_MAC, PROFILE.exchange_ip, lambda: self.t, rto_ns=50 * MS)
        self.stack.listen(PROFILE.session_ports[0])
        self.captured: list[Captured] = []
        self.cable = Cable(self.card, 0, self.stack, lambda: self.t, [self.captured.append])
        self.sessions: list[tuple[Connection, ServerSession]] = []

    def step(self) -> None:
        """One millisecond of the exchange's side."""
        self.t += MS
        self.cable.pump()
        for conn in self.stack.accept():
            self.sessions.append((conn, self.exchange.connect(0, self.t)))
        for conn, session in self.sessions:
            data = conn.take()
            if data:
                session.receive(self.t, data)
            session.poll(self.t)
            out = session.take()
            if out and not session.closed:
                conn.send(out)
        for packet in self.exchange.publisher.flush():
            self.stack.send_multicast(
                PROFILE.feed_group, PROFILE.feed_udp_port, 50000, packet.encode()
            )
        self.stack.poll()
        self.cable.pump()

    def now(self) -> float:
        """The host's clock: each look at it lets the exchange's side run a millisecond."""
        self.step()
        return self.t / 1e9


def login() -> bytes:
    values: dict[str, Value] = {
        "username": "CARD01",
        "password": "pw",
        "requested_session": "",
        "requested_sequence_number": 0,
    }
    return soupbintcp.encode("login_request", values)


def test_a_session_and_the_feed_share_the_cable() -> None:
    lab = Lab()
    local = Endpoint(PROFILE.card_mac, PROFILE.card_ip, PROFILE.local_ports[0])
    client = TcpClient(
        lab.nic, 0, local, PROFILE.exchange_ip, PROFILE.session_ports[0], now=lab.now, rto=0.05
    )
    client.connect()
    assert client.remote_mac == EXCHANGE_MAC
    client.send(login())
    reader = soupbintcp.PacketReader()
    got: list[str] = []

    def replied() -> bool:
        got.extend(p.name for p in reader.feed(client.take()))
        return bool(got)

    client._wait(replied, 1.0, "no reply")
    assert got[0] == "login_accepted" and lab.exchange.stats.logins == 1

    rng = random.Random(5)
    copy = FeedCopy(MarketBook(), PROFILE.feed_group, PROFILE.feed_udp_port)
    for n in range(300):  # the market moves while the session idles
        spec = rng.choice(SPECS)
        lab.exchange.apply(
            lab.exchange.engine.enter(
                lab.t, "BOT", f"T{n}", spec.order_book_id, rng.choice("BS"),
                rng.randrange(1, 9), 100 + rng.randrange(-5, 6),
            )
        )  # fmt: skip
        client.poll()
        lab.now()
        for frame in client.other:
            copy.on_bytes(frame)
        client.other.clear()
    client.poll()
    for frame in client.other:
        copy.on_bytes(frame)
    for spec in SPECS:
        for side in "BS":
            book = copy.book.book(spec.order_book_id).depth(side)
            assert [(lv.price, lv.quantity, lv.orders) for lv in book] == lab.exchange.engine.books[
                spec.order_book_id
            ].depth(side)
    assert not copy.book.problems and copy.stats.datagrams > 10
    assert lab.card.hot[0], "the feed reaches the hot path too"
    directions = {c.direction for c in lab.captured}
    assert directions == {Direction.FROM_CARD, Direction.TO_CARD}
    assert lab.cable.stats.rx_crc_errors == 0


def test_poisoned_frames_never_reach_the_exchange() -> None:
    lab = Lab()
    frame = bytes(PROFILE.card_mac) + b"\x00" * 54
    lab.nic.send(0, [EXCHANGE_MAC + frame[6:]], poison=True)
    lab.cable.pump()
    assert lab.cable.stats.rx_crc_errors == 1 and lab.stack.stats.frames_in == 0
    assert [(c.direction, c.bad_fcs) for c in lab.captured] == [(Direction.FROM_CARD, True)]
