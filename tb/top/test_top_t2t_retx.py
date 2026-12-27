"""The loss recovery scenario of tb/lib/t2t_retx.py against the RTL: top_t2t with two flows, a
cable between its cages that drops chosen frames, the exchange behind port 1's host rings,
everything driven over the host bus. Its losses are a fired order, one of four fired back to back,
a host order and the exchange's answer to a fired order, recovered through the card's stamper, its
retransmit ring and the driver.

It must see what the card model sees in the same scenario, and the two are compared whole. The
scenario leaves out of what it returns whatever depends on the card's speed: heartbeats, the
number of resends, and the frames' headers, whose SEQ and IP ID move with each heartbeat.

Host frames cut short on the line by a hot frame are not covered here. A cut needs the fire to
land in the few cycles the host's frame is on the line, which nothing on the host bus can arrange
reliably, so those cases run only against the model (sw/apps/t2tsession/test_retransmit.py). The
run checks that no frame was cut, so that it stays a test of loss alone.
"""

from __future__ import annotations

import random
from dataclasses import fields
from typing import Any

import cocotb
from cocotb.task import bridge

from sw.hal.nic import Nic
from sw.pktio.port_cable import PortCable
from tb.lib.feed_log import H_PORTS
from tb.lib.nic_bench import start_nic_core
from tb.lib.t2t_orders import exchange
from tb.lib.t2t_retx import RetxObserved, run
from tb.lib.test_t2t_orders import model_lab
from tb.runner import run as simulate
from tools.mock_titan.lab import Lab

SEED = 26  # of the TCP clients' initial sequence numbers: a failing run repeats


@cocotb.test()
async def the_card_recovers_what_the_model_recovers(dut: Any) -> None:
    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)

    @bridge
    def host() -> tuple[RetxObserved, int, int]:
        nic = Nic(bus)
        lab = Lab(exchange(), nic=nic, cable=lambda s, now, sinks: PortCable(nic, 1, s, now, sinks))
        random.seed(SEED)
        seen = run(lab)
        return seen, nic.counters(0).preemptions, lab.cable.stats.rx_crc_errors

    random.seed(SEED)
    want = run(model_lab())
    got, preemptions, bad_fcs = await host()
    for f in fields(RetxObserved):  # one at a time, for a readable failure
        assert getattr(got, f.name) == getattr(want, f.name), f.name
    assert preemptions == bad_fcs == 0


def test_top_t2t_retx() -> None:
    simulate("top_t2t", __file__, {"FLOWS": 2}, tag="retx")  # apart from the orders test's build
