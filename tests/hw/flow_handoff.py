"""Cycle CARD01 between host and card while CARD02 stays on the card under feed replay."""

from __future__ import annotations

import argparse
import gc
import math
import signal
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from types import FrameType
from typing import Any

from sw.apps.console.runtime import ACCOUNTS, NS_PER_DAY, PORT_RUNS, TOKEN_RANGE, TOKENS_PER_MS
from sw.apps.t2tctl.image import enter_order
from sw.apps.t2tctl.ruleset import Order, Rule
from sw.apps.t2tsession.session import TOKEN, OrderSession, OrderStatus, SessionState, token_text
from sw.flow.packet import SEQ_MOD, ip_bytes
from sw.flow.port_share import PortShare, route
from sw.flow.tcp import Endpoint, State, TcpClient
from sw.hal.flows import Field
from sw.hal.nic import DMA_REGIONS, Nic
from sw.hal.t2t import (
    HEADER_BYTES,
    ROW_WORDS,
    CamEntry,
    Reason,
    T2t,
    Table,
    header_words,
    pack_bytes,
)
from sw.hal.xdma import XdmaBus
from sw.pktio.profile import Profile
from sw.proto import soupbintcp
from tools.mock_titan.control import ControlClient
from tools.mock_titan.netns import in_ns
from tools.pcap_replay.replay import Pace, tcpreplay_command
from tools.seq_audit import Boundary, audit
from tools.seq_audit.capture import capture
from tools.seq_audit.peer import counters

PROFILE = Profile()
BOOK = 7
PRICE = 100  # a resting bid well below the lab market
FEED_PORT = 31002
GROUP = ip_bytes(PROFILE.feed_group)
UDP_PORT = FEED_PORT.to_bytes(2, "big")
HEARTBEAT_BYTES = len(soupbintcp.encode("client_heartbeat"))
MIN_CYCLES = 200
ERRORS = ("duplicate_tokens", "malformed", "throttle_breaches")


def terminate(signum: int, frame: FrameType | None) -> None:
    # Unwind the replay, capture, KILL and session cleanup on a supervisor stop.
    raise InterruptedError(f"signal {signum}")


def peer(ns: str) -> dict[str, int]:
    cmd = in_ns(ns, "cat", "/proc/net/netstat", "/proc/net/snmp")
    return counters(subprocess.run(cmd, check=True, capture_output=True, text=True).stdout)


@contextmanager
def replay(feed: Path, iface: str, ns: str, pps: float) -> Iterator[None]:
    # Loop until the last host phase. Signal the launcher directly so it forwards
    # the interrupt to tcpreplay, even when the driver exits through an exception.
    cmd = tcpreplay_command(feed, iface, Pace(pps=pps), loops=0, netns=ns)
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL) as proc:
        try:
            yield
            if proc.poll() is not None:
                raise RuntimeError(f"replay ended early (exit {proc.returncode})")
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()


def check_daemon(before: dict[str, Any], after: dict[str, Any], orders: int) -> None:
    delta = {k: after["stats"][k] - before["stats"][k] for k in ERRORS}
    if any(delta.values()):
        raise RuntimeError(f"exchange errors {delta}")
    for account, expected in zip(ACCOUNTS, (orders, 0), strict=True):
        user = account.username
        if not any(s["username"] == user and s["state"] == "open" for s in after["sessions"]):
            raise RuntimeError(f"{user} no longer logged in")
        counts = [
            next(p["orders"] for p in status["participants"] if p["name"] == user)
            for status in (before, after)
        ]
        if counts[1] - counts[0] != expected:
            raise RuntimeError(f"{user} accepted {counts[1] - counts[0]}, expected {expected}")


class Run:
    def __init__(
        self,
        nic: Nic,
        log: Callable[[str], None],
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], int] = time.time_ns,
    ) -> None:
        self.nic, self.log, self.now, self.wall = nic, log, now, wall
        self.block = T2t(nic.bus)
        self.flows = nic.flows()
        self.marks: list[Boundary] = []
        self.shares: list[tuple[PortShare, int]] = []
        self.sessions: list[OrderSession] = []
        self.expected: dict[str, str] = {}
        self.frames = 0

    def pump(self) -> None:
        for rx in self.nic.receive(0):
            data = rx.data
            if (
                not rx.bad
                and data[23:24] == b"\x11"
                and data[30:34] == GROUP
                and data[36:38] == UDP_PORT
            ):
                self.frames += 1
            else:
                route(rx, self.shares)

    def wait(self, done: Callable[[], bool], what: str) -> None:
        deadline = self.now() + 5
        while not done():
            if self.now() >= deadline:
                raise TimeoutError(what)
            for s in self.sessions:
                s.poll()
                if s.state is not SessionState.OPEN or s.server_silent:
                    raise RuntimeError(f"{s.username} ended or silent")

    def login(self) -> None:
        p = PROFILE
        # Like the console, skip old tokens and ports still in TIME_WAIT. Ask for
        # the live stream so old acceptances cannot count towards this run.
        ms = self.wall() % NS_PER_DAY // 10**6
        for i, account in enumerate(ACCOUNTS):
            port = p.local_ports[i] + len(ACCOUNTS) * (ms // 100 % PORT_RUNS)
            share = PortShare(self.nic, self.pump)
            self.shares.append((share, port))
            client = TcpClient(
                share,
                0,
                Endpoint(p.card_mac, p.card_ip, port),
                p.exchange_ip,
                p.session_ports[i],
                now=self.now,
            )
            s = OrderSession(
                client,
                account.username,
                account.password,
                self.now,
                token_base=max(1, i * TOKEN_RANGE + ms * TOKENS_PER_MS),
                next_sequence=0,
            )
            self.sessions.append(s)
            s.login()
            self.log(f"{s.username} {p.card_ip}:{port} -> {p.exchange_ip}:{client.remote_port}")
        self.sessions[1].hand_off(self.flows, 1)
        self.load_template()

    def load_template(self) -> None:
        t = self.block
        t.kill()
        # Clear the other CAM rows and match no feed types, even during a host fire.
        rule = Rule("host", BOOK, Order(price=PRICE, time_in_force=0))
        frame = self.sessions[0].client.stamped_frame(enter_order(BOOK, rule), TOKEN)
        t.write_cam([CamEntry(BOOK, 0, 0)], [0])
        t.write_row(Table.RULES, 0, [0] * ROW_WORDS[Table.RULES])
        t.write_row(Table.HEADERS, 0, header_words(frame[:HEADER_BYTES], len(frame)))
        t.write_row(
            Table.TEMPLATES, 0, pack_bytes(frame[HEADER_BYTES:], ROW_WORDS[Table.TEMPLATES])
        )
        t.swap()

    def fire(self) -> str:
        t = self.block
        token = token_text(self.sessions[0].client.card_token())
        # A looping feed can disarm every entry and fill the event log. Use the
        # commit counter, and retry only a definite NO_CREDIT (nothing went out).
        committed = t.regs.read("count", index=Reason.COMMITTED)
        for _ in range(5):
            denied = t.regs.read("count", index=Reason.NO_CREDIT)
            try:
                t.kick()
                t.regs.update("ctrl", arm_all=1)
                t.unkill()
                t.set_credit(0, 1)
                t.fire(0)

                def decided(baseline: int = denied) -> bool:
                    return (
                        t.regs.read("count", index=Reason.COMMITTED) != committed
                        or t.regs.read("count", index=Reason.NO_CREDIT) != baseline
                    )

                self.wait(decided, "card fire")
            finally:
                t.kill()
                t.regs.update("ctrl", arm_all=0)
                t.set_credit(0, 0)
            if t.regs.read("count", index=Reason.COMMITTED) != committed:
                return token
        raise RuntimeError("card fire repeatedly disarmed")

    def mark(self, owner: str) -> None:
        mark = Boundary(self.wall(), self.sessions[0].client.snd_nxt)
        self.marks.append(mark)
        self.log(f"boundary {len(self.marks)} {owner} time_ns={mark.time_ns} seq={mark.seq}")

    def cycle(self) -> None:
        s = self.sessions[0]
        s.hand_off(self.flows, 0)
        self.mark("give")
        stamped = s.enter(BOOK, "B", 1, PRICE)
        self.wait(lambda: stamped.status is OrderStatus.LIVE, "stamped order")
        fired = self.fire()
        self.wait(
            lambda: (
                fired in s.orders
                and s.orders[fired].by_trigger
                and s.orders[fired].status is OrderStatus.LIVE
            ),
            f"fire {fired}",
        )
        beats = s.heartbeats_sent
        # Wait for the kernel ACK, even if the second heartbeat is still in
        # the host TX ring and the card has yet to advance its SEQ.
        through = (self.flows.read(0, Field.SEQ) + 2 * HEARTBEAT_BYTES) % SEQ_MOD
        self.wait(
            lambda: s.heartbeats_sent >= beats + 2 and s.client.snd_una == through,
            "stamped heartbeats",
        )
        s.take_back()
        self.mark("take-back")
        host = s.enter(BOOK, "B", 1, PRICE)
        self.wait(lambda: host.status is OrderStatus.LIVE, "host order")
        for token, owner in ((host.token, "host"), (stamped.token, "stamped"), (fired, "fire")):
            if token in self.expected:
                raise RuntimeError(f"repeated token {token}")
            self.expected[token] = owner
            s.cancel(token)
        self.wait(
            lambda: all(
                s.orders[k].status is OrderStatus.DONE for k in (host.token, stamped.token, fired)
            ),
            "cancels",
        )
        self.block.report_done(0, 1)
        beats = s.heartbeats_sent
        self.wait(lambda: s.heartbeats_sent > beats, "host heartbeat")
        s.client.flush()

    def check(self, cycles: int) -> None:
        first, idle = self.sessions
        if first.on_card or not idle.on_card or not idle.heartbeats_sent:
            raise RuntimeError("unexpected session ownership or missing CARD02 heartbeat")
        if len(self.marks) != 2 * cycles or len(self.expected) != 3 * cycles:
            raise RuntimeError("incomplete cycles")
        self.log(
            f"cycles={cycles} orders={dict(Counter(self.expected.values()))} "
            f"replay_frames={self.frames}"
        )
        for s in self.sessions:
            client = s.client
            if client.state is not State.ESTABLISHED or s.state is not SessionState.OPEN:
                raise RuntimeError(f"{s.username} no longer connected")
            expected = self.expected if s is first else {}
            accepted = Counter(
                r.text("order_token") for r in s.replies if r.name == "order_accepted"
            )
            if accepted != Counter(expected.keys()) or any(
                r.name == "order_rejected" for r in s.replies
            ):
                raise RuntimeError(f"{s.username} missing, repeated, unexpected or rejected token")

    def audit_wire(self, path: Path, ends: tuple[int, int]) -> None:
        for s, end in zip(self.sessions, ends, strict=True):
            client = s.client
            flow = (client.local.ip, client.local.port, client.remote_ip, client.remote_port)
            marks = self.marks if s is self.sessions[0] else []
            result = audit(path, flow, marks)
            stream = result.forward
            self.log(
                f"{s.username} data={len(stream.data)} gaps={len(stream.gaps)} "
                f"resends={len(stream.resends)} changed={len(stream.changed)} "
                f"boundaries={len(marks)} SEQ/IP ID errors={len(result.boundary_errors)}"
            )
            if result.boundary_errors:
                raise RuntimeError(result.boundary_errors[0])
            if not stream.saw_syn or stream.next_seq != end:
                raise RuntimeError(f"{s.username} incomplete capture, expected final SEQ {end}")
            if not stream.data or stream.gaps or stream.changed:
                raise RuntimeError(f"{s.username} failed SEQ audit")

    def close(self) -> None:
        self.block.kill()
        self.block.regs.update("ctrl", arm_all=0)
        self.block.set_credit(0, 0)
        with ExitStack() as cleanup:
            for s in self.sessions:
                if s.state is SessionState.OPEN:
                    cleanup.callback(s.logout)
                if s.on_card:
                    cleanup.callback(s.take_back)

    def run(self, args: argparse.Namespace) -> None:
        with closing(ControlClient(args.control)) as control, ExitStack() as stack:
            stack.callback(self.close)
            start = control.call("status")
            kernel = peer(args.ns)
            drops = self.nic.counters(0).rx_drops
            with capture(args.control, args.pcap) as writer:
                self.login()
                self.log(f"replay {args.feed} at {args.pps:g} frames/s")
                # A collector pause can outlast the entire receive ring during replay.
                gc.disable()
                try:
                    with replay(args.feed, args.iface, args.ns, args.pps):
                        self.wait(lambda: self.frames > 0, "first replay frame")
                        for _ in range(args.cycles):
                            before = self.frames
                            self.cycle()
                            if writer.done():
                                writer.result()  # stop early on loss or a disk error
                            if self.frames == before:
                                raise RuntimeError("no replay frames this cycle")
                finally:
                    gc.enable()
                self.check(args.cycles)
                # No more session polls (which would generate heartbeats). Take-back
                # drains CARD02's queued stamps. Keep capturing through both final ACKs.
                first, idle = self.sessions
                idle.take_back()
                first.client.flush()
                idle.client.flush()
                ends = (first.client.snd_nxt, idle.client.snd_nxt)
            drops = self.nic.counters(0).rx_drops - drops
            delta = {k: v - kernel[k] for k, v in peer(args.ns).items()}
            end = control.call("status")
            self.log(f"rx_drops={drops} peer deltas={delta}")
            self.log(f"saved {writer.result()} frames to {args.pcap}")
            check_daemon(start, end, len(self.expected))
            self.log(
                f"both sessions open, {len(self.expected)} tokens accepted once, "
                "no duplicate, malformed or over-throttle orders"
            )
            if drops or any(delta.values()):
                raise RuntimeError("ring drops or peer counter change")
        # The pcap can span gigabytes. Log out before scanning it so no session
        # waits for heartbeats while the host reads the file.
        self.audit_wire(args.pcap, ends)


def board(args: argparse.Namespace, log: Callable[[str], None]) -> None:
    from tests.hw.board import preflight

    with XdmaBus.open("0000:00:11.0", dma_regions=DMA_REGIONS) as bus:
        log(f"preflight {preflight(bus, feed_udp_port=FEED_PORT, mirror=True)}")
        Run(Nic(bus), log).run(args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, help="default 200, or 10 with --short")
    parser.add_argument("--short", action="store_true", help="allow fewer than 200 cycles")
    parser.add_argument("--feed", type=Path, required=True, help="input feed pcap on UDP 31002")
    parser.add_argument("--pps", type=float, required=True, help="half the measured frame rate")
    parser.add_argument("--pcap", type=Path, default=Path("flow_handoff.pcap"), help="wire capture")
    parser.add_argument("--log", type=Path, help="also write the run log here")
    parser.add_argument("--ns", default="exch")
    parser.add_argument("--iface", default="ens16f0")
    parser.add_argument("--control", default="/run/soupbin/exch.sock")
    args = parser.parse_args(argv)
    if args.cycles is None:
        args.cycles = 10 if args.short else MIN_CYCLES
    if args.cycles < 1 or not 0 < args.pps < math.inf or not args.feed.is_file():
        parser.error("need positive cycles and pps and a readable feed")
    if args.cycles < MIN_CYCLES and not args.short:
        parser.error(f"need at least {MIN_CYCLES} cycles unless --short is given")
    paths = [p.resolve() for p in (args.feed, args.pcap, args.log) if p is not None]
    if len(set(paths)) != len(paths):
        parser.error("feed, capture and log must be separate files")
    with ExitStack() as stack:
        out = stack.enter_context(args.log.open("w")) if args.log else None

        def log(line: str) -> None:
            print(line, flush=True)
            if out:
                print(line, file=out, flush=True)

        previous = signal.signal(signal.SIGTERM, terminate)
        stack.callback(signal.signal, signal.SIGTERM, previous)
        try:
            board(args, log)
        except (Exception, KeyboardInterrupt) as e:
            log(f"{type(e).__name__}: {e}")
            log("FAIL")
            return 1
        log("SHORT PASS" if args.short else "PASS")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
