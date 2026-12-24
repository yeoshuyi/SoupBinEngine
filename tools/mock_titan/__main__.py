"""`python -m tools.mock_titan serve`: the exchange daemon on kernel sockets.

Run it inside the namespace that holds the exchange's interface (`scripts/exch_netns.sh`):

    sudo ip netns exec exch python -m tools.mock_titan serve --control /run/soupbin/exch.sock

It binds the profile's exchange address, listens on a session port per partition, sends the feed
to the profile's multicast group, runs the standard bots, and serves the control channel.
`--capture IFACE` records every frame on the interface for the console's capture panel; `--tap
NAME` hands the TAP device NAME (`exch_netns.sh up NAME --tap`) to the console that asks, which
cables the card model to it.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from types import FrameType

from sw.pktio.profile import Profile
from tools.mock_titan.bots import Players, standard_bots
from tools.mock_titan.control import ControlError, ControlServer
from tools.mock_titan.engine import InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange
from tools.mock_titan.kernel import KernelExchange
from tools.mock_titan.wire import WireCapture

SPECS = [InstrumentSpec(7, "SIMA", partition=0), InstrumentSpec(9, "SIMB", partition=1)]
ACCOUNTS = [Account("CARD01", "pw", 0), Account("CARD02", "pw", 1)]  # the console's defaults
MID = 1000


def _owner() -> tuple[int, int] | None:
    """The user who ran sudo, to own the control socket."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    return (int(uid), int(gid)) if uid and gid and os.geteuid() == 0 else None


def serve(args: argparse.Namespace) -> int:
    profile = Profile()
    bind = args.bind or profile.exchange_ip
    exchange = Exchange(SPECS, ACCOUNTS)
    kx = KernelExchange(exchange, profile, bind)
    kx.players = Players(exchange, standard_bots(SPECS, args.seed), kx.clock())
    for spec in SPECS:
        kx.players.set_mid(spec.order_book_id, MID)
    for name in args.bots_off:
        kx.players.bots[name].enabled = False
    # the socket is 0600: its directory only needs to let its owner through
    os.makedirs(os.path.dirname(os.path.abspath(args.control)), mode=0o755, exist_ok=True)
    capture = WireCapture(args.capture) if args.capture else None
    control = ControlServer(kx, args.control, _owner(), capture, args.tap)
    stopping = False

    def stop(signum: int, frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"exchange: {bind} ports {kx.ports}, feed to {kx.feed_to}, control {args.control}",
          flush=True)  # fmt: skip
    try:
        while not (stopping or control.stopped):
            kx.serve_once()
    finally:
        control.close()
        kx.close()
        if capture is not None:
            capture.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.mock_titan")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve", help="run the exchange on kernel sockets")
    s.add_argument("--control", required=True, help="the control channel's Unix socket path")
    s.add_argument("--bind", help="the exchange's address (default: the profile's)")
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--bots-off", nargs="*", default=[], choices=["MM", "TAKER", "NOISE", "SELLER"],
                   help="bots to start switched off")  # fmt: skip
    s.add_argument("--capture", metavar="IFACE", help="record the frames on this interface")
    s.add_argument("--tap", metavar="NAME", help="hand this TAP device to the console")
    args = parser.parse_args(argv)
    try:
        return serve(args)
    except (OSError, ControlError) as e:
        print(f"exchange: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
