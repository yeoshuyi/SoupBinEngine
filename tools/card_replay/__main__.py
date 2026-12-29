"""Compare a completed recording with the card model."""

import argparse
from pathlib import Path

from sw.hal.csr import BusError
from tools.card_replay.replay import replay


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", metavar="DIR", type=Path)
    parser.add_argument("--tolerance", type=int, default=0, help="timing tolerance in cycles")
    parser.add_argument("--offset", type=int, help="fixed sof minus ts_sof in cycles")
    args = parser.parse_args()
    try:
        result = replay(args.directory, tolerance=args.tolerance, offset=args.offset)
    except (OSError, ValueError, BusError) as exc:
        print(f"replay FAIL {exc}")
        return 1
    print(*result.lines(), sep="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
