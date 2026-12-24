"""The console on the card over PCIe, trading the exchange daemon for an hour with its bots.

Needs `top_nic_pcie` built with FLOWS=16 loaded and bound to vfio-pci, port 0 cabled to the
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
The log ends in PASS or FAIL.
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from collections import Counter
from pathlib import Path

from sw.apps.console.runtime import Kill, Runtime, SetBot
from sw.apps.console.server import prepare
from sw.hal.t2t import Reason

SAMPLE_S = 10.0
LIVE_WINDOW_S = 60.0  # the capture must grow in every window this long
KILL_HOLD_S = 20.0
STILL_FIRING = 11  # windows: the rules must commit in the last ten minutes
BOTS = ("MM", "TAKER", "NOISE", "SELLER")


class Soak:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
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
        argv = ["--hw", "--exchange", f"unix:{a.exchange}", "--executor", "host", *a.console]
        if a.pci:
            argv += ["--pci", a.pci]
        server, url = prepare(argv)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.log(f"console in hw mode at {url.split('?')[0]}")
        try:
            return self._soak(server.console.runtime)
        finally:
            server.shutdown()
            server.server_close()
            server.console.close()

    def _soak(self, rt: Runtime) -> int:
        nic = rt.venue.nic
        self.log(f"card: register map {nic.version:#010x}, {nic.link()}")
        for bot in BOTS:
            rt.submit(SetBot(bot, enabled=True))
        samples = 0
        errors: set[str] = set()
        windows: list[int] = []
        window_start, window_total = time.monotonic(), rt.capture.total
        end = time.monotonic() + self.args.seconds
        drops_before = self._drops(rt)  # frames the ring dropped before the runtime drained it
        time.sleep(SAMPLE_S)
        self.baseline = self._drops(rt)
        self.log(f"rx_drops {drops_before} at the start, {self.baseline} once draining")
        while time.monotonic() < end:
            time.sleep(SAMPLE_S)
            snap = rt.snapshot()
            samples += 1
            errors.update(snap.errors)
            if time.monotonic() - window_start >= LIVE_WINDOW_S:
                windows.append(rt.capture.total - window_total)
                window_start, window_total = time.monotonic(), rt.capture.total
                self.commits.append(self._committed(rt))
            if samples % 30 == 0:
                self.log(f"{samples} samples, {self._committed(rt)} commits, "
                         f"capture {rt.capture.total} rows")  # fmt: skip
        self.kill_check(rt)
        rt.stop()
        self.final_checks(rt, samples, errors, windows)
        verdict = "PASS" if not self.failed else f"FAIL ({self.failed} checks)"
        self.log(f"{verdict}: the console on the card over PCIe with the host executor")
        return 0 if not self.failed else 1

    @staticmethod
    def _drops(rt: Runtime) -> list[int]:
        return [rt.venue.nic.counters(p).rx_drops for p in (0, 1)]

    @staticmethod
    def _committed(rt: Runtime) -> int:
        return rt.counters[Reason.COMMITTED]

    def kill_check(self, rt: Runtime) -> None:
        self.kill_disarms = len(rt.controller.events)
        before = self._committed(rt)
        rt.submit(Kill()).wait()
        held = self._committed(rt)
        orders = rt.venue.stats()["orders"]
        time.sleep(KILL_HOLD_S)
        later = rt.venue.stats()["orders"]
        self.check(
            "KILL stops the orders",
            self._committed(rt) == held and rt.snapshot().killed,
            f"{held - before} commits while KILL landed, none in the {KILL_HOLD_S:.0f} s after; "
            f"exchange orders {orders} then {later} (the bots' included)",
        )

    def final_checks(self, rt: Runtime, samples: int, errors: set[str], windows: list[int]) -> None:
        nic = rt.venue.nic
        self.check("host books equal the exchange's at the same feed message",
                   rt.book_checks > 0 and rt.book_mismatches == 0,
                   f"{rt.book_checks} comparisons, {rt.book_mismatches} mismatches, "
                   f"{samples} samples")  # fmt: skip
        self.check("no runtime errors", not errors, f"{sorted(errors)[:3]}")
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="The console on the card over PCIe, soaked")
    p.add_argument("--exchange", default="/run/soupbin/exch.sock", help="the daemon's socket")
    p.add_argument("--pci", help="the card's PCIe address (default: the first card)")
    p.add_argument("--seconds", type=float, default=3600.0)
    p.add_argument("--log", type=Path, help="write the log here too")
    p.add_argument("console", nargs="*", help="after --: the console's own arguments")
    args = p.parse_args(argv)
    soak = Soak(args)
    try:
        code = soak.run()
    except Exception as e:  # the log must still say how far it got
        soak.check("run", False, f"{type(e).__name__}: {e}")
        soak.log("FAIL: the console on the card over PCIe with the host executor")
        code = 1
    if args.log is not None:
        args.log.write_text("\n".join(soak.lines) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
