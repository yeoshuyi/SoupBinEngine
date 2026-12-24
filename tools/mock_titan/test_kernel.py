"""Tests of the exchange daemon on kernel sockets.

The loopback tests need no privileges. The namespace test runs only with `SOUPBIN_NETNS=1`
(it needs `sudo -n`): a veth pair, one end moved into a namespace by `scripts/exch_netns.sh`, the
daemon in there, and a client in the root namespace on the other end.
"""

from __future__ import annotations

import os
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from sw.pktio.profile import Profile
from sw.proto import itch, moldudp64, ouch, soupbintcp
from sw.proto.codec import Decoded
from tools.mock_titan import control, kernel
from tools.mock_titan.bots import Players, standard_bots
from tools.mock_titan.control import ControlClient, ControlError, ControlServer, FillLog
from tools.mock_titan.engine import Fill
from tools.mock_titan.exchange import Exchange
from tools.mock_titan.kernel import KernelExchange
from tools.mock_titan.netns import (
    NETNS,
    SCRIPT,
    SKIP_REASON,
    link_exists,
    python_in_ns,
    stop_all_in,
    sudo,
)
from tools.mock_titan.test_session import ACCOUNTS, SPECS, login, order
from tools.mock_titan.wire import FrameRing, WireCapture

TIMEOUT = 5.0


class Daemon:
    """A KernelExchange on loopback, served by a thread, with its control channel."""

    def __init__(self, tmp: Path, bots: bool = False, tap: str | None = None) -> None:
        self.feed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.feed.bind(("127.0.0.1", 0))
        self.feed.settimeout(TIMEOUT)
        exchange = Exchange(SPECS, ACCOUNTS)
        self.kx = KernelExchange(
            exchange, Profile(), "127.0.0.1", feed_to=self.feed.getsockname(),
            session_ports=(0, 0),
        )  # fmt: skip
        self.kx.players = Players(exchange, standard_bots(SPECS, seed=1), self.kx.clock())
        for spec in SPECS:
            self.kx.players.set_mid(spec.order_book_id, 1000)
        for bot in self.kx.players.bots.values():
            bot.enabled = bots
        self.path = str(tmp / "exch.sock")
        self.control = ControlServer(self.kx, self.path, tap=tap)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        try:
            while not self.control.stopped:
                self.kx.serve_once()
        finally:
            self.control.close()
            self.kx.close()

    def client(self) -> ControlClient:
        return ControlClient(self.path)

    def stop(self) -> None:
        if self.thread.is_alive():
            c = self.client()
            c.call("stop")
            c.close()
            self.thread.join(TIMEOUT)
        self.feed.close()


@pytest.fixture
def daemon(tmp_path: Path) -> Iterator[Daemon]:
    d = Daemon(tmp_path)
    yield d
    d.stop()


class Session:
    """A SoupBinTCP client on a kernel socket."""

    def __init__(self, address: tuple[str, int]) -> None:
        self.sock = socket.create_connection(address, TIMEOUT)
        self.reader = soupbintcp.PacketReader()
        self.packets: list[Decoded] = []

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def wait(self, ok: Callable[[list[Decoded]], bool]) -> list[Decoded]:
        deadline = time.monotonic() + TIMEOUT
        while not ok(self.packets):
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out; got {[p.name for p in self.packets]}")
            data = self.sock.recv(65536)
            if not data:
                raise AssertionError("the exchange closed the connection")
            self.packets += self.reader.feed(data)
        return self.packets

    def replies(self) -> list[str]:
        return [ouch.decode(p.payload).name for p in self.packets if p.name == "sequenced_data"]

    def close(self) -> None:
        self.sock.close()


def named(name: str) -> Callable[[list[Decoded]], bool]:
    return lambda packets: any(p.name == name for p in packets)


def until(
    check: Callable[[], bool], what: str, step: Callable[[], None] = lambda: None,
    timeout: float = TIMEOUT,
) -> None:  # fmt: skip
    deadline = time.monotonic() + timeout
    while True:
        step()
        if check():
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


def test_a_session_logs_in_and_trades_over_kernel_tcp(daemon: Daemon) -> None:
    s = Session(("127.0.0.1", daemon.kx.ports[0]))
    s.send(login("CARD01"))
    s.wait(named("login_accepted"))
    s.send(order("T1", side="S", qty=5, price=1000))
    s.wait(lambda _: "order_accepted" in s.replies())
    c = daemon.client()
    c.call("order", order_book_id=7, side="B", quantity=5, price=1000)  # a player lifts it
    s.wait(lambda _: "order_executed" in s.replies())
    s.send(order("T1"))  # the token again
    s.wait(lambda _: "order_rejected" in s.replies())
    status = c.call("status")
    assert status["stats"]["duplicate_tokens"] == 1 and status["stats"]["logins"] == 1
    ours = {p["name"]: p for p in status["participants"] if p["ours"]}
    assert (ours["CARD01"]["orders"], ours["CARD01"]["fills"], ours["CARD01"]["traded"]) == (
        1,
        1,
        5,
    )
    assert [x["username"] for x in status["sessions"]] == ["CARD01"]
    s.close()
    c.close()


def test_the_feed_goes_out_as_moldudp64_in_sequence(daemon: Daemon) -> None:
    c = daemon.client()
    for price in (990, 991, 992):
        c.call("order", order_book_id=7, side="B", quantity=1, price=price)
    expected, adds = 1, 0
    while adds < 3:
        packet = moldudp64.Packet.decode(daemon.feed.recv(2048))
        assert packet.sequence == expected  # none lost, none out of order
        expected = packet.next_sequence
        adds += sum(itch.decode(m).name == "add_order" for m in packet.messages)
    assert c.call("status")["feed"]["next_sequence"] >= expected
    c.close()


def test_a_lost_connection_cancels_its_orders(daemon: Daemon) -> None:
    s = Session(("127.0.0.1", daemon.kx.ports[1]))
    s.send(login("CARD02"))
    s.wait(named("login_accepted"))
    s.send(order("R1", obid=9, price=1))
    s.wait(lambda _: "order_accepted" in s.replies())
    c = daemon.client()

    def resting() -> int:
        ours = {p["name"]: p for p in c.call("status")["participants"] if p["ours"]}
        return int(ours["CARD02"]["resting"])

    assert resting() == 1
    s.close()
    until(lambda: resting() == 0, "the order to be canceled", timeout=0.5)  # before a heartbeat
    until(lambda: not c.call("status")["sessions"], "the session to go")
    c.close()


def test_the_bots_trade_on_the_wall_clock(tmp_path: Path) -> None:
    d = Daemon(tmp_path, bots=True)
    try:
        c = d.client()

        def quoted() -> bool:
            books = c.call("status")["books"]
            return all(b["bid"] is not None and b["ask"] is not None for b in books.values())

        until(quoted, "the market maker's quotes")
        until(lambda: any(p["orders"] for p in c.call("status")["participants"]), "bot orders")
        c.close()
    finally:
        d.stop()


def test_a_session_on_the_wrong_partition_is_refused(daemon: Daemon) -> None:
    s = Session(("127.0.0.1", daemon.kx.ports[1]))
    s.send(login("CARD01"))  # CARD01 trades partition 0
    s.wait(named("login_rejected"))
    s.close()


def test_the_control_channel(daemon: Daemon) -> None:
    mode = stat.S_IMODE(os.stat(daemon.path).st_mode)
    assert mode == 0o600
    c = daemon.client()
    assert c.call("bot", name="NOISE", enabled=True, rate_hz=50) == {
        "name": "NOISE", "enabled": True, "rate_hz": 50.0,
    }  # fmt: skip
    assert daemon.kx.players is not None and daemon.kx.players.bots["NOISE"].enabled
    for bad in (
        {"name": "NOBODY"},
        {"name": "NOISE", "rate_hz": 0},
        {"name": "NOISE", "enabled": 1},
    ):
        with pytest.raises(ControlError):
            c.call("bot", **bad)
    token = c.call("order", order_book_id=7, side="B", quantity=1, price=1)["token"]
    c.call("cancel", token=token)
    with pytest.raises(ControlError, match="side"):
        c.call("order", order_book_id=7, side="X", quantity=1, price=1)
    with pytest.raises(ControlError, match="rejected"):  # the engine takes day and IOC only
        c.call("order", order_book_id=7, side="B", quantity=1, price=1, time_in_force=5)
    c.call("mid", order_book_id=7, price=1200)
    assert daemon.kx.players.mids[7] == 1200
    with pytest.raises(ControlError, match="no command"):
        c.call("dance")
    c.sock.sendall(b"[1]\n")
    assert b'"ok": false' in c._file.readline()
    status = c.call("status")
    assert status["ports"] == daemon.kx.ports and {b["name"] for b in status["bots"]} == {
        "MM", "TAKER", "NOISE", "SELLER",
    }  # fmt: skip
    c.close()
    c = daemon.client()
    c.call("stop")
    daemon.thread.join(TIMEOUT)
    assert not daemon.thread.is_alive() and not os.path.exists(daemon.path)


def test_a_poll_gives_the_books_the_bots_and_every_fill_from_its_cursor(daemon: Daemon) -> None:
    c = daemon.client()
    c.call("order", order_book_id=7, side="S", quantity=3, price=1001)
    c.call("order", order_book_id=7, side="S", quantity=1, price=1002)
    first = c.call("poll", depth=1)
    assert first["books"]["7"] == {"B": [], "S": [[1001, 3, 1]]}  # one level deep
    assert first["fills"] == [] and first["fills_next"] == 0 and "frames" not in first
    assert {b["name"]: b["kind"] for b in first["bots"]}["MM"] == "MarketMaker"
    c.call("order", order_book_id=7, side="B", quantity=2, price=1001)
    p = c.call("poll", fills=first["fills_next"])
    assert [(f["side"], f["quantity"], f["price"]) for f in p["fills"]] == [
        ("S", 2, 1001), ("B", 2, 1001),  # the resting side, then the aggressor
    ]  # fmt: skip
    assert p["fills_next"] == 2 and p["fills_lost"] == 0
    assert p["books"]["7"]["S"] == [[1001, 1, 1], [1002, 1, 1]]
    again = c.call("poll", fills=p["fills_next"])
    assert again["fills"] == [] and again["fills_next"] == 2
    for bad in ({"depth": 51}, {"fills": -1}):
        with pytest.raises(ControlError):
            c.call("poll", **bad)
    c.close()


def test_a_poll_names_the_feed_sequence_its_ladders_stand_at(daemon: Daemon) -> None:
    """A host book compared with the ladders must be at the same message: the poll says which."""
    c = daemon.client()
    c.call("order", order_book_id=7, side="S", quantity=3, price=1001)
    for _ in range(100):  # the daemon's next step sends what the order put on the feed
        p = c.call("poll", depth=1)
        status = c.call("status")
        if p["feed_seq"] is not None and p["feed_seq"] == status["feed"]["next_sequence"] - 1:
            break
        time.sleep(0.01)
    else:
        raise AssertionError(f"the poll never stood at the feed's last message: {p['feed_seq']}")
    assert p["books"]["7"]["S"] == [[1001, 3, 1]]
    c.close()


def test_a_poll_with_a_capture_reports_the_interface_crc_errors(
    daemon: Daemon, tmp_path: Path
) -> None:
    capture = SimpleNamespace(iface="ens16f0", ring=FrameRing(8), errors=0, truncated=0)
    sysfs = tmp_path / "net"
    daemon.control.capture = cast(WireCapture, capture)  # the daemon thread reads these
    daemon.control.net_sysfs = sysfs
    c = daemon.client()
    try:
        assert c.call("poll")["iface"] == {"name": "ens16f0", "rx_crc_errors": None}  # no sysfs
        stats = sysfs / "ens16f0" / "statistics"
        stats.mkdir(parents=True)
        (stats / "rx_crc_errors").write_text("7\n")
        assert c.call("poll")["iface"] == {"name": "ens16f0", "rx_crc_errors": 7}
    finally:
        daemon.control.capture = None  # the stub has no socket to unwatch
        c.close()


def test_the_feed_replays_what_was_sent_a_page_at_a_time(daemon: Daemon) -> None:
    c = daemon.client()
    for n in range(30):
        c.call("order", order_book_id=7, side="S", quantity=1, price=1100 + n)
    until(lambda: c.call("status")["feed"]["next_sequence"] > 30, "the orders on the feed")
    sent = c.call("status")["feed"]["next_sequence"] - 1
    pages, at = [], 1
    while page := c.call("feed", **{"from": at, "max_bytes": 100})["messages"]:
        assert sum(len(m) // 2 for m in page) <= 100 or len(page) == 1
        pages.append(page)
        at += len(page)
    assert len(pages) > 1 and at == sent + 1  # every message sent, once, in order
    publisher = daemon.kx.exchange.publisher
    assert [bytes.fromhex(m) for p in pages for m in p] == publisher.history[:sent]
    for bad in ({"from": 0}, {"from": 1, "max_bytes": 0}, {"from": 1, "max_bytes": 1 << 30}):
        with pytest.raises(ControlError):
            c.call("feed", **bad)
    c.close()


def test_the_fill_log_says_what_it_no_longer_holds() -> None:
    log = FillLog()
    fill = Fill(1, "A", "t", 7, "B", 1, 1, 1, True)
    log([fill] * (control.FILLS + 5))
    fills, cursor, lost = log.since(0, limit=3)
    assert len(fills) == 3 and lost == 5 and cursor == 8
    fills, cursor, lost = log.since(cursor)
    assert len(fills) == control.POLL_FILLS and lost == 0
    assert log.since(log.next_seq + 7)[1:] == (log.next_seq + 7, 0)  # nothing yet, nothing lost


def test_the_frame_ring_hands_out_frames_from_a_cursor_by_size() -> None:
    ring = FrameRing(size=4)
    for n in range(6):
        ring.add(n, n % 2 == 0, bytes(100))
    frames, cursor, lost = ring.since(0, max_bytes=250)
    assert [f.seq for f in frames] == [2, 3] and cursor == 4 and lost == 2
    frames, cursor, lost = ring.since(cursor, max_bytes=10)  # at least one, whatever its size
    assert [f.seq for f in frames] == [4] and cursor == 5 and lost == 0
    assert ring.since(6, 1000) == ([], 6, 0)


def test_the_tap_is_handed_over_with_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_end, write_end = os.pipe()  # stands in for the TAP, which needs root to open
    opened: list[str] = []

    def fake_open(name: str) -> int:
        opened.append(name)
        return os.dup(write_end)

    monkeypatch.setattr(control, "open_tap", fake_open)
    d = Daemon(tmp_path, tap="lo")  # an interface that is there, as the check wants
    try:
        c = d.client()
        fd = c.take_tap()
        os.write(fd, b"frame")
        os.close(fd)
        assert os.read(read_end, 10) == b"frame" and opened == ["lo"]
        assert c.call("status")["ports"] == d.kx.ports  # the channel carries on as lines
        c.close()
    finally:
        d.stop()
        os.close(read_end)
        os.close(write_end)


def test_a_tap_that_cannot_be_opened_is_an_error(
    daemon: Daemon, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = daemon.client()
    with pytest.raises(ControlError, match="no TAP"):
        c.take_tap()
    c.close()

    def busy(name: str) -> int:
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(control, "open_tap", busy)
    (tmp_path / "b").mkdir()
    d = Daemon(tmp_path / "b", tap="lo")
    try:
        c = d.client()
        with pytest.raises(ControlError, match="busy"):
            c.take_tap()
        c.close()
    finally:
        d.stop()


def test_a_tap_that_is_not_there_is_refused_at_the_start(tmp_path: Path) -> None:
    # opening it would make a new TAP, which nothing answers on
    for name, why in (("sbe-none", "no interface"), ("x" * 16, "too long")):
        with pytest.raises(ControlError, match=why):
            Daemon(tmp_path, tap=name)


def test_a_capture_that_fails_to_read_counts_it_and_keeps_the_daemon_up() -> None:
    class Down:
        def recvmsg(self, *args: object) -> None:
            raise OSError(100, "Network is down")

    capture = WireCapture.__new__(WireCapture)  # the real socket needs root
    capture.sock, capture.errors, capture.truncated = Down(), 0, 0  # type: ignore[assignment]
    assert capture.read() == 0 and capture.errors == 1


def test_the_control_channel_refuses_what_would_wedge_or_split_the_exchange(daemon: Daemon) -> None:
    c = daemon.client()
    for rate in (1e9, 0.001):  # a bot due every nanosecond would never let the loop return
        with pytest.raises(ControlError, match="rate_hz"):
            c.call("bot", name="NOISE", rate_hz=rate)
    too_big = (("quantity", 2**70), ("quantity", 0), ("price", 2**31), ("price", 0),
               ("time_in_force", 2**40))  # fmt: skip
    for key, value in too_big:
        fields = {"order_book_id": 7, "side": "B", "quantity": 1, "price": 5, key: value}
        with pytest.raises(ControlError, match=key):
            c.call("order", **fields)
    assert c.call("status")["books"]["7"]["bid"] is None  # nothing booked
    c.sock.sendall(b"[" * 100_000 + b"\n")  # nested past the parser's recursion limit
    assert b'"ok": false' in c._file.readline()
    assert c.call("status")["ports"] == daemon.kx.ports  # still serving
    c.close()


def test_a_closed_session_whose_peer_never_reads_is_let_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kernel, "LINGER_NS", 0)
    monkeypatch.setattr(kernel, "MAX_PENDING", 1 << 30)  # not dropped as a slow reader
    ex = Exchange(SPECS, ACCOUNTS)
    kx = KernelExchange(ex, Profile(), "127.0.0.1", feed_to=("127.0.0.1", 9), session_ports=(0, 0))
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.connect(("127.0.0.1", kx.ports[0]))
    until(lambda: bool(kx.conns), "the connection", kx.serve_once)
    c = kx.conns[0]
    c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    c.session.out += b"x" * (1 << 20)  # last bytes far past what the buffers hold, never read
    c.session.close(kx.clock(), "test")
    until(lambda: not kx.conns, "the connection to be let go", kx.serve_once)
    client.close()
    kx.close()


def test_a_client_that_stops_reading_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kernel, "MAX_PENDING", 1 << 16)
    ex = Exchange(SPECS, ACCOUNTS)
    kx = KernelExchange(ex, Profile(), "127.0.0.1", feed_to=("127.0.0.1", 9), session_ports=(0, 0))
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.connect(("127.0.0.1", kx.ports[0]))
    client.sendall(login("CARD01"))
    until(lambda: any(c.session.username for c in kx.conns), "the login", kx.serve_once)
    session = kx.conns[0].session
    kx.conns[0].sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)  # no autotuning
    for _ in range(4000):  # far more than the socket buffers hold, never read
        session.push_sequenced(b"x" * 200)
    until(lambda: not kx.conns, "the drop", kx.serve_once)
    assert kx.dropped_slow == 1 and session.reason == "slow consumer"
    client.close()
    kx.close()


@pytest.mark.skipif(not NETNS, reason=SKIP_REASON)
def test_the_daemon_in_a_namespace_serves_a_client_across_a_veth(tmp_path: Path) -> None:
    tag = f"{os.getpid() % 100000}"
    ns, ex_end, card_end = f"exch-t{tag}", f"sbx{tag}", f"sbc{tag}"
    exchange_ip, card_ip, group = "10.99.7.1", "10.99.7.2", "239.1.1.1"
    profile = Profile()
    script = SCRIPT
    path = str(tmp_path / "exch.sock")
    daemon: subprocess.Popen[str] | None = None
    sudo("ip", "link", "add", ex_end, "type", "veth", "peer", "name", card_end)
    try:
        sudo("ip", "addr", "add", f"{card_ip}/24", "dev", card_end)
        sudo("ip", "link", "set", card_end, "up")
        sudo(script, "up", ex_end, "--ns", ns, "--addr", f"{exchange_ip}/24", "--group", group)
        six = sudo("ip", "netns", "exec", ns, "sysctl", "-n", "net.ipv6.conf.all.disable_ipv6")
        assert six.stdout.strip() == "1"
        routes = sudo("ip", "-n", ns, "route", "show", f"{group}/32").stdout
        assert ex_end in routes
        feed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        feed.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        feed.bind((group, profile.feed_udp_port))
        feed.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton(group) + socket.inet_aton(card_ip))  # fmt: skip
        feed.settimeout(TIMEOUT)
        daemon = proc = subprocess.Popen(
            python_in_ns(ns, "-m", "tools.mock_titan", "serve", "--control", path, "--bind",
                         exchange_ip, "--bots-off", "TAKER", "NOISE", "SELLER"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip
        until(lambda: os.path.exists(path) or proc.poll() is not None, "the control socket")
        assert proc.poll() is None, proc.stdout.read() if proc.stdout else ""
        assert os.stat(path).st_uid == os.getuid()  # handed to the user who ran sudo
        c = ControlClient(path)
        s = Session((exchange_ip, profile.session_ports[0]))
        s.send(login("CARD01"))
        s.wait(named("login_accepted"))
        s.send(order("N1", side="S", qty=1, price=1000))
        s.wait(lambda _: "order_accepted" in s.replies())
        packet = moldudp64.Packet.decode(feed.recv(2048))  # the market maker's quotes, at least
        assert packet.session == c.call("status")["session"]
        assert [x["username"] for x in c.call("status")["sessions"]] == ["CARD01"]
        s.close()
        c.call("stop")
        c.close()
        assert proc.wait(TIMEOUT) == 0
        daemon = None
        feed.close()
    finally:
        if daemon is not None:
            daemon.terminate()
            daemon.wait(TIMEOUT)
        sudo(script, "down", "--ns", ns, check=False)
        sudo("ip", "link", "del", card_end, check=False)
    assert ns not in sudo("ip", "netns", "list").stdout
    until(lambda: not link_exists(card_end), "the pair to go")  # deleted asynchronously


@pytest.mark.skipif(not NETNS, reason=SKIP_REASON)
def test_the_netns_script_leaves_nothing_half_set_up() -> None:
    tag = f"{os.getpid() % 100000}"
    ns, ex_end, card_end = f"exch-h{tag}", f"shx{tag}", f"shc{tag}"
    script = SCRIPT
    sudo("ip", "link", "add", ex_end, "type", "veth", "peer", "name", card_end)
    sleeper: subprocess.Popen[bytes] | None = None
    try:
        bad = sudo(script, "up", ex_end, "--ns", ns, "--group", "300.1.1.1", check=False)
        assert bad.returncode != 0 and ns not in sudo("ip", "netns", "list").stdout
        until(lambda: not link_exists(card_end), "the pair to go too")  # deleted asynchronously
        sudo("ip", "link", "add", ex_end, "type", "veth", "peer", "name", card_end)
        sudo(script, "up", ex_end, "--ns", ns, "--addr", "10.99.8.1/24")
        sleeper = subprocess.Popen(["sudo", "-n", "ip", "netns", "exec", ns, "sleep", "30"])
        until(lambda: bool(sudo("ip", "netns", "pids", ns).stdout.strip()), "the sleeper")
        busy = sudo(script, "down", "--ns", ns, check=False)
        assert busy.returncode != 0 and "stop what runs" in busy.stderr
        assert ns in sudo("ip", "netns", "list").stdout
    finally:
        if sleeper is not None:
            stop_all_in(ns)
            sleeper.wait(TIMEOUT)
        sudo(script, "down", "--ns", ns, check=False)
        sudo("ip", "link", "del", card_end, check=False)
    assert ns not in sudo("ip", "netns", "list").stdout
