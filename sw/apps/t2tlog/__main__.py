"""Capture the tick-to-trade log ring or convert an existing capture."""

import argparse
import signal
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Thread
from types import FrameType

from sw.hal.csr import BusError, CsrBus
from sw.hal.jtag import JtagBus
from sw.hal.mock_nic import MockNic
from sw.hal.t2t import T2t, T2tError
from sw.hal.xdma import XdmaBus

from .log import convert, drain, records


def stopper(stop: Event) -> Callable[[int, FrameType | None], None]:
    """A SIGINT handler that sets `stop` from another thread. The handler runs on the main
    thread, which may hold the event's lock inside stop.wait(): Event.set() there deadlocks."""

    def handler(signum: int, frame: FrameType | None) -> None:
        Thread(target=stop.set, daemon=True).start()

    return handler


def _capture(args: argparse.Namespace) -> None:
    with ExitStack() as stack:
        bus: CsrBus
        if args.pci is not None:
            bus = stack.enter_context(XdmaBus.open(args.pci))
        elif args.jtag is not None:
            bus = stack.enter_context(JtagBus.open(args.jtag))
        else:
            bus = MockNic(flows=1, t2t=True)
        stop = Event()
        # Finish the current batch even if SIGINT arrives just after the tail advances.
        previous = signal.signal(signal.SIGINT, stopper(stop))
        stack.callback(signal.signal, signal.SIGINT, previous)
        stats = drain(
            T2t(bus),
            args.file,
            count=args.count,
            duration=args.duration,
            interval=args.interval,
            stop=stop,
        )
        print(
            f"written={stats.written} dropped_start={stats.dropped_start}"
            f" dropped_end={stats.dropped_end}"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="t2tlog", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("drain", help="append records until a limit or Ctrl-C")
    capture.add_argument("file", type=Path)
    source = capture.add_mutually_exclusive_group()
    source.add_argument("--pci", metavar="BDF", help="PCI address of the card")
    source.add_argument(
        "--jtag", metavar="SERIAL", nargs="?", const="", help="JTAG cable (default: $JTAG_SERIAL)"
    )
    source.add_argument("--mock", action="store_true", help="empty card model (default)")
    capture.add_argument("--count", type=int, help="maximum records to consume")
    capture.add_argument("--duration", type=float, help="stop after this many seconds")
    capture.add_argument(
        "--interval", type=float, default=0.01, help="seconds between polls (default: 0.01)"
    )
    export = commands.add_parser("convert", help="export CSV, Parquet or both")
    export.add_argument("file", type=Path)
    export.add_argument("--csv", type=Path)
    export.add_argument("--parquet", type=Path)
    show = commands.add_parser("show", help="count records by reason")
    show.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "drain":
            _capture(args)
        elif args.command == "convert":
            convert(args.file, args.csv, args.parquet)
        else:
            counts = Counter(record.reason.name for record in records(args.file))
            for name, count in counts.most_common():
                print(name, count)
    except (BusError, T2tError, OSError, ValueError) as exc:
        print(f"t2tlog: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
