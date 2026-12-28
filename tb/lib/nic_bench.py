"""Shared pieces of the NIC testbenches: clocks and the frames sent through the cages."""

from __future__ import annotations

import random
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer
from cocotbext.axi import AxiLiteBus, AxiLiteMaster

from sw.hal.mock_nic import SYSMON_CODES
from sw.hal.sim import SimBus
from sw.pktio import pcap
from tb.lib.frames import mixed
from tb.lib.serdes import cable
from tools.synth_titan_feed.feed import Config, build, records


async def both_rx_clocks(dut: Any, rx_ps: int = 6206) -> None:
    """Both recovered clocks ([1:0]), at the line rate; Clock would toggle only bit 0."""
    while True:
        dut.rx_clk.value = 0b11
        await Timer(rx_ps // 2, unit="ps")
        dut.rx_clk.value = 0b00
        await Timer(rx_ps - rx_ps // 2, unit="ps")


DRP_LATENCY = 3


async def sysmon_drp(dut: Any, regs: dict[int, int]) -> None:
    """A SYSMONE4's DRP on host_clk: DRDY a few cycles after DEN, with DO on a read; a write
    stores DI. It starts with the mock card's readings (MockNic.drp)."""
    dut.drp_rdy.value = 0
    dut.drp_do.value = 0
    while True:
        await RisingEdge(dut.host_clk)
        if not int(dut.drp_en.value):
            continue
        addr = int(dut.drp_addr.value)
        if int(dut.drp_we.value):
            regs[addr] = int(dut.drp_di.value)
        await ClockCycles(dut.host_clk, DRP_LATENCY)
        await FallingEdge(dut.host_clk)
        dut.drp_do.value = regs.get(addr, 0)
        dut.drp_rdy.value = 1
        await FallingEdge(dut.host_clk)
        dut.drp_rdy.value = 0


def feed_and_mixed_frames(rng: random.Random) -> tuple[list[bytes], list[bytes]]:
    """About 20 synthetic market-data packets, read back from a pcap, and 20 frames of every kind
    (none below the Ethernet minimum)."""
    config = Config(seed=17, events=400)
    path = Path(f"build/sim/nic_feed_{rng.randrange(1 << 30)}.pcap")
    path.parent.mkdir(parents=True, exist_ok=True)
    pcap.write(path, records(build(config), config))
    feed = [r.frame for r in pcap.read(path)]
    path.unlink()
    other: list[bytes] = []
    while len(other) < 20:
        frame = mixed(rng)
        if len(frame) >= 60:
            other.append(frame)
    return feed, other


async def start_nic_core(
    dut: Any, *, rx_ps: int = 6206, rx_driver: Coroutine[Any, Any, None] | None = None
) -> SimBus:
    """Clocks, reset and SYSMON, returning once both cages have block lock. By default a cable
    connects the cages. A supplied driver owns both receive lanes instead."""
    Clock(dut.clk, 6206, unit="ps").start()
    cocotb.start_soon(both_rx_clocks(dut, rx_ps))
    Clock(dut.host_clk, 10, unit="ns").start()
    if hasattr(dut, "hot_tx_tvalid"):  # a top that drives the hot inputs itself has none
        for name in ("hot_tx_tvalid", "hot_tx_tstart", "hot_tx_tlast", "hot_tx_tuser"):
            getattr(dut, name).value = 0
    for name in (
        "serdes_rx_data",
        "qpll0_lock",
        "tx_done",
        "rx_done",
        "power_good",
        "mod_abs",
        "los",
        "tx_fault",
    ):
        getattr(dut, name).value = 0
    dut.rst.value = dut.host_rst.value = 1
    dut.rx_rst.value = 0b11
    master = AxiLiteMaster(AxiLiteBus.from_prefix(dut, "s_axil"), dut.host_clk, dut.host_rst)
    if rx_driver is None:
        rx_driver = cable(dut.clk, dut.serdes_tx_data, dut.serdes_rx_data, (13, 41))
    cocotb.start_soon(rx_driver)
    cocotb.start_soon(sysmon_drp(dut, dict(SYSMON_CODES)))
    await ClockCycles(dut.host_clk, 4)
    dut.rst.value = dut.host_rst.value = 0
    dut.rx_rst.value = 0
    for _ in range(4000):
        await RisingEdge(dut.clk)
        if int(dut.block_lock.value) == 0b11:
            return SimBus(master)
    raise AssertionError("no block lock")
