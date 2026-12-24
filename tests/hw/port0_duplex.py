"""Port 0 duplex bring-up over JTAG: the card against the exchange daemon on the partner NIC.

Needs `top_nic` built with FLOWS=16 loaded over JTAG, port 0 cabled to the partner NIC, and the
daemon serving in its namespace with a capture on that NIC:

    sudo scripts/exch_netns.sh up ens16f0
    sudo ip netns exec exch .venv/bin/python -m tools.mock_titan serve \
        --control /run/soupbin/exch.sock --capture ens16f0
    python -m tests.hw.port0_duplex --serial <JTAG serial> --log docs/evidence/port0_duplex_jtag.log

The host drives port 0 through its rings over JTAG, so everything is slow (a register access is
about 5 ms, a frame about 0.2 s), and the market maker and the noise trader run at a fraction of
a hertz for the book check. The checks, in order:
- ARP both ways, and ping both ways (the host answers the partner's echo requests);
- a SoupBinTCP login through the card, a host order, the hand-off to card flow 0, orders the card
  stamps (the kernel's TCP accepts them and the exchange answers), the take-back, and a host order
  after it with the token that follows the card's;
- deliberately poisoned frames: the partner's `rx_crc_errors` and the card's `tx_fcs_errors` both
  grow by exactly their number over the whole run, so nothing else went out with a bad FCS;
- the host book, built from the feed the card mirrors to the host, equals the exchange's book.

The log ends in PASS or FAIL. `--pcap` saves the daemon's capture of the wire, both ways.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from sw.apps.console.runtime import TOKENS_PER_MS
from sw.apps.t2tsession.session import OrderSession, OrderStatus, token_text
from sw.book.market import MarketBook
from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.jtag import JtagBus
from sw.hal.nic import Nic
from sw.pktio import icmp, pcap, udp
from sw.pktio.profile import Profile, apply_port_roles
from sw.proto.moldudp64 import Packet
from tools.mock_titan.control import ControlClient

PROFILE = Profile()
PORT = 0
BOOK = 7  # SIMA, partition 0: CARD01's
PINGS = 3
ECHO_IDENT = 0x5342
POISONS = 4
DISCARD_PORT = 9  # where the poisoned datagrams are addressed; they never arrive
REPLAY_BYTES = 128 << 10
DEPTH = 50  # the most levels the daemon reports
NS_PER_DAY = 86_400 * 10**9
PORT_RUNS = 10_000  # local ports from the profile's on
BOOK_BOTS = ("MM", "NOISE")  # the bots that trade during the book check


class Bringup:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.lines: list[str] = []
        self.failed = 0
        self.t0 = time.monotonic()
        self.control = ControlClient(args.control)
        self.nic = Nic(JtagBus.open(args.serial))
        # a run that died leaves the kernel's end of its connection behind: each run starts from
        # its own local port, as the console's do
        local_port = PROFILE.local_ports[0] + int(time.time() * 10) % PORT_RUNS
        self.client = TcpClient(
            self.nic, PORT, Endpoint(PROFILE.card_mac, PROFILE.card_ip, local_port),
            PROFILE.exchange_ip, PROFILE.session_ports[0], rto=0.5,
        )  # fmt: skip
        self.session: OrderSession | None = None
        self.market = MarketBook()
        self.echo_replies: dict[int, float] = {}
        self.echo_answered = 0
        self.feed_datagrams = 0

    # ------------------------------------------------------------------ log

    def log(self, text: str) -> None:
        line = f"{time.monotonic() - self.t0:8.2f}  {text}"
        self.lines.append(line)
        print(line, flush=True)

    def check(self, name: str, ok: bool, detail: str) -> bool:
        self.log(f"{'ok  ' if ok else 'FAIL'}  {name}: {detail}")
        self.failed += not ok
        return ok

    # ------------------------------------------------------------------ the host's side of port 0

    def service(self) -> None:
        """Read the port once: the session's replies, ARP, echo requests and replies, the feed."""
        if self.session is not None:
            self.session.poll()
        else:
            self.client.poll()
        for frame in self.client.other:
            self._other(frame)
        self.client.other.clear()

    def _other(self, frame: bytes) -> None:
        try:
            echo = icmp.parse(frame)
        except udp.FrameError:
            echo = None
        if echo is not None:
            if echo.kind == icmp.ECHO_REQUEST and echo.dst_ip == PROFILE.card_ip:
                self.client._send_frames([icmp.build(icmp.reply_to(echo, self.echo_answered))])
                self.echo_answered += 1
            elif echo.kind == icmp.ECHO_REPLY and (echo.dst_ip, echo.ident) == (
                PROFILE.card_ip, ECHO_IDENT,
            ):  # fmt: skip
                self.echo_replies.setdefault(echo.sequence, time.monotonic())
            return
        try:
            d = udp.parse(frame)
        except udp.FrameError:
            return
        if (d.dst_ip, d.dst_port) == (PROFILE.feed_group, PROFILE.feed_udp_port):
            self.feed_datagrams += 1
            self.market.on_datagram(d.payload)

    def wait(self, done: Callable[[], bool], timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while not done():
            if time.monotonic() > deadline:
                return False
            self.service()
        return True

    # ------------------------------------------------------------------ the partner's side

    def in_ns(self, *argv: str) -> str:
        cmd = ["sudo", "-n", "ip", "netns", "exec", self.args.ns, *argv]
        return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout

    def partner_crc_errors(self) -> int:
        for line in self.in_ns("ethtool", "-S", self.args.iface).splitlines():
            key, _, value = line.strip().partition(":")
            if key == "rx_crc_errors":
                return int(value)
        raise RuntimeError(f"{self.args.iface} has no rx_crc_errors counter")

    def partner_mac(self) -> bytes:
        text = self.in_ns("cat", f"/sys/class/net/{self.args.iface}/address")
        return bytes.fromhex(text.strip().replace(":", ""))

    def bot(self, name: str, enabled: bool, rate_hz: float | None = None) -> None:
        args: dict[str, object] = {"name": name, "enabled": enabled}
        if rate_hz is not None:
            args["rate_hz"] = rate_hz
        self.control.call("bot", **args)

    # ------------------------------------------------------------------ the checks

    def run(self) -> int:
        nic = self.nic
        link = nic.link()
        self.log(f"card: register map {nic.version:#010x}, {link}")
        sysmon = nic.sysmon()
        if sysmon is not None:
            self.log(f"card: {sysmon}")
        self.check("block lock on port 0", link.block_lock[PORT], f"block_lock={link.block_lock}")
        flows = nic.flows()
        self.check("order port", flows.count > 0, f"{flows.count} flows on port 0")
        status = self.control.call("status")
        bots = {b["name"]: b for b in status["bots"]}
        try:
            for name in bots:  # quiet while the rings are slow: the book check turns some on
                self.bot(name, False)
            apply_port_roles(nic, PROFILE)
            while nic.receive(PORT):
                pass
            crc0, tx_fcs0 = self.partner_crc_errors(), self._tx_fcs_errors()
            self.replay()
            self.arp_and_ping()
            self.session_checks()
            self.poisons()
            self.book_check()
        finally:
            for name, b in bots.items():
                self.bot(name, b["enabled"], b["rate_hz"])
        crc = self.partner_crc_errors() - crc0
        tx_fcs = self._tx_fcs_errors() - tx_fcs0
        self.check(
            "only the deliberate poisons had a bad FCS", crc == POISONS and tx_fcs == POISONS,
            f"{POISONS} sent; partner rx_crc_errors +{crc}, card tx_fcs_errors +{tx_fcs}",
        )  # fmt: skip
        self.log(f"card port 0: {nic.traffic(PORT)}")
        if self.args.pcap is not None:
            self.save_capture(self.args.pcap)
        verdict = "PASS" if not self.failed else f"FAIL ({self.failed} checks)"
        self.log(f"{verdict}: port 0 duplex over JTAG")
        return 0 if not self.failed else 1

    def _tx_fcs_errors(self) -> int:
        t = self.nic.traffic(PORT)
        if t is None:
            raise RuntimeError("this bitstream has no traffic counters")
        return t.tx_fcs_errors

    def arp_and_ping(self) -> None:
        start = time.monotonic()
        mac = self.client.resolve(timeout=10)
        took = (time.monotonic() - start) * 1e3
        detail = f"{PROFILE.exchange_ip} is at {mac.hex(':')} ({took:.0f} ms)"
        self.check("ARP card to partner", mac == self.partner_mac(), detail)
        sent: dict[int, float] = {}
        for seq in range(PINGS):
            data = b"port0-duplex-%d" % seq
            echo = icmp.Echo(PROFILE.card_mac, mac, PROFILE.card_ip, PROFILE.exchange_ip,
                             icmp.ECHO_REQUEST, ECHO_IDENT, seq, data, ip_id=seq)  # fmt: skip
            sent[seq] = time.monotonic()
            self.client._send_frames([icmp.build(echo)])
            self.wait(lambda n=seq: n in self.echo_replies, 3.0)  # type: ignore[misc]
        rtts = [
            f"{(self.echo_replies[s] - sent[s]) * 1e3:.0f}" for s in sent if s in self.echo_replies
        ]
        self.check("ping card to partner", len(rtts) == PINGS,
                   f"{len(rtts)}/{PINGS} replies, round trips {', '.join(rtts)} ms")  # fmt: skip
        # the card's ARP request taught the partner its address: forget it, so that the ping
        # works only if the host answers the partner's own ARP request through the card
        self.in_ns("ip", "neigh", "flush", "dev", self.args.iface)
        ping = subprocess.Popen(
            ["sudo", "-n", "ip", "netns", "exec", self.args.ns, "ping", "-c", str(PINGS), "-i",
             "0.5", "-w", "15", PROFILE.card_ip],
            stdout=subprocess.PIPE, text=True,
        )  # fmt: skip
        while ping.poll() is None:
            self.service()
        out = (ping.stdout.read() if ping.stdout else "").strip().splitlines()
        summary = "; ".join(out[-2:])
        received = re.search(r"(\d+) received", summary)
        neigh = self.in_ns("ip", "neigh", "show", PROFILE.card_ip, "dev", self.args.iface)
        learnt = PROFILE.card_mac.hex(":") in neigh.lower()
        ok = received is not None and int(received.group(1)) == PINGS and learnt
        detail = f"{summary}; partner learnt {neigh.strip() or 'nothing'}"
        self.check("ARP and ping partner to card", ok, detail)

    def session_checks(self) -> None:
        # the daemon has seen the tokens of earlier runs today: start where the console would
        run_ms = time.time_ns() % NS_PER_DAY // 10**6
        token_base = max(1, run_ms * TOKENS_PER_MS)
        s = OrderSession(self.client, "CARD01", "pw", time.monotonic, token_base=token_base)
        self.session = s
        s.login(timeout=10)
        self.check("SoupBinTCP login through the card", s.state.value == "open",
                   f"session {s.session!r}, next sequence {s.next_sequence}")  # fmt: skip
        price = 900
        host = s.enter(BOOK, "B", 5, price)
        self.wait(lambda: host.status is not OrderStatus.SENT, 10)
        self.check("host order before the hand-off", host.status is OrderStatus.LIVE,
                   f"token {host.token} {host.status.value}, order id {host.order_id}")  # fmt: skip

        s.hand_off(self.nic.flows(), 0)
        self.check("hand-off to card flow 0", s.on_card, f"next card token {s.next_token}")
        stamped = [s.enter(BOOK, "B", 5, price - 1 - i) for i in range(3)]
        self.wait(lambda: all(o.status is not OrderStatus.SENT for o in stamped), 15)
        self.check(
            "card-stamped orders accepted by the kernel's TCP and the exchange",
            all(o.status is OrderStatus.LIVE and o.by_card for o in stamped),
            ", ".join(f"{o.token} {o.status.value}" for o in stamped),
        )
        beats = s.heartbeats_sent
        self.wait(lambda: s.heartbeats_sent >= beats + 2, 6)
        ok = s.heartbeats_sent >= beats + 2 and not s.server_silent
        self.check("heartbeats through the stamp", ok,
                   f"{s.heartbeats_sent - beats} sent, the server still heard")  # fmt: skip

        s.take_back()
        follows = token_text(s.next_token)  # the card's counter after the take-back
        after = s.enter(BOOK, "B", 5, price - 10)
        self.wait(lambda: after.status is not OrderStatus.SENT, 10)
        ok = not s.on_card and after.status is OrderStatus.LIVE and after.token == follows
        self.check("take-back, then a host order", ok, f"token {after.token} {after.status.value}")
        live = s.live()
        for o in live:
            s.cancel(o.token)
        self.wait(lambda: not s.live(), 15)
        self.check("cancels", not s.live(), f"{len(live)} live orders canceled")
        server = self.control.call("status")
        users = [x["username"] for x in server.get("sessions", [])]
        self.check("the exchange saw the session", "CARD01" in users, f"sessions {users}")
        s.logout(timeout=10)
        self.check("logout", self.client.state.value == "done", f"TCP {self.client.state.value}")
        self.session = None

    def poisons(self) -> None:
        mac = self.client.remote_mac
        assert mac is not None
        frames = [
            udp.build(
                udp.Datagram(
                    PROFILE.card_mac,
                    mac,
                    PROFILE.card_ip,
                    PROFILE.exchange_ip,
                    self.client.local.port,
                    DISCARD_PORT,
                    b"poison %d" % i,
                )
            )
            for i in range(POISONS)
        ]
        sent, deadline = 0, time.monotonic() + 5.0
        while sent < len(frames):
            if time.monotonic() > deadline:
                raise RuntimeError(f"the transmit ring took only {sent} of {POISONS} poisons")
            sent += self.nic.send(PORT, frames[sent:], poison=True)
        self.log(f"sent {POISONS} poisoned datagrams to {PROFILE.exchange_ip}:{DISCARD_PORT}")

    def replay(self) -> None:
        """The feed so far, before any live datagram: the host joined after the exchange started.
        Datagrams that arrive meanwhile wait in the ring and are dropped as duplicates."""
        at = 1
        while True:
            r = self.control.call("feed", **{"from": at, "max_bytes": REPLAY_BYTES})
            if not r["messages"]:
                break
            messages = tuple(bytes.fromhex(m) for m in r["messages"])
            self.market.on_packet(Packet(r["session"], at, messages))
            at += len(messages)
        self.log(f"replayed the feed's first {at - 1} messages into the host book")

    def book_check(self) -> None:
        datagrams = self.feed_datagrams
        self.bot("MM", True, self.args.mm_rate)
        self.bot("NOISE", True, self.args.noise_rate)
        end = time.monotonic() + self.args.book_seconds
        while time.monotonic() < end:
            self.service()
        for name in BOOK_BOTS:
            self.bot(name, False)
        quiet = time.monotonic() + 3.0
        while time.monotonic() < quiet:
            self.service()
        books = self.control.call("poll", depth=DEPTH)["books"]
        same = []
        for book_id, sides in books.items():
            ours = self.market.books.get(int(book_id))
            for side in "BS":
                theirs = [tuple(level) for level in sides[side]]
                mine = (
                    [(lv.price, lv.quantity, lv.orders) for lv in ours.depth(side)] if ours else []
                )
                # the daemon reports at most DEPTH levels: fewer means it reported them all
                same.append(mine == theirs and len(theirs) < DEPTH)
                if mine[:DEPTH] != theirs:
                    self.log(f"book {book_id} {side}: host {mine[:5]} exchange {theirs[:5]}")
        levels = sum(len(s["B"]) + len(s["S"]) for s in books.values())
        self.check(
            "host book equals the exchange's",
            all(same) and not self.market.stale and not self.market.problems,
            f"{self.feed_datagrams - datagrams} feed datagrams in {self.args.book_seconds:.0f} s, "
            f"{len(books)} books, {levels} levels, gaps {len(self.market.sequencer.gaps)}, "
            f"stale {self.market.stale}, problems {self.market.problems[:3]}",
        )

    def save_capture(self, path: Path) -> None:
        records: list[pcap.Record] = []
        cursor, lost, truncated = 0, 0, 0
        while True:
            r = self.control.call("poll", frames=cursor, depth=0)
            frames = r.get("frames", [])
            records += [pcap.Record(t, bytes.fromhex(h)) for _, t, _, h in frames]
            lost += r.get("frames_lost", 0)
            truncated = r.get("capture_truncated", 0)
            if not frames or r["frames_next"] >= r["frames_head"]:
                break
            cursor = r["frames_next"]
        n = pcap.write(path, records)
        self.log(f"saved {n} captured frames to {path} ({lost} lost, {truncated} truncated)")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Port 0 duplex bring-up over JTAG")
    p.add_argument("--serial", required=True, help="the card's JTAG cable serial")
    p.add_argument("--control", default="/run/soupbin/exch.sock", help="the daemon's socket")
    p.add_argument("--ns", default="exch", help="the daemon's network namespace")
    p.add_argument("--iface", default="ens16f0", help="the partner NIC port in that namespace")
    p.add_argument("--log", type=Path, help="write the log here too")
    p.add_argument("--pcap", type=Path, help="save the daemon's wire capture here")
    p.add_argument(
        "--mm-rate", type=float, default=0.5, help="market maker rate for the book check"
    )
    p.add_argument("--noise-rate", type=float, default=0.5, help="noise trader rate, likewise")
    p.add_argument("--book-seconds", type=float, default=40.0)
    args = p.parse_args(argv)
    b = Bringup(args)
    try:
        code = b.run()
    except Exception as e:  # the log must still say how far it got
        b.check("run", False, f"{type(e).__name__}: {e}")
        b.log("FAIL: port 0 duplex over JTAG")
        code = 1
    if args.log is not None:
        args.log.write_text("\n".join(b.lines) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
