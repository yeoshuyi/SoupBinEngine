"""Replay a synthetic feed on port zero alongside a card-owned idle session.

Use --mock for an in-process exchange and MockNic. On the board, stop the console and
bots first. --sender-only measures unmirrored top speed, --sweep finds a lossless rate,
and --pps verifies the full capture. Rates are frames per second or 'top'.
"""

from __future__ import annotations

import argparse
import gc
import multiprocessing
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from multiprocessing.queues import Queue
from pathlib import Path
from typing import TextIO

from sw.apps.console.runtime import ACCOUNTS, PORT_RUNS, SPECS
from sw.apps.t2tsession.session import OrderSession, SessionState
from sw.flow.port_share import PortShare, route
from sw.flow.tcp import Endpoint, State, TcpClient
from sw.hal.nic import DMA_REGIONS, SLOTS, Nic, RxFrame
from sw.hal.xdma import XdmaBus
from sw.pktio.board import FEED_PORT, PROFILE, counters, deltas, prepare
from sw.pktio.feed import feed_entry
from sw.pktio.feed_check import FeedCheck, PcapBook
from sw.proto.codec import Decoded
from tests.hw import board
from tools.mock_titan.control import ControlClient
from tools.mock_titan.exchange import Exchange
from tools.mock_titan.lab import Lab

MIN_MESSAGES = 1_000_000
FLOW = 1
USER = ACCOUNTS[FLOW].username
CONTROL = "/run/soupbin/exch.sock"


@dataclass(frozen=True)
class Result:
    count: int
    messages: int
    checkpoints: int
    digest: str
    errors: list[str]
    cpu: float


def build_books(
    ref: PcapBook, incoming: Queue[list[RxFrame] | None], results: Queue[Result | str]
) -> None:
    try:
        _consume(ref, incoming, results)
    except Exception:
        results.put(traceback.format_exc())
        raise


def _consume(
    ref: PcapBook, incoming: Queue[list[RxFrame] | None], results: Queue[Result | str]
) -> None:
    # A collector pass on a large book holds the worker for milliseconds and backs the queue
    # up into the reader. The book makes few reference cycles, so collect between runs only.
    gc.disable()
    check = FeedCheck(ref)
    start = time.process_time()
    while (batch := incoming.get()) is not None:
        if batch:
            for frame in batch:
                check.on_frame(frame)
        else:
            results.put(
                Result(
                    check.count,
                    check.messages,
                    check.checkpoints,
                    check.digest.hexdigest(),
                    check.errors(),
                    time.process_time() - start,
                )
            )
            check = FeedCheck(ref)
            gc.collect()
            start = time.process_time()


# Batches of up to 32 frames: about 32k frames, 30 MB. Each full-book comparison holds the
# worker while the feed keeps arriving, and the worker has little spare rate to catch up
# before the next one, so the backlog must absorb several in a row.
BACKLOG = 1024


class BookWorker:
    """Bound the backlog to BACKLOG batches. An empty batch ends a run, None ends the worker."""

    def __init__(self, ref: PcapBook) -> None:
        # Start once before opening devices. Only the reference and queues cross processes.
        ctx = multiprocessing.get_context("spawn")
        self.ref = ref
        self.pending: list[RxFrame] = []
        self.incoming: Queue[list[RxFrame] | None] = ctx.Queue(maxsize=BACKLOG)
        self.results: Queue[Result | str] = ctx.Queue()
        self.process = ctx.Process(target=build_books, args=(ref, self.incoming, self.results))
        self.process.start()

    def _worker_error(self, failure: str | None = None) -> RuntimeError:
        if failure is not None:
            # The traceback can arrive just before the child finishes exiting.
            self.process.join(timeout=1)
        else:
            try:
                result = self.results.get_nowait()
                if isinstance(result, str):
                    failure = result
            except queue.Empty:
                pass  # killed without a Python traceback
        alive = self.process.is_alive()
        message = f"book process is_alive()={alive} exitcode={self.process.exitcode}"
        return RuntimeError(f"{message}\n{failure}" if failure else message)

    def _check_worker(self) -> None:
        if not self.process.is_alive() or self.process.exitcode is not None:
            raise self._worker_error()

    def _put(self, batch: list[RxFrame]) -> None:
        try:
            self.incoming.put(batch, timeout=5)
        except queue.Full as exc:
            self._check_worker()
            raise TimeoutError("book input queue stayed full") from exc

    def push(self, frame: RxFrame) -> None:
        self._check_worker()
        self.pending.append(frame)
        if len(self.pending) == 32:
            self._put(self.pending)
            self.pending = []

    def finish(self) -> Result:
        self._check_worker()
        if self.pending:
            self._put(self.pending)
            self.pending = []
        self._put([])
        deadline = time.monotonic() + 10
        while True:
            try:
                result = self.results.get(timeout=0.1)
            except queue.Empty as exc:
                self._check_worker()
                if time.monotonic() >= deadline:
                    raise TimeoutError("book result timed out") from exc
            else:
                if isinstance(result, str):
                    raise self._worker_error(result)
                self._check_worker()
                return result

    def close(self) -> None:
        if self.process.is_alive():
            try:
                self.incoming.put(None, timeout=1)
                self.process.join(timeout=5)
            except queue.Full:
                pass  # a stalled worker is terminated below
        if self.process.is_alive():
            self.process.terminate()
            self.process.join()
        self.incoming.cancel_join_thread()
        self.incoming.close()
        self.results.close()
        self.process.close()


class Idle(OrderSession):
    """Count complete SoupBinTCP packets, even across TCP segment boundaries."""

    received = 0

    def _packet(self, p: Decoded) -> None:
        if p.name == "server_heartbeat":
            self.received += 1
        super()._packet(p)


class Reader:
    def __init__(self, nic: Nic, lab: Lab | None, control: ControlClient | None) -> None:
        self.nic = nic
        self.lab = lab
        self.control = control
        self.worker: BookWorker | None = None
        self.other = 0
        self.silent = False
        self.cpu = 0.0
        self.share = PortShare(nic, self.drain)
        self.port = PROFILE.local_ports[FLOW] + 2 * (int(time.time() * 10) % PORT_RUNS)
        clock = lab.now if lab else time.monotonic
        client = TcpClient(
            self.share,
            0,
            Endpoint(PROFILE.card_mac, PROFILE.card_ip, self.port),
            PROFILE.exchange_ip,
            PROFILE.session_ports[FLOW],
            now=clock,
        )
        self.session = Idle(client, USER, ACCOUNTS[FLOW].password, clock, token_base=10**12)

    def open(self) -> None:
        self.session.login(timeout=10)
        self.session.hand_off(self.nic.flows(), FLOW)
        if self.lab is None:
            self.settle()

    def settle(self, quiet: float = 0.5, limit: float = 60.0) -> None:
        """Wait out the login's replay of the session's earlier messages.

        A new session object logs in from sequence 1, so the exchange resends everything the
        user was sent before, hundreds of frames. Handling them on the reader while the feed
        arrives would stall the drain, so no measured step starts until the session is quiet.
        """
        clock = self.session.now
        end = clock() + limit
        seen, since = self.other, clock()
        while clock() < end:
            self.poll()
            if self.other != seen:
                seen, since = self.other, clock()
            elif clock() - since >= quiet:
                return
        raise RuntimeError(f"the session was still receiving after {limit:.0f} s")

    def close(self) -> None:
        self.worker = None
        if self.session.on_card:
            self.session.take_back()
        if self.session.state is SessionState.OPEN:
            self.session.logout(timeout=10)

    def drain(self) -> None:
        for frame in self.nic.receive(0):
            if self.worker is not None and self.worker.ref.matches(frame.data):
                self.worker.push(frame)
                continue
            self.other += 1
            route(frame, [(self.share, self.port)])

    def poll(self) -> None:
        self.silent |= self.session.server_silent
        self.session.poll()
        self.silent |= self.session.server_silent

    def listed(self) -> bool:
        if self.lab:
            return any(s.username == USER and not s.closed for _, s in self.lab.sessions)
        assert self.control is not None
        return any(
            s["username"] == USER and s["state"] == "open" and s["partition"] == FLOW
            for s in self.control.call("status")["sessions"]
        )

    def heartbeats(self, sent: int, heard: int) -> bool:
        """Even a short burst must leave a connection that exchanges heartbeats."""
        s = self.session
        deadline = s.now() + 3
        while (s.heartbeats_sent == sent or s.received == heard) and s.now() < deadline:
            self.poll()
        return (
            s.on_card
            and s.state is SessionState.OPEN
            and s.client.state is State.ESTABLISHED
            and s.heartbeats_sent > sent
            and s.received > heard
            and not self.silent
            and self.nic.flows().state(FLOW).fpga
            and self.listed()
        )


def send(path: Path, rate: str, count: int, poll: Callable[[], None]) -> str:
    """Keep draining while the replay process runs. Its output cannot block the pipe."""
    pace = ["--topspeed"] if rate == "top" else ["--pps", rate]
    cmd = [
        *board.EXCH,
        sys.executable,
        "-m",
        "tools.pcap_replay",
        str(path.resolve()),
        "--netns",
        "",
        "--iface",
        board.IFACE,
        *pace,
    ]
    deadline = time.monotonic() + 30 + (0 if rate == "top" else 2 * count / int(rate))
    with (
        tempfile.TemporaryFile(mode="w+t") as output,
        subprocess.Popen(
            cmd, stdout=output, stderr=subprocess.STDOUT, start_new_session=True
        ) as proc,
    ):
        try:
            while proc.poll() is None:
                poll()
                if time.monotonic() > deadline:
                    raise TimeoutError("replay timed out")
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        output.seek(0)
        text = output.read()
        if proc.returncode:
            raise RuntimeError(f"replay exited {proc.returncode}: {text}")
        return text


def replay(
    path: Path, ref: PcapBook, rate: str, reader: Reader, overflow: bool, log: Callable[[str], None]
) -> tuple[dict[str, int], float]:
    """Measure just the replay. Handle the sender-only run with the mirror off."""
    lab, nic = reader.lab, reader.nic
    poll = reader.poll if reader.worker else reader.drain
    poll()
    reader.other = 0
    before = counters(nic, lab.cable.stats.to_card if lab else board.tx_packets())
    start, cpu = time.monotonic(), time.process_time()
    count = len(ref.frames)
    output = ""
    if lab:
        # A deterministic burst per poll. The lab clock and NIC have no PCIe timing.
        batch = 32 if rate == "top" else min(32, max(1, int(rate) // 1000))
        if overflow:
            for _ in range(max(0, SLOTS + 1 - count)):
                lab.card.arrive(0, b"ring filler")
        for i, data in enumerate(ref.frames, 1):
            lab.card.arrive(0, data)
            if (overflow and i == SLOTS + 1) or (not overflow and i % batch == 0):
                poll()
                overflow = False
        poll()
    else:
        # A collector pass stalls the reader for up to 4 ms, longer than the 64-slot ring
        # lasts above about 16,000 frames/s. The drain allocates no cycles, so pause it.
        gc.disable()
        try:
            output = send(path, rate, count, poll)
        finally:
            gc.enable()
        # The sender can exit while its last frames are still in the transmit queue.
        until = time.monotonic() + 0.05
        while time.monotonic() < until:
            poll()
    duration = time.monotonic() - start
    reader.cpu = (time.process_time() - cpu) / duration
    after = counters(nic, lab.cable.stats.to_card + count if lab else board.tx_packets())
    delta = deltas(before, after)
    rated = re.search(r"([\d.]+) pps", output)
    fps = float(rated[1]) if rated else count / duration
    log(
        f"rate={rate} frames={count} rx_drops={delta['rx_drops']} reader_cpu={reader.cpu:.1%} "
        f"tx_packets={delta['tx_packets']} rx_frames={delta['rx_frames']} "
        f"rx_oversize={delta['rx_oversize']} rx_fcs_errors={delta['rx_fcs_errors']} "
        f"other={reader.other} sender={fps:.1f} frames/s "
        f"{fps * ref.octets * 8 / count / 1e6:.2f} Mb/s"
    )
    return delta, fps


def accounting_errors(delta: dict[str, int], frames: int, feed: int | None) -> list[str]:
    """Why the counters don't account for the replay, or nothing.

    Other port-0 traffic (the daemon's own feed, session heartbeats and ACKs) shares the wire
    and the ring, and can land between a counter snapshot and the drain around it. So the exact
    checks are on what both ends of the fibre counted and on the feed frames the host saw.
    """
    errors = []
    if delta["tx_packets"] != delta["rx_frames"]:
        errors.append(f"X520 sent {delta['tx_packets']} frames, card received {delta['rx_frames']}")
    if delta["rx_frames"] < frames:
        errors.append(f"card received {delta['rx_frames']} frames, fewer than the {frames} sent")
    if feed is not None and feed != frames:
        errors.append(f"host saw {feed} feed frames of {frames}")
    errors += [f"{key} rose by {delta[key]}" for key in ACCOUNTED if delta[key]]
    return errors


ACCOUNTED = ("rx_fcs_errors", "rx_drops", "rx_oversize")


def run(args: argparse.Namespace, log: Callable[[str], None]) -> bool:
    ref = PcapBook(args.pcap, PROFILE.feed_group, FEED_PORT)
    if ref.total_frames != len(ref.frames):
        raise ValueError("replay needs a capture of only the selected feed")
    line = 10e9 / (8 * (ref.octets / len(ref.frames) + 24))
    log(f"{args.pcap} messages={ref.messages} frames={len(ref.frames)} line={line:.1f} frames/s")
    if not (args.mock or args.sweep or args.sender_only) and ref.messages < MIN_MESSAGES:
        raise ValueError(f"--pps needs at least {MIN_MESSAGES:,} delivered messages")
    with ExitStack() as stack:
        worker = stack.enter_context(closing(BookWorker(ref)))
        lab = None
        control = None
        if args.mock:
            log("MockNic: functional bursts, rates are not board measurements")
            lab = Lab(Exchange(list(SPECS), list(ACCOUNTS)), flows=16, t2t=True)
            nic = lab.nic
            prepare(nic, FEED_PORT, False)
            # With trading killed, skip the cost of simulating every trigger CAM lookup.
            lab.card.t2t = None
        else:
            bus = stack.enter_context(XdmaBus.open(board.BDF, dma_regions=DMA_REGIONS))
            log(f"preflight {board.preflight(bus, mirror=False)}")
            nic = Nic(bus)
            if not args.sender_only:
                control = stack.enter_context(closing(ControlClient(CONTROL)))
        reader = Reader(nic, lab, control)
        delta, top = replay(args.pcap, ref, "top", reader, False, log)
        if errors := accounting_errors(delta, len(ref.frames), None):
            log(f"sender run not accounted: {errors}")
            return False
        log(f"sender top={top:.1f} frames/s")
        if args.sender_only:
            return True
        nic.set_match(0, 1, feed_entry(PROFILE.feed_group, FEED_PORT))
        stack.callback(reader.close)
        reader.open()
        rates = args.sweep.split(",") if args.sweep else [args.pps]
        best = -1
        drops = []
        rows = []
        for i, rate in enumerate(rates):
            s = reader.session
            sent, heard = s.heartbeats_sent, s.received
            reader.worker = worker
            delta, _ = replay(args.pcap, ref, rate, reader, args.force_overflow, log)
            check = worker.finish()
            reader.worker = None
            alive = reader.heartbeats(sent, heard)
            log(
                f"{USER} flow={FLOW} sent={s.heartbeats_sent - sent} received={s.received - heard} "
                f"silent={reader.silent} open_and_listed={alive} feed={check.count} "
                f"messages={check.messages} checkpoints={check.checkpoints} "
                f"book_cpu={check.cpu:.3f}s sha256={check.digest} errors={check.errors}"
            )
            drops.append(delta["rx_drops"])
            rows.append(f"{rate:>8} {check.count:8} {drops[-1]:9} {reader.cpu:10.1%}")
            if not alive or delta["rx_oversize"] or delta["rx_fcs_errors"]:
                log(
                    f"rate {rate}: session alive={alive}, rx_oversize={delta['rx_oversize']}, "
                    f"rx_fcs_errors={delta['rx_fcs_errors']}"
                )
                return False
            if not drops[-1]:
                errors = check.errors + accounting_errors(delta, len(ref.frames), check.count)
                if errors:
                    log(f"rate {rate}: {errors}")
                    return False
                best = i
            elif not args.sweep and not args.mock and i == 0:
                fallback = int(top if rate == "top" else rate) // 2
                rates.append(str(max(1, fallback)))
        if args.sweep:
            log("    rate   frames  rx_drops reader_cpu")
            for row in rows:
                log(row)
        if best < 0:
            return False
        next_drops = args.next_drops
        if args.sweep and best + 1 < len(drops):
            next_drops = drops[best + 1]
        elif not args.sweep and best > 0:
            next_drops = drops[0]
        if next_drops is None:
            next_drops = "n/a" if rates[best] == "top" else "unknown"
        log(
            f"R_max={rates[best]} next_step_drops={next_drops} sender_top={top:.1f} line={line:.1f}"
        )
        return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pcap", type=Path, required=True)
    parser.add_argument("--log", type=Path)
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--force-overflow", action="store_true", help="overfill the mock ring")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sender-only", action="store_true")
    mode.add_argument("--sweep", help="ascending comma-separated rates, e.g. 1000,2000,4000,top")
    mode.add_argument("--pps")
    parser.add_argument("--next-drops", type=int, help="drops at the next higher sweep rate")
    args = parser.parse_args(argv)
    if args.pps is None and args.sweep is None and not (args.mock or args.sender_only):
        parser.error("choose --pps, --sweep or --sender-only for a board run")
    if args.pps is None:
        args.pps = "top"
    if args.force_overflow and (not args.mock or args.sender_only):
        parser.error("--force-overflow needs a mirrored --mock run")
    rates = args.sweep.split(",") if args.sweep is not None else [args.pps]
    if any(not (r.isdigit() and int(r) > 0) for r in rates if r != "top"):
        parser.error("rates must be positive integers or top")
    numeric = [int(r) for r in rates if r != "top"]
    if args.next_drops is not None and args.next_drops < 0:
        parser.error("drops cannot be negative")
    if "top" in rates[:-1] or numeric != sorted(set(numeric)):
        parser.error("give rates in ascending order with top last")
    with ExitStack() as stack:
        output: TextIO | None = stack.enter_context(args.log.open("w")) if args.log else None

        def log(line: str) -> None:
            print(line, flush=True)
            if output:
                print(line, file=output, flush=True)

        try:
            ok = run(args, log)
        except Exception as exc:
            log(f"{type(exc).__name__}: {exc}")
            ok = False
        if not ok:
            log("FAIL")
        elif args.sender_only:
            log("SENDER DONE")
        elif args.sweep:
            log("SWEEP DONE")
        elif args.mock:
            log("MOCK PASS")
        else:
            log("PASS: the live book from the card")
        return int(not ok)


if __name__ == "__main__":
    sys.exit(main())
