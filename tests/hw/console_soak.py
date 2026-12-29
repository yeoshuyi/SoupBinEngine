"""The console on the card over PCIe, trading the exchange daemon for an hour with its bots.

The host run needs `top_nic_pcie` with FLOWS=16 loaded and bound to vfio-pci, port 0 cabled to the
partner NIC, and the daemon serving in its namespace with a capture on that NIC (docs/console.md,
"Hw mode"). The console is served as usual, so the run can be watched on the page:

    python -m tests.hw.console_soak --exchange /run/soupbin/exch.sock --seconds 3600 \
        --log docs/evidence/console_hw_host_rules.log -- --allow-host itch

Arguments after `--` go to the console's command line (address, port, allowed hosts). The token
comes from CONSOLE_TOKEN, as for the console itself. The checks:
- the host books equal the exchange's each time both stand at the same feed message (the
  daemon's ladders come from a poll, so a comparison at any other moment proves nothing), and
  the runtime reports no errors;
- no frame was dropped at the card once the runtime drains it (the ring fills while nothing
  reads it, before the start): the receive rings never filled and no crossing overflowed;
- every order token is unique, the exchange saw no duplicate, malformed or over-throttle order,
  and every fill the exchange made for us matches one the host filed;
- the capture is live: the daemon's wire rows grow in every minute of the run;
- the feed reaches the block with no gap, and the rules still fire in the last ten minutes (an
  outstanding cap that is never released, or a disarm, would stop them);
- KILL stops the orders: after it, the rules commit nothing more while the bots keep trading.
With --executor card (top_t2t_pcie) or --mode netns --executor model, also record and replay
the trigger, expire its watchdog and exercise the feed gap and unkill interlocks. See
docs/console.md for the commands and calibration arguments. The log ends in PASS or FAIL.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import Future
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType

from sw.apps.console.runtime import (
    UNKILL_CONFIRM,
    AddTap,
    ConsoleError,
    DisarmAll,
    Kill,
    Rearm,
    RemoveTap,
    Runtime,
    SetBot,
    SetHeartbeat,
    SetStrategy,
    Unkill,
)
from sw.apps.console.server import prepare
from sw.apps.t2tsession.session import OrderStatus
from sw.hal.csr import BusError
from sw.hal.t2t import ALL_ENTRIES, LogRecord, Reason, T2t
from tools.card_replay.journal import Journal
from tools.card_replay.replay import replay

SAMPLE_S = 10.0
LIVE_WINDOW_S = 60.0  # the capture must grow in every window this long
KILL_HOLD_S = 20.0
STILL_FIRING = 11  # windows: the rules must commit in the last ten minutes
BOTS = ("MM", "TAKER", "NOISE", "SELLER")
EXCH = ["ip", "netns", "exec", "exch"]


def crc_errors() -> int:
    stats = subprocess.check_output([*EXCH, "ethtool", "-S", "ens16f0"], text=True)
    for line in stats.splitlines():
        name, _, value = line.partition(":")
        if name.strip() == "rx_crc_errors":
            return int(value)
    raise RuntimeError("ens16f0 has no rx_crc_errors statistic")


def nft(script: str) -> str:
    if not Path(f"/run/netns/{EXCH[-1]}").exists():
        raise FileNotFoundError(f"network namespace {EXCH[-1]} is missing")
    if not shutil.which("nft"):
        raise FileNotFoundError("nft is missing")
    return subprocess.check_output([*EXCH, "nft", "-f", "-"], input=script + "\n", text=True)


class GapUnavailable(Exception):
    """The host cannot install the drop rule."""


def drop_feed(port: int) -> int:
    """Install the table atomically. Only remove a table we created."""
    table = f"ip console_soak_{os.getpid()}"
    try:
        nft(
            f"create table {table}\n"
            f"add chain {table} feed_out {{ type filter hook output priority 0; policy accept; }}\n"
            f"add rule {table} feed_out udp dport {port} counter drop"
        )
    except FileNotFoundError as exc:
        # A failure once the table exists (especially deletion) must fail the run.
        raise GapUnavailable(str(exc)) from exc
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            chain = nft(f"list chain {table} feed_out")
            match = re.search(r"counter packets (\d+)", chain)
            if match is None:
                raise RuntimeError(f"missing drop counter in {chain}")
            if count := int(match[1]):
                return count
            time.sleep(0.05)
        return 0
    finally:
        nft(f"delete table {table}")


class SoakJournal(Journal):
    """Only the owner may touch the shared credit selector. Sample all slots on request."""

    def __init__(self, directory: Path, block: T2t) -> None:
        super().__init__(directory)
        self.block = block
        self.pending: Future[int] | None = None
        self.last_commit_sof = 0

    def credits(self) -> int:
        request: Future[int] = Future()
        self.pending = request
        return request.result(timeout=5)

    def on_records(self, records: Sequence[LogRecord]) -> None:
        super().on_records(records)
        for r in records:
            if r.reason == Reason.COMMITTED:
                self.last_commit_sof = max(self.last_commit_sof, r.sof)
        if request := self.pending:
            self.pending = None
            request.set_result(sum(self.block.credit(i) for i in range(self.block.cam_entries)))


class Soak:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.recording = args.executor != "host"
        self.journal: SoakJournal
        self.expected_events: list[Reason] = []
        self.recovered_at = 0
        self.before_last_ten: int | None = None
        self.lines: list[str] = []
        self.failed = 0
        self.t0 = time.monotonic()
        self.baseline = [0, 0]
        self.kill_disarms = 0  # the card's disarm events before KILL
        self.commits: list[int] = []  # the commits so far, at the end of each window

    def log(self, text: str) -> None:
        line = f"{time.monotonic() - self.t0:8.1f}  {text}"
        self.lines.append(line)
        print(line, flush=True)

    def check(self, name: str, ok: bool, detail: str) -> None:
        self.log(f"{'ok  ' if ok else 'FAIL'}  {name}: {detail}")
        self.failed += not ok

    def run(self) -> int:
        a = self.args
        argv = [
            f"--{a.mode}",
            "--exchange",
            f"unix:{a.exchange}",
            *a.console,
            "--executor",
            a.executor,
        ]
        if a.pci:
            argv += ["--pci", a.pci]
        server, url = prepare(argv)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.log(f"console in {a.mode} mode at {url.split('?')[0]}")
        try:
            self._soak(server.console.runtime)
        finally:
            server.shutdown()
            server.server_close()
            server.console.close()

        if self.recording:
            self.compare()
        self.verdict()
        return int(bool(self.failed))

    def verdict(self) -> None:
        target = "on the card over PCIe" if self.args.mode == "hw" else "in netns mode"
        verdict = "PASS" if not self.failed else f"FAIL ({self.failed} checks)"
        self.log(f"{verdict}: the console {target} with the {self.args.executor} executor")

    def start_recording(self, rt: Runtime) -> None:
        self.log(f"journal {self.args.journal}")
        self.journal = SoakJournal(self.args.journal, rt.controller.t2t)
        if self.args.mode == "hw":
            self.crc_start = crc_errors()
            self.poison_start = self._poisons(rt)
        rt.submit(AddTap(self.journal)).wait()
        for bot in BOTS:
            rt.submit(SetBot(bot, enabled=True)).wait()

    @staticmethod
    def _poisons(rt: Runtime) -> int:
        # POISON_RATE is a blocked trigger and sends no frame.
        return rt.counters[Reason.POISON_RULE] + rt.counters[Reason.POISON_FCS]

    def end_recording(self, rt: Runtime) -> None:
        for bot in BOTS:
            rt.submit(SetBot(bot, enabled=False)).wait()
        rt.submit(RemoveTap()).wait()
        if self.args.mode == "hw":
            delta = crc_errors() - self.crc_start
            poisons = self._poisons(rt) - self.poison_start
            self.check(
                "poisons",
                delta == poisons,
                f"{poisons} poisoned frames, ens16f0 rx_crc_errors delta {delta}",
            )
        else:
            self.log("partner rx_crc_errors not applicable in netns mode")

    def compare(self) -> None:
        a = self.args
        try:
            report = replay(a.journal, tolerance=a.tolerance, offset=a.offset)
        except (OSError, ValueError, BusError) as exc:
            self.log(f"replay FAIL {exc}")
            self.failed += 1
        else:
            for line in report.lines():
                self.log(line)

    def _soak(self, rt: Runtime) -> None:
        nic = rt.venue.nic
        self.log(f"card: register map {nic.version:#010x}, {nic.link()}")
        for bot in BOTS:
            ticket = rt.submit(SetBot(bot, enabled=not self.recording))
            if self.recording:
                ticket.wait()
        samples = 0
        errors: set[str] = set()
        windows: list[int] = []
        window_start, window_total = time.monotonic(), rt.capture.total
        end = time.monotonic() + self.args.seconds
        halfway = end - self.args.seconds / 2
        drops_before = self._drops(rt)  # frames the ring dropped before the runtime drained it
        time.sleep(SAMPLE_S)
        self.baseline = self._drops(rt)
        self.log(f"rx_drops {drops_before} at the start, {self.baseline} once draining")
        if self.recording:
            self.start_recording(rt)
        watchdog_due = self.recording
        while time.monotonic() < end:
            if watchdog_due and time.monotonic() >= halfway:
                self.watchdog_check(rt)
                watchdog_due = False
            if self.recording:
                until = halfway if watchdog_due else end
                time.sleep(max(0, min(SAMPLE_S, until - time.monotonic())))
            else:
                time.sleep(SAMPLE_S)
            snap = rt.snapshot()
            samples += 1
            errors.update(snap.errors)
            if self.recording and self.before_last_ten is None and time.monotonic() >= end - 600:
                self.before_last_ten = self._committed(rt)
            if time.monotonic() - window_start >= LIVE_WINDOW_S:
                windows.append(rt.capture.total - window_total)
                window_start, window_total = time.monotonic(), rt.capture.total
                self.commits.append(self._committed(rt))
            if samples % 30 == 0:
                self.log(f"{samples} samples, {self._committed(rt)} commits, "
                         f"capture {rt.capture.total} rows")  # fmt: skip
        if watchdog_due:
            self.check("WATCHDOG", False, "run ended before the watchdog check")
        self.kill_check(rt)
        if self.recording:
            # A deliberate hole in the feed invalidates subsequent book comparisons.
            errors.update(rt.snapshot().errors)
            self.book_checks(rt, samples, errors)
            if rt.snapshot().killed:
                self.gap_check(rt)
                self.unkill_check(rt)
            else:
                self.check("KILL held for feed gap", False, "KILL is clear")
            self.end_recording(rt)
            if self.args.link_pull:
                self.link_check(rt)
        rt.stop()
        self.final_checks(rt, samples, errors, windows)

    @staticmethod
    def _drops(rt: Runtime) -> list[int]:
        return [rt.venue.nic.counters(p).rx_drops for p in (0, 1)]

    @staticmethod
    def _committed(rt: Runtime) -> int:
        return rt.counters[Reason.COMMITTED]

    def watchdog_check(self, rt: Runtime) -> None:
        start = len(rt.controller.events)
        rt.submit(SetHeartbeat(False)).wait()
        try:
            time.sleep(2 * rt.config.watchdog_ms / 1000)
            credits = self.journal.credits()
            expired = rt.snapshot().watchdog_expired
            events = [
                e
                for e in rt.controller.events[start:]
                if e.reason == Reason.WATCHDOG and e.entry == ALL_ENTRIES
            ]
            self.expected_events.append(Reason.WATCHDOG)
            self.check(
                "WATCHDOG",
                len(events) == 1 and expired and credits == 0,
                f"{len(events)} all-entry events, expired={expired}, credits={credits}",
            )
        finally:
            rt.submit(SetHeartbeat(True)).wait()
        rt.submit(SetStrategy(False)).wait()
        self.recovered_at = self._committed(rt)
        last = self.journal.last_commit_sof
        self.check(
            "no commits after expiry",
            bool(events) and last <= events[0].sof,
            f"last commit sof={last}, expiry sof={[e.sof for e in events]}",
        )
        rt.submit(SetStrategy(True)).wait()
        time.sleep(2 * rt.config.heartbeat_ms / 1000)
        snap = rt.snapshot()
        self.check(
            "watchdog recovery",
            snap.heartbeat and not snap.watchdog_expired and snap.strategy,
            f"heartbeat={snap.heartbeat}, expired={snap.watchdog_expired}, "
            f"strategy={snap.strategy}",
        )

    def kill_check(self, rt: Runtime) -> None:
        self.kill_disarms = len(rt.controller.events)
        if self.recording:
            credits = self.journal.credits()
            self.check("armed before KILL", credits > 0, f"credits={credits}")
        before = self._committed(rt)
        rt.submit(Kill()).wait()
        held = self._committed(rt)
        stopped = rt.counters[Reason.KILL]
        self.held = held
        orders = rt.venue.stats()["orders"]
        time.sleep(KILL_HOLD_S)
        later = rt.venue.stats()["orders"]
        self.check(
            "KILL stops the orders",
            self._committed(rt) == held and rt.snapshot().killed,
            f"{held - before} commits while KILL landed, none in the {KILL_HOLD_S:.0f} s after; "
            f"exchange orders {orders} then {later} (the bots' included)",
        )

        if self.recording:
            delta = rt.counters[Reason.KILL] - stopped
            self.check("KILL counter rises", delta > 0, f"{delta} stopped triggers")

    def gap_check(self, rt: Runtime) -> None:
        start = len(rt.controller.events)
        try:
            dropped = drop_feed(rt.venue.profile.feed_udp_port)
        except GapUnavailable as exc:
            self.check("feed gap", False, f"skipped: {exc}")
            return
        self.expected_events.append(Reason.MOLD_GAP)
        deadline = time.monotonic() + 2
        while len(rt.controller.events) == start and time.monotonic() < deadline:
            time.sleep(0.05)
        events = [
            e
            for e in rt.controller.events[start:]
            if e.reason == Reason.MOLD_GAP and e.entry == ALL_ENTRIES
        ]
        credits = self.journal.credits()
        self.check(
            "MOLD_GAP under KILL",
            dropped > 0 and len(events) == 1 and credits == 0 and rt.snapshot().killed,
            f"{dropped} packets dropped, {len(events)} all-entry events, credits={credits}",
        )

    def unkill_check(self, rt: Runtime) -> None:
        # Manual rearm requires the strategy to release its rules.
        rt.submit(SetStrategy(False)).wait()
        if not rt.snapshot().killed:
            self.check("rearm under KILL", False, "KILL cleared before rearm")
            return
        rt.submit(Rearm()).wait()
        credits = self.journal.credits()
        self.check(
            "rearm under KILL",
            credits > 0 and rt.snapshot().killed and self._committed(rt) == self.held,
            f"credits={credits}, commits={self._committed(rt)}",
        )
        rt.submit(DisarmAll()).wait()
        credits = self.journal.credits()
        commits = self._committed(rt)
        self.check(
            "disarm all",
            credits == 0 and commits == self.held,
            f"credits={credits}, commits={commits}",
        )
        if credits:
            return  # never clear KILL with armed rules
        refused = False
        try:
            rt.submit(Unkill("yes")).wait()
        except ConsoleError:
            refused = True
        snap = rt.wait_snapshot(rt.snapshot().version)
        self.check("wrong confirmation refused", refused and snap.killed, f"killed={snap.killed}")
        rt.submit(Unkill(UNKILL_CONFIRM)).wait()
        snap = rt.wait_snapshot(rt.snapshot().version)
        self.check(UNKILL_CONFIRM, not snap.killed, f"killed={snap.killed}")

    def link_check(self, rt: Runtime) -> None:
        # Link transitions aren't inputs to replay. Exercise them after removing the tap.
        start = len(rt.controller.events)
        input("Unplug port 0, then press Enter. ")
        rt.wait_snapshot(rt.snapshot().version)
        events = rt.controller.events[start:]
        self.expected_events.append(Reason.DISARM_LINK)
        self.check(
            "DISARM_LINK",
            any(
                e.reason == Reason.DISARM_LINK and e.entry == ALL_ENTRIES and e.flow == 0
                for e in events
            ),
            f"{len(events)} events on cable pull",
        )
        input("Reconnect port 0, then press Enter. ")

    def check_disarms(self, rt: Runtime) -> None:
        # Once expired, each trigger stopped by the watchdog has its own per-entry record.
        disarms = [
            e.reason
            for e in rt.controller.events
            if e.reason != Reason.WATCHDOG or e.entry == ALL_ENTRIES
        ]
        self.check(
            "only deliberate disarms",
            disarms == self.expected_events,
            f"events {[r.name for r in disarms]}",
        )

    def book_checks(self, rt: Runtime, samples: int, errors: set[str]) -> None:
        self.check("host books equal the exchange's at the same feed message",
                   rt.book_checks > 0 and rt.book_mismatches == 0,
                   f"{rt.book_checks} comparisons, {rt.book_mismatches} mismatches, "
                   f"{samples} samples")  # fmt: skip
        self.check("no runtime errors", not errors, f"{sorted(errors)[:3]}")

    def final_checks(self, rt: Runtime, samples: int, errors: set[str], windows: list[int]) -> None:
        nic = rt.venue.nic
        if not self.recording:
            self.book_checks(rt, samples, errors)
        drops = [n - b for n, b in zip(self._drops(rt), self.baseline, strict=True)]
        link = nic.link()
        overflow = any(link.cdc_overflow) or any(link.demux_overflow)
        self.check("no frame dropped at the card", drops == [0, 0] and not overflow,
                   f"rx_drops after the start {drops}, cdc_overflow {link.cdc_overflow}, "
                   f"demux_overflow {link.demux_overflow}")  # fmt: skip
        stats = rt.venue.stats()
        tokens = [t for s in rt.sessions for t in s.orders]
        ours = Counter(
            (f.token, f.quantity, f.price, f.match) for s in rt.sessions for f in s.fills
        )
        theirs = Counter((f.token, f.quantity, f.price, f.match_id) for f in rt.exchange_fills)
        self.check(
            "tokens unique, throttle never exceeded, fills matched",
            len(tokens) == len(set(tokens))
            and (stats["duplicate_tokens"], stats["throttle_breaches"], stats["malformed"])
            == (0, 0, 0)
            and stats["fills_lost"] == 0
            and ours == theirs
            and bool(ours),
            f"{len(tokens)} orders, {sum(ours.values())} fills, {self._committed(rt)} commits, "
            f"exchange stats {stats}",
        )
        self.check("capture live", bool(windows) and min(windows) > 0,
                   f"wire rows per minute: min {min(windows, default=0)}, "
                   f"total {rt.capture.total}")  # fmt: skip
        if self.recording:
            self.check_disarms(rt)
            accepted = sum(
                o.by_trigger and o.status in (OrderStatus.LIVE, OrderStatus.DONE)
                for s in rt.sessions
                for o in s.orders.values()
            )
            self.check(
                "exchange accepted every commit",
                accepted == self._committed(rt),
                f"{accepted} accepted, {self._committed(rt)} committed",
            )
            late = self._committed(rt) - max(self.recovered_at, self.before_last_ten or 0)
            self.check(
                "the rules still fire at the end",
                late > 0,
                f"{late} commits after recovery within the last ten minutes",
            )
        else:
            disarms = Counter(e.reason.name for e in rt.controller.events)
            self.check("no disarm before KILL (feed gap, watchdog, book state, link, session)",
                       self.kill_disarms == 0,
                       f"{self.kill_disarms} before KILL; all events {dict(disarms)}")  # fmt: skip
            late = (
                self.commits[-1] - self.commits[-STILL_FIRING]
                if len(self.commits) > STILL_FIRING
                else 0
            )
            self.check("the rules still fire at the end", late > 0,
                       f"{late} commits in the last {STILL_FIRING - 1} minutes")  # fmt: skip
        traffic = nic.traffic(0)
        self.log(f"card port 0: {traffic}")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="The console on the card over PCIe, soaked")
    p.add_argument("--executor", choices=("host", "card", "model"), default="host")
    p.add_argument("--mode", choices=("hw", "netns"), default="hw")
    p.add_argument("--journal", type=Path, metavar="DIR")
    p.add_argument("--tolerance", type=int, help="calibrated timing tolerance in card cycles")
    p.add_argument(
        "--offset", type=int,
        help="calibrated sof minus ts_sof in card cycles (default: the run's median)",
    )  # fmt: skip
    p.add_argument("--link-pull", action="store_true", help="prompt for a port 0 cable pull")
    p.add_argument("--exchange", default="/run/soupbin/exch.sock", help="the daemon's socket")
    p.add_argument("--netns", default="exch", help="the daemon's network namespace")
    p.add_argument("--pci", help="the card's PCIe address (default: the first card)")
    p.add_argument("--seconds", type=float, default=3600.0)
    p.add_argument("--log", type=Path, help="write the log here too")
    p.add_argument("console", nargs="*", help="after --: the console's own arguments")
    args = p.parse_args(argv)
    if args.executor == "card":
        if args.mode != "hw":
            p.error("--executor card needs --mode hw")
        if args.tolerance is None or args.tolerance < 0:
            p.error("--executor card needs a calibrated, non-negative --tolerance")
    else:
        if args.link_pull:
            p.error("--link-pull needs --executor card")
        if args.executor == "model" and args.mode != "netns":
            p.error("--executor model needs --mode netns")
        if args.tolerance or args.offset:
            p.error("only --executor card takes a nonzero tolerance or offset")
        args.tolerance = args.offset = 0
    if args.journal is None:
        args.journal = Path("/var/tmp/console_soak") / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return args


def _terminate(signum: int, frame: FrameType | None) -> None:
    # Unwind the drop rule and the console even when the supervisor stops the soak.
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    EXCH[-1] = args.netns  # the feed gap and the partner's counters live in the daemon's namespace
    soak = Soak(args)
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        code = soak.run()
    except Exception as e:  # the log must still say how far it got
        soak.check("run", False, f"{type(e).__name__}: {e}")
        soak.verdict()
        code = 1
    finally:
        signal.signal(signal.SIGTERM, previous)
        if args.log is not None:  # a stopped soak still leaves its log
            args.log.write_text("\n".join(soak.lines) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
