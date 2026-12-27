"""The host-fired order scenario against the NIC model, its ports cabled: the reference run that
the RTL run in tb/top/test_top_t2t_orders.py must equal."""

from __future__ import annotations

from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.hal.t2t import Reason
from sw.pktio.port_cable import PortCable
from tb.lib.t2t_orders import Observed, exchange, run
from tools.mock_titan.lab import Lab

CYCLES_PER_US = 161  # 161.13 MHz, near enough for timers that do not run in this test


def model_lab() -> Lab:
    """The lab on the NIC model, its ports cabled and the exchange behind port 1."""
    card = MockNic(flows=2, t2t=True)
    card.cable = {0: 1, 1: 0}
    nic = Nic(card)
    lab = Lab(exchange(), nic=nic, cable=lambda s, now, sinks: PortCable(nic, 1, s, now, sinks))

    run_card_clock(lab, card)
    return lab


def run_card_clock(lab: Lab, card: MockNic) -> None:
    """The card's clock runs with the lab's, as a real card's does."""

    def clock(_: int) -> None:
        card.cycles += lab.step_ns * CYCLES_PER_US // 1000

    lab.before_step.append(clock)


def model_run() -> Observed:
    return run(model_lab())


def test_each_risk_gate_stops_a_host_fire_and_the_rest_trade() -> None:
    seen = model_run()
    assert seen.outcomes == [
        Reason.COMMITTED, Reason.COMMITTED, Reason.OUTSTANDING, Reason.COMMITTED,
        Reason.NO_CREDIT, Reason.BUCKET, Reason.COMMITTED, Reason.BAD_TEMPLATE,
        Reason.POISON_RATE, Reason.KILL, Reason.DISARMED, Reason.NO_CREDIT,
    ]  # fmt: skip
    assert [r.reason for r in seen.records].count(Reason.DISARM_SESSION) == 1
    assert seen.credits == [1, 0, 0] and seen.outstanding == [0, 1] and seen.buckets[0] == 0
    assert not seen.killed and not seen.poison_limited


def test_the_exchange_takes_every_committed_order_once() -> None:
    seen = model_run()
    assert len(seen.card_frames) == 4 and seen.poisoned == 1 and seen.breaches == 0
    assert {a: sorted(t) for a, t in seen.tokens.items()} == {  # unique per account
        "CARD01": ["00000000000001", "00000000000002", "00000000000003"],
        "CARD02": ["00000000000001"],
    }
    assert [f.data for f in seen.retx if f.hot] == seen.card_frames, "the ring kept them all"
    assert seen.filed == [sorted(seen.tokens[a]) for a in ("CARD01", "CARD02")], "the card's"
    assert [f.flow for f in seen.retx if not f.hot] == [0, 0, 0], "the host's three cancels"
    assert [ctr for _, _, ctr in seen.flows] == [4, 2], "each flow's next token"
    assert seen.bad_frames == 0
