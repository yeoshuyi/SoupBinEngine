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
from cocotb.triggers import ClockCycles, ReadOnly, RisingEdge, with_timeout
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
WINDOW = 0x120000  # the block's window in the card's address map
OKAY, SLVERR = 0, 2
ANSWER_US = 5  # far beyond one crossing and back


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


async def pulse_rst_after_take(dut: Any, write: bool, offset: int) -> None:
    """A one-cycle rst, `offset` cycles after the cycle in which the block takes the access."""
    block = dut.u_t2t
    channel = "aw" if write else "ar"
    valid = getattr(block, f"s_axil_{channel}valid")
    ready = getattr(block, f"s_axil_{channel}ready")
    while True:
        await RisingEdge(dut.clk)
        await ReadOnly()
        if int(valid.value) and int(ready.value):
            break
    for _ in range(1 + offset):
        await RisingEdge(dut.clk)
    dut.rst.value = 1
    await RisingEdge(dut.clk)
    dut.rst.value = 0


@cocotb.test()
@cocotb.parametrize(write=[False, True])
async def a_line_reset_leaves_the_window_answering(dut: Any, write: bool) -> None:
    """rst alone, with no host reset: every access still completes."""
    for name in H_PORTS:
        getattr(dut, name).value = 0
    master = (await start_nic_core(dut)).master
    ident = BLOCK.register("id")

    async def read_id() -> None:
        resp = await with_timeout(master.read(WINDOW + ident.offset, 4), ANSWER_US, "us")
        assert int(resp.resp) == OKAY
        assert int.from_bytes(resp.data, "little") == ident.field("value").reset

    # while idle
    await RisingEdge(dut.clk)
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    dut.rst.value = 0
    await read_id()

    for offset in range(5):
        pulse = cocotb.start_soon(pulse_rst_after_take(dut, write, offset))
        if write:
            access = master.write(WINDOW + BLOCK.register("ctrl").offset, bytes(4))
        else:
            access = master.read(WINDOW + ident.offset, 4)
        resp = await with_timeout(access, ANSWER_US, "us")
        await pulse
        # the block's answer shows two cycles after it takes an access, and a reset in either of
        # those two cycles cuts it
        assert int(resp.resp) == (SLVERR if offset < 2 else OKAY), f"offset {offset}"
        await read_id()


def test_top_t2t_feed_port_0() -> None:
    run("top_t2t", __file__, {"FEED_PORT": 0})


def test_top_t2t_feed_port_1() -> None:
    run("top_t2t", __file__, {"FEED_PORT": 1})
