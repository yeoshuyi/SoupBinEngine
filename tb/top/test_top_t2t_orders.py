"""The host-fired order scenario of tb/lib/t2t_orders.py against the RTL: top_t2t with two flows,
a cable between its cages, the exchange behind port 1's host rings, everything driven over the
host bus. It must see what the card model sees in the same scenario (tb/lib/test_t2t_orders.py):
both runs are made here, from the same TCP initial sequence numbers, and compared whole. A host
fire's record has no cycle in it: sof is cleared by the scenario, fire is 0 and order_end comes
from the frame's length.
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
from tb.lib.t2t_orders import Observed, exchange, run
from tb.lib.test_t2t_orders import model_run
from tb.runner import run as simulate
from tools.mock_titan.lab import Lab

SEED = 26  # the TCP clients draw their initial sequence numbers from `random`


@cocotb.test()
async def the_card_sees_what_the_model_sees(dut: Any) -> None:
    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)

    @bridge
    def host() -> Observed:
        nic = Nic(bus)
        lab = Lab(exchange(), nic=nic, cable=lambda s, now, sinks: PortCable(nic, 1, s, now, sinks))
        random.seed(SEED)
        return run(lab)

    random.seed(SEED)
    want = model_run()
    got = await host()
    for f in fields(Observed):  # one at a time, for a readable failure
        assert getattr(got, f.name) == getattr(want, f.name), f.name


def test_top_t2t_orders() -> None:
    simulate("top_t2t", __file__, {"FLOWS": 2})
