"""Smoke test of the trading block's top, FEED_PORT 0 and 1, through the host bus alone, with a
cable between the cages.

The block answers in the NIC's register window with its identity, map version, sizes and feed
port. A host fire then puts one order on the order port's wire: it arrives on port 1, and scapy
reads it as the flow's next segment, stamped, with good checksums.
"""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles
from scapy.layers.inet import IP, TCP
from scapy.layers.l2 import Ether

from sw.hal.nic import Nic
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import (
    HEADER_BYTES,
    ROW_WORDS,
    CamEntry,
    Reason,
    T2t,
    Table,
    header_words,
    pack_bytes,
)
from tb.lib.feed_log import H_PORTS
from tb.lib.nic_bench import start_nic_core
from tb.runner import run
from tb.top.test_top_flow import CTR_OFF, DIGITS, frame, make_flow, soup, token, unbcd

BOOK, SLOT = 7, 3


@cocotb.test()
async def the_block_answers_and_a_host_fire_reaches_the_wire(dut: Any) -> None:
    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)
    feed_port, flows = int(dut.FEED_PORT.value), int(dut.FLOWS.value)
    flow = make_flow(0, random.Random(34))
    payload = soup(random.Random(1), b"O", bytes(DIGITS))
    template = frame(flow, payload, 0, 0, 0)  # the stamped fields zero

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait = resume(_wait)

    @bridge
    def host() -> list[bytes]:
        nic = Nic(bus)
        t2t = T2t(bus)
        assert t2t.regs.read("version") == BLOCK.register("version").reset
        assert (t2t.cam_entries, t2t.slots, t2t.flows, t2t.log_records) == (64, 64, flows, 128)
        assert t2t.feed_port == feed_port

        nic.flows().set_up(0, flow)
        nic.flows().give(0)
        t2t.write_row(Table.HEADERS, 0, header_words(template[:HEADER_BYTES], len(template)))
        tail = pack_bytes(template[HEADER_BYTES:], ROW_WORDS[Table.TEMPLATES])
        t2t.write_row(Table.TEMPLATES, SLOT, tail)
        t2t.write_row(Table.CAM, 0, CamEntry(BOOK, 0, SLOT).words())
        t2t.swap()
        t2t.regs.update("limits", bucket_burst=1, max_outstanding=1)
        t2t.regs.update("ctrl", arm_all=1)
        t2t.set_credit(0, 1)
        t2t.fire(0)

        got: list[bytes] = []
        for _ in range(20):
            got += [rx.data for rx in nic.receive(1) if not rx.bad]
            if got:
                break
            wait(50)
        assert [r.reason for r in t2t.read_log()] == [Reason.COMMITTED]
        # the frame left on the order port, and nothing else left either port
        assert [nic.regs.read("tx_frames", p) for p in (0, 1)] == [1, 0]
        return got

    got = await host()
    assert len(got) == 1
    pkt = Ether(got[0])
    ip, tcp = pkt[IP], pkt[TCP]
    assert (tcp.sport, tcp.dport) == (flow.local_port, flow.remote_port)
    assert (tcp.seq, tcp.ack, ip.id) == (flow.seq, flow.ack, flow.ip_id)
    sums = ip.chksum, tcp.chksum
    del ip.chksum, tcp.chksum
    again = Ether(bytes(pkt))
    assert (again[IP].chksum, again[TCP].chksum) == sums, "checksums"
    want = payload[:CTR_OFF] + token(unbcd(flow.ctr)) + payload[CTR_OFF + DIGITS :]
    assert bytes(tcp.payload) == want


def test_top_t2t_feed_port_0() -> None:
    run("top_t2t", __file__, {"FEED_PORT": 0})


def test_top_t2t_feed_port_1() -> None:
    run("top_t2t", __file__, {"FEED_PORT": 1})
