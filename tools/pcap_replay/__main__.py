"""Replay a pcap file out of an interface in a network namespace.

    python -m tools.pcap_replay FILE [--iface ens16f0] [--netns exch] [--topspeed | --pps N |
        --multiplier X] [--loop N] [--backend auto|tcpreplay|raw] [--dry-run]

With `--netns ''` it sends from the namespace it runs in. The raw backend reruns this module
inside the namespace as root, so a frame is sent there exactly as the file holds it.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from sw.pktio import pcap
from tools.mock_titan.netns import python_in_ns
from tools.pcap_replay.replay import (
    Pace,
    have_tcpreplay,
    looped,
    raw_socket,
    send_paced,
    tcpreplay_command,
)

DESCRIPTION = "Replay a pcap file out of an interface in a network namespace."


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tools.pcap_replay", description=DESCRIPTION)
    p.add_argument("file", type=Path)
    p.add_argument("--iface", default="ens16f0")
    p.add_argument("--netns", default="exch", help="'' to send from the current namespace")
    rate = p.add_mutually_exclusive_group()
    rate.add_argument("--topspeed", action="store_true")
    rate.add_argument("--pps", type=float)
    rate.add_argument("--multiplier", type=float, default=1.0)
    p.add_argument("--loop", type=int, default=1)
    p.add_argument("--backend", choices=("auto", "tcpreplay", "raw"), default="auto")
    p.add_argument("--dry-run", action="store_true", help="print the command, send nothing")
    return p


def raw_command(args: argparse.Namespace) -> list[str]:
    """This module again, inside the namespace, with the raw backend and no namespace."""
    rest = [str(args.file.resolve()), "--iface", args.iface, "--netns", "", "--backend", "raw"]
    if args.topspeed:
        rest.append("--topspeed")
    elif args.pps is not None:
        rest += ["--pps", f"{args.pps:g}"]
    else:
        rest += ["--multiplier", f"{args.multiplier:g}"]
    rest += ["--loop", str(args.loop)]
    return python_in_ns(args.netns, "-m", "tools.pcap_replay", *rest)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    pace = Pace(topspeed=args.topspeed, multiplier=args.multiplier, pps=args.pps)
    backend = args.backend
    if backend == "auto":
        backend = "tcpreplay" if have_tcpreplay() else "raw"
    if backend == "tcpreplay":
        cmd = tcpreplay_command(args.file, args.iface, pace, args.loop, args.netns or None)
    elif args.netns:
        cmd = raw_command(args)
    else:
        if args.dry_run:
            print(f"raw send of {args.file} on {args.iface}")
            return 0
        records = list(looped(list(pcap.read(args.file)), args.loop))
        with raw_socket(args.iface) as s:
            print(send_paced(records, s, pace).line())
        return 0
    if args.dry_run:
        print(" ".join(cmd))
        return 0
    try:
        return subprocess.run(cmd, check=False).returncode
    except FileNotFoundError:
        print(f"pcap_replay: {cmd[0]} is not installed (try --backend raw)", file=sys.stderr)
        return 127


if __name__ == "__main__":
    sys.exit(main())
