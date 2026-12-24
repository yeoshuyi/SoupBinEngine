"""The host executor: the same image run on the host, for a card without the trigger RTL.

The card model's block (`MockT2t`) is fed the feed frames the host receives and decides as the
card would. Its orders go out through the order sessions on the host instead of the card's
stamper, so they are slower but trade the same rules. A poisoned order is never sent.
"""

from __future__ import annotations

import ipaddress
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sw.apps.t2tsession.session import OrderSession, SessionState
from sw.hal.csr import WordBus
from sw.hal.mock_t2t import TCP_PAYLOAD_AT, MockT2t
from sw.hal.t2t import T2T_BASE, T2t
from sw.proto import ouch

from .control import Controller

SOUPBIN_HEADER = 3  # length (2) and packet type (1)
MOLD_SEQUENCE_AT = 52  # Ethernet, IPv4 without options, UDP, then MoldUDP64's 10-byte session
TIMED = 4096  # sends remembered for the latency figures


@dataclass(frozen=True)
class Send:
    """When the block sent an order, on the host's clock: the feed packet that set it off
    (MoldUDP64 sequence of its first message), when the host took that packet from the card's
    ring, and when the order went to its session."""

    sequence: int
    received_ns: int
    sent_ns: int
    order_book_id: int


class _Window(WordBus):
    """The block's registers at T2T_BASE, as the driver addresses them on the card."""

    def __init__(self, block: MockT2t) -> None:
        self.block = block

    def read32(self, address: int) -> int:
        return self.block.read32(address - T2T_BASE)

    def write32(self, address: int, value: int) -> None:
        self.block.write32(address - T2T_BASE, value)


class HostExecutor:
    def __init__(
        self,
        sessions: Mapping[int, OrderSession],
        now: Callable[[], int],
        feed: tuple[str, int],
        wall: Callable[[], int] = time.time_ns,
    ) -> None:
        """`sessions` by flow number, as the rules name flows; `now` counts card cycles; `feed`
        is the feed's group and UDP port, the frames the card's match table would let through;
        `wall` is the clock the exchange stamps the wire with, in ns."""
        self.sessions = sessions
        self.now = now
        self._feed = ipaddress.IPv4Address(feed[0]).packed + feed[1].to_bytes(2, "big")
        flows = max(sessions, default=-1) + 1
        self.block = MockT2t(flows, self._owned, self._send, now, link=lambda: [True, True])
        self.controller = Controller(T2t(_Window(self.block)))
        self.sent = 0
        self.fired: set[str] = set()  # the tokens of the orders the block sent, not typed ones
        self.wall = wall
        self.sends: OrderedDict[str, Send] = OrderedDict()  # by token, the latest TIMED
        self._packet = (0, 0)  # the feed packet the block is deciding on: sequence, received

    def on_frame(self, frame: bytes) -> None:
        """A frame the host received; only the feed's go to the block."""
        if frame[30:34] + frame[36:38] == self._feed:  # IPv4 destination, UDP destination port
            sequence = int.from_bytes(frame[MOLD_SEQUENCE_AT : MOLD_SEQUENCE_AT + 8], "big")
            self._packet = (sequence, self.wall())
            self.block.on_frame(frame, self.now(), bad_fcs=False)

    def _owned(self, flow: int) -> bool:
        s = self.sessions.get(flow)
        return s is not None and s.state is SessionState.OPEN and not s.on_card

    def _send(self, flow: int, frame: bytes, poison: bool) -> tuple[bool, int]:
        if poison:
            return True, 0
        m = ouch.decode(frame[TCP_PAYLOAD_AT + SOUPBIN_HEADER :])
        order = self.sessions[flow].enter(
            m.number("order_book_id"),
            m.text("side"),
            m.number("quantity"),
            m.number("price"),
            m.number("time_in_force"),
        )
        self.fired.add(order.token)
        self.sent += 1
        sequence, received = self._packet
        self.sends[order.token] = Send(sequence, received, self.wall(), m.number("order_book_id"))
        while len(self.sends) > TIMED:
            self.sends.popitem(last=False)
        return False, 0
