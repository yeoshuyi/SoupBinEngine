"""The exchange daemon in a network namespace, cabled to the card model through its TAP device.

Runs only with `SOUPBIN_NETNS=1` (it needs `sudo -n`). `scripts/exch_netns.sh up NAME --tap`
makes the namespace and the TAP; the daemon runs in there with `--tap` and `--capture` on it, and
hands the TAP to this process over the control channel, as it does for the console.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from sw.apps.console.capture import Filter
from sw.apps.console.runtime import Config, Kill, Mode, Runtime, SetBot
from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic, RxFrame
from sw.hal.t2t import Reason
from sw.pktio import udp
from sw.pktio.cable import Cable
from sw.pktio.profile import Profile, apply_port_roles
from sw.pktio.tap import TapEnd
from sw.proto import moldudp64, soupbintcp
from tools.mock_titan.control import ControlClient, ControlError
from tools.mock_titan.netns import NETNS, SCRIPT, SKIP_REASON, python_in_ns, sudo, tear_down
from tools.mock_titan.test_session import login

pytestmark = pytest.mark.skipif(not NETNS, reason=SKIP_REASON)

PROFILE = Profile()
TIMEOUT = 5.0
SYN = 0x02


@dataclass
class Exch:
    ns: str
    tap: str
    path: str
    proc: subprocess.Popen[str]

    def control(self) -> ControlClient:
        return ControlClient(self.path)


@pytest.fixture
def exch(tmp_path: Path) -> Iterator[Exch]:
    tag = f"{os.getpid() % 100000}"
    ns, tap = f"exch-n{tag}", f"sbtn{tag}"
    path = str(tmp_path / "exch.sock")
    sudo(SCRIPT, "up", tap, "--tap", "--ns", ns)
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            python_in_ns(ns, "-m", "tools.mock_titan", "serve", "--control", path, "--tap", tap,
                         "--capture", tap, "--seed", "3", "--bots-off", "TAKER", "NOISE", "SELLER"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip
        deadline = time.monotonic() + TIMEOUT
        while not os.path.exists(path) and proc.poll() is None:
            assert time.monotonic() < deadline, "no control socket"
            time.sleep(0.02)
        assert proc.poll() is None, proc.stdout.read() if proc.stdout else ""
        yield Exch(ns, tap, path, proc)
    finally:
        tear_down(ns)
        if proc is not None:
            proc.wait(TIMEOUT)
    assert ns not in sudo("ip", "netns", "list").stdout


@dataclass
class Card:
    nic: Nic
    cable: Cable
    received: list[RxFrame]

    def now(self) -> float:
        self.cable.pump()
        return time.monotonic()

    def wait(self, check: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + TIMEOUT
        while not check():
            self.now()
            self.received += self.nic.receive(0)
            assert time.monotonic() < deadline, f"timed out waiting for {what}"
            time.sleep(0.001)


def cabled(fd: int) -> Card:
    card = MockNic(flows=2)
    nic = Nic(card)
    apply_port_roles(nic, PROFILE)
    return Card(nic, Cable(card, 0, TapEnd(fd), time.time_ns), [])


def test_the_card_logs_in_through_the_tap_and_the_daemon_captures_both_ways(exch: Exch) -> None:
    c = exch.control()
    fd = c.take_tap()
    with pytest.raises(ControlError, match="busy"):  # one cable at a time
        c.take_tap()
    card = cabled(fd)
    local = Endpoint(PROFILE.card_mac, PROFILE.card_ip, PROFILE.local_ports[0])
    client = TcpClient(card.nic, 0, local, PROFILE.exchange_ip, PROFILE.session_ports[0],
                       now=card.now, rto=0.05)  # fmt: skip
    client.connect()
    client.send(login("CARD01"))
    reader = soupbintcp.PacketReader()
    names: list[str] = []

    def answered() -> bool:
        names.extend(p.name for p in reader.feed(client.take()))
        return bool(names)

    client._wait(answered, TIMEOUT, "the login answer")
    assert names[0] == "login_accepted"
    assert c.call("status")["sessions"][0]["username"] == "CARD01"

    def feed_packets() -> list[moldudp64.Packet]:
        out = []
        for rx in card.received:
            try:
                d = udp.parse(rx.data)
            except udp.FrameError:
                continue
            if (d.dst_ip, d.dst_port) == (PROFILE.feed_group, PROFILE.feed_udp_port):
                out.append(moldudp64.Packet.decode(d.payload))
        return out

    card.wait(lambda: bool(feed_packets()), "the market maker's quotes on the feed")
    assert feed_packets()[0].session == c.call("status")["session"]

    p = c.call("poll")
    frames = [(seq, out, bytes.fromhex(h)) for seq, _, out, h in p["frames"]]
    assert [seq for seq, _, _ in frames] == list(range(len(frames)))
    assert p["frames_next"] == len(frames) and p["frames_lost"] == 0

    def is_syn(frame: bytes) -> bool:
        return frame[12:14] == b"\x08\x00" and frame[23] == 6 and bool(frame[47] & SYN)

    syns = [(out, f[34:36] == PROFILE.local_ports[0].to_bytes(2, "big")) for _, out, f in frames
            if is_syn(f)]  # fmt: skip
    assert (False, True) in syns  # the card's SYN, as it arrived
    assert any(out for out, _ in syns)  # the exchange's SYN-ACK, as it left
    later = c.call("poll", frames=p["frames_next"])
    assert all(seq >= p["frames_next"] for seq, *_ in later["frames"])

    os.close(fd)  # the cable is unplugged: the next console can take it
    os.close(c.take_tap())
    c.call("stop")
    c.close()
    assert exch.proc.wait(TIMEOUT) == 0


def test_the_console_loop_trades_the_daemon_over_kernel_tcp(exch: Exch) -> None:
    """The console's whole loop with the daemon as the exchange: the card model fires through the
    TAP into the kernel's TCP, and the checks of the in-process loop hold."""
    rt = Runtime(Config(mode=Mode.NETNS, exchange=exch.path, seed=3))
    try:
        for bot in ("TAKER", "NOISE", "SELLER"):
            rt.submit(SetBot(bot, enabled=True))
        rt.run(30)
        for bot in ("MM", "TAKER", "NOISE", "SELLER"):  # quiet, so the books can be compared
            rt.submit(SetBot(bot, enabled=False))
        rt.run(1)
        snap = rt.snapshot()
        assert (snap.mode, snap.killed, snap.watchdog_expired, snap.errors) == (
            "netns", False, False, (),
        )  # fmt: skip
        assert all(s.on_card and s.state == "open" for s in snap.sessions)
        stats = rt.venue.stats()
        assert (stats["duplicate_tokens"], stats["throttle_breaches"], stats["malformed"]) == (
            0, 0, 0,
        )  # fmt: skip
        assert stats["fills_lost"] == 0
        tokens = [t for s in rt.sessions for t in s.orders]
        assert len(tokens) == len(set(tokens))
        ours = Counter(
            (f.token, f.quantity, f.price, f.match) for s in rt.sessions for f in s.fills
        )
        theirs = Counter((f.token, f.quantity, f.price, f.match_id) for f in rt.exchange_fills)
        assert ours == theirs and ours
        fired = [o for s in rt.sessions for o in s.orders.values() if o.by_trigger]
        assert len(fired) == rt.counters[Reason.COMMITTED] >= 5
        assert all(b.match for b in snap.books)
        rows = rt.capture.rows(limit=10_000, match=Filter(source="wire"))
        assert {r.direction for r in rows} == {"from_card", "to_card"}

        rt.submit(Kill())
        rt.step()
        held = rt.counters[Reason.COMMITTED]
        rt.submit(SetBot("SELLER", enabled=True))
        rt.run(3)
        assert rt.counters[Reason.COMMITTED] == held
    finally:
        rt.close()
    rt.close()  # again: nothing
    c = exch.control()
    sessions = c.call("status")["sessions"]
    assert all(s["state"] != "open" for s in sessions)  # logged out: a next console may log in
    rt2 = Runtime(Config(mode=Mode.NETNS, exchange=exch.path, seed=3))  # the TAP is free again
    try:
        rt2.run(1)
        assert all(s.state == "open" for s in rt2.snapshot().sessions)
        assert rt2.market.instruments  # the directory, from the replayed feed
        mine = {t for s in rt2.sessions for t in s.orders}  # none of the first run's fills
        assert all(f.token in mine for f in rt2.exchange_fills)
        assert rt2.venue.stats()["fills_lost"] == 0
    finally:
        rt2.close()
    c.close()
