"""The order session recovering from loss against the exchange daemon's kernel TCP: the card
model cabled through a TAP into the daemon's namespace, with chosen frames dropped by the cable
(sw.pktio.loss) or cut short on the line, on the wall clock.

Runs only with `SOUPBIN_NETNS=1` (it needs `sudo -n`). Each test has a namespace, TAP and control
socket of its own (tools.mock_titan.netns.running_exchange). The kernel resends a lost segment
after 200 ms at the earliest.
"""

from __future__ import annotations

import os
import time
from collections import Counter as Tally
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from sw.apps.t2tsession.session import HOST_TOKENS, OrderStatus, SessionState, token_text
from sw.apps.t2tsession.test_retransmit import ANSWERS, cut
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.pktio.cable import Cable, Direction
from sw.pktio.profile import Profile, apply_port_roles
from sw.pktio.tap import TapEnd
from tb.lib.t2t_retx import PLENTY, RetxScript, enter_order_of, lost_once
from tb.lib.test_t2t_orders import CYCLES_PER_US
from tools.mock_titan.lab import Lab
from tools.mock_titan.netns import (
    NETNS,
    SKIP_REASON,
    RunningExchange,
    running_exchange,
    sudo,
)

pytestmark = pytest.mark.skipif(not NETNS, reason=SKIP_REASON)

TIMEOUT = 5.0
STEP_S = 0.001


class TapLab:
    """What the order script uses of a lab, with the exchange behind a TAP and real time."""

    def __init__(self, fd: int) -> None:
        self.profile = Profile()
        self.card = MockNic(flows=2, t2t=True)
        self.nic = Nic(self.card)
        apply_port_roles(self.nic, self.profile)
        self.cable = Cable(self.card, 0, TapEnd(fd), time.time_ns)
        self._clocked = time.monotonic_ns()

    def pump(self) -> None:
        """Move what is on the cable; the card's clock follows the wall's."""
        cycles = (time.monotonic_ns() - self._clocked) * CYCLES_PER_US // 1000
        self.card.cycles += cycles
        self._clocked += cycles * 1000 // CYCLES_PER_US
        self.cable.pump()

    def now(self) -> float:
        self.pump()
        return time.monotonic()

    def step(self) -> None:
        time.sleep(STEP_S)
        self.pump()


class NetnsScript(RetxScript):
    """The same script, waiting by the clock. The daemon is another process, so what it took is
    known from its replies and its status, not from a record of the stream."""

    def __init__(self, lab: TapLab, exchange: RunningExchange) -> None:
        super().__init__(cast(Lab, lab))
        self.exchange = exchange

    def start(self) -> None:
        self.log_in()
        self.load(period=0, outstanding=PLENTY, credits=(PLENTY, PLENTY, 1))

    def wait(self, done: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + TIMEOUT
        while not done():
            if time.monotonic() > deadline:
                raise TimeoutError(what)
            self.step()

    def daemon(self) -> dict[str, Any]:
        control = self.exchange.control()
        try:
            status: dict[str, Any] = control.call("status")
            return status
        finally:
            control.close()

    def check(self, cuts: int = 0) -> None:
        """Every order answered once, and the daemon saw nothing twice or broken."""
        self.acknowledged()
        for session in self.sessions:
            answers = Tally(r.text("order_token") for r in session.replies if r.name in ANSWERS)
            sent = [t for t, o in session.orders.items() if o.status is not OrderStatus.UNSENT]
            assert answers == Tally(sent)
            assert session.state is SessionState.OPEN
        status = self.daemon()
        stats = status["stats"]
        assert (stats["duplicate_tokens"], stats["malformed"], stats["timeouts"]) == (0, 0, 0)
        assert [s["state"] for s in status["sessions"]] == ["open", "open"]
        assert self.lab.cable.stats.rx_crc_errors == cuts


@pytest.fixture
def script(tmp_path: Path) -> Iterator[NetnsScript]:
    # no bots: nothing trades with the orders, and no feed shares the port
    with running_exchange(tmp_path, "--bots-off", "MM", "TAKER", "NOISE", "SELLER") as exch:
        control = exch.control()
        try:
            fd = control.take_tap()
        finally:
            control.close()
        try:
            s = NetnsScript(TapLab(fd), exch)
            s.start()
            yield s
        finally:
            os.close(fd)


def resent_by_kernel(exch: RunningExchange) -> int:
    """TcpRetransSegs of the daemon's namespace."""
    snmp = sudo("ip", "netns", "exec", exch.ns, "cat", "/proc/net/snmp").stdout
    names, values = (line.split()[1:] for line in snmp.splitlines() if line.startswith("Tcp:"))
    return int(values[names.index("RetransSegs")])


def test_a_lost_fired_order_is_resent_from_the_ring(script: NetnsScript) -> None:
    session = script.sessions[0]
    drops = script.lose(lost_once(Direction.FROM_CARD, enter_order_of(token_text(2))))
    for _ in range(2):
        script.answered(session, script.fire_now(0))
    order = session.orders[token_text(2)]
    assert order.by_trigger and order.status is OrderStatus.LIVE
    assert session.client.card_retransmits >= 1 and len(drops.dropped) == 1
    script.check()


def test_a_lost_host_order_is_resent_from_the_ring(script: NetnsScript) -> None:
    session = script.sessions[0]
    token = token_text(session.token_base + HOST_TOKENS)
    drops = script.lose(lost_once(Direction.FROM_CARD, enter_order_of(token)))
    assert script.enter(0) == token
    script.answered(session, token)
    assert session.orders[token].status is OrderStatus.LIVE and len(drops.dropped) == 1
    assert session.client.card_retransmits >= 1 and session.client.cut_resends == 0
    script.check()


def test_a_lost_reply_is_resent_by_the_kernel_and_taken_once(script: NetnsScript) -> None:
    session = script.sessions[0]
    before = resent_by_kernel(script.exchange)
    drops = script.lose(lost_once(Direction.TO_CARD, token_text(1).encode()))
    script.answered(session, script.fire_now(0))
    assert len(drops.dropped) == 1
    assert resent_by_kernel(script.exchange) > before
    assert [r.name for r in session.replies] == ["order_accepted"]
    script.check()


def test_a_host_order_cut_on_the_line_is_sent_again_through_the_stamp(
    script: NetnsScript,
) -> None:
    session = script.sessions[0]
    token = token_text(session.token_base + HOST_TOKENS)
    cut(script, token)
    assert script.enter(0) == token
    script.answered(session, token)
    assert session.orders[token].status is OrderStatus.LIVE
    assert session.client.cut_resends == 1 and session.client.card_retransmits == 0
    assert script.lab.nic.counters(0).preemptions == 1
    script.check(cuts=1)


def test_a_loss_outstanding_at_the_take_back_is_resent_by_the_host(script: NetnsScript) -> None:
    session = script.sessions[0]
    client = session.client
    script.answered(session, script.fire_now(0))
    drops = script.lose(lost_once(Direction.FROM_CARD, enter_order_of(token_text(2))))
    lost = script.fire_now(0)
    session.take_back()
    assert not session.on_card and client.retransmits == 0 and session.next_token == 3
    script.answered(session, lost)
    assert len(drops.dropped) == 1
    assert client.retransmits >= 1 and client.card_retransmits == 0
    assert session.orders[lost].status is OrderStatus.LIVE
    session.hand_off(script.lab.nic.flows(), 0)
    script.answered(session, script.fire_now(0))
    script.check()
