"""cocotb tests for nic_core: a pcap round trip through the host rings over AXI-Lite, both cages.

A cable joins the cages: what port 0 sends arrives on port 1 and the other way round. The host sends
every frame of a pcap out of one cage and reads it back from the other cage's receive ring, byte for
byte. The windows past the rings answer DECERR, or with T2T = 1 the tick-to-trade window reaches the
block behind m_t2t_axil. The host side is the host software itself, `sw.hal.nic.Nic`, run in a
thread over the simulated AXI-Lite bus (`sw.hal.sim.SimBus`). The mock card in `sw.hal.mock_nic`
must answer the host as this RTL does.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from functools import partial
from typing import Any

import cocotb
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles
from cocotbext.axi import AxiLiteBus, AxiLiteRam

from sw.hal.csr import BusError, CsrBlock, CsrBus
from sw.hal.mock_nic import SYSMON_CODES, MockNic
from sw.hal.nic import HEADER_BYTES, SLOTS, SYSMON_BASE, Nic, Ring, RxFrame, Sysmon, window
from sw.hal.regmaps.nic import BLOCK
from sw.hal.sim import SimBus
from tb.lib.nic_bench import feed_and_mixed_frames, start_nic_core
from tb.runner import run


async def _start(dut: Any) -> SimBus:
    return await start_nic_core(dut)


WINDOW = 0x20000
T2T_WINDOW, SPARE_WINDOW = 9 * WINDOW, 10 * WINDOW
# Addresses that must answer with an error: an unmapped register, past a header ring, the windows
# that are not built, past the map.
ERROR_ADDRESSES = (
    0x3FC,
    window(0, Ring.RX_HEADER) + SLOTS * HEADER_BYTES,
    T2T_WINDOW,
    SPARE_WINDOW,
    SPARE_WINDOW + WINDOW - 4,
    11 * WINDOW,
)


def _answers(bus: CsrBus) -> list[int | str]:
    """What every register reads after reset (link status aside), and which probes fail."""
    out: list[int | str] = [
        bus.read32(r.address(i))
        for r in BLOCK.registers
        if r.name != "status"
        for i in range(r.count)
    ]
    out += [bus.read32(SYSMON_BASE + 4 * n) for n in (0x00, 0x01, 0x02, 0x06, 0x40, 0x100)]
    for address in ERROR_ADDRESSES:
        try:
            bus.read32(address)
            out.append(f"{address:#x} read")
        except BusError:
            out.append(f"{address:#x} error")
    return out


@cocotb.test()
async def registers_answer_as_the_mock_card_does(dut: Any) -> None:
    bus = await _start(dut)

    @bridge
    def host() -> list[int | str]:
        nic = Nic(bus)  # checks identity and version
        regs = CsrBlock(bus, BLOCK)
        regs.write("scratch", 0x12345678)
        assert regs.read("scratch") == 0x12345678
        assert nic.link().block_lock == (True, True), (
            "block lock on both cages, as the host sees it"
        )
        regs.write("scratch", 0)
        return _answers(bus)

    assert await host() == _answers(MockNic())


@cocotb.test()
async def pcap_round_trip_on_both_cages(dut: Any) -> None:
    bus = await _start(dut)
    feed, other = feed_and_mixed_frames(random.Random(17))
    to_send = {0: feed, 1: other}

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait = resume(_wait)

    @bridge
    def host() -> dict[int, list[RxFrame]]:
        nic = Nic(bus)
        got: dict[int, list[RxFrame]] = {0: [], 1: []}
        for p in (0, 1):
            for frame in to_send[p]:
                while not nic.send(p, [frame]):
                    got[1 - p] += nic.receive(1 - p)
                got[1 - p] += nic.receive(1 - p)
        for _ in range(50):
            wait(200)
            for p in (0, 1):
                got[p] += nic.receive(p)
            if all(len(got[1 - p]) == len(to_send[p]) for p in (0, 1)):
                break
        wait(100)  # the counters' snapshots cross
        for p in (0, 1):
            counters = nic.counters(p)
            assert counters.rx_drops == 0 and counters.tx_bad == 0
            traffic, other = nic.traffic(p), nic.traffic(1 - p)
            assert traffic is not None and other is not None
            sent = to_send[p]
            assert (traffic.tx_frames, traffic.tx_bytes) == (len(sent), sum(map(len, sent)))
            assert (other.rx_frames, other.rx_bytes) == (len(sent), sum(map(len, sent)))
            assert traffic.tx_fcs_errors == other.rx_fcs_errors == 0
        return got

    got = await host()
    for p in (0, 1):
        frames = got[1 - p]
        assert [f.data for f in frames] == to_send[p], f"port {p} to port {1 - p}, intact"
        assert all(not f.bad and f.port == 1 - p for f in frames), "good, right port"
        stamps = [f.ts_sof for f in frames]
        assert stamps == sorted(stamps), "start times rise"
    assert len(to_send[0]) > 10 and len(to_send[1]) > 10


def _is_subsequence(got: list[bytes], sent: list[bytes]) -> bool:
    it = iter(sent)
    return all(any(g == s for s in it) for g in got)


@cocotb.test()
async def a_host_reset_mid_traffic_leaves_nothing_queued(dut: Any) -> None:
    """A host reset alone (on PCIe, a hot reset) resets the rings on both sides together."""
    bus = await _start(dut)
    frames = [bytes([i]) * 200 for i in range(40)]

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait = resume(_wait)

    @bridge
    def queue() -> int:
        return Nic(bus).send(0, frames)

    assert await queue() == len(frames)
    await ClockCycles(dut.clk, 300)  # some frames are out, the rest still queued
    dut.host_rst.value = 1
    await ClockCycles(dut.host_clk, 3)
    dut.host_rst.value = 0

    @bridge
    def after() -> tuple[list[int], list[RxFrame]]:
        nic = Nic(bus)  # waits for the rings' reset
        wait(3000)
        indices = [nic.regs.read(r, 0) for r in ("tx_head", "tx_tail")]
        return [*indices, nic.counters(0).tx_bad], nic.receive(1)

    (head, tail, skipped), got = await after()
    assert (head, tail) == (0, 0), "nothing sent that was not queued after the reset"
    assert skipped == 0, "no empty slots walked through"
    assert len(got) <= 3, "only frames already on the wire arrive; the queued ones are dropped"
    assert all(f.bad or f.data in frames for f in got)


@cocotb.test()
async def a_line_reset_mid_traffic_keeps_the_rings(dut: Any) -> None:
    """A reset of the line side alone (the transceivers) keeps every index on both sides."""
    bus = await _start(dut)
    frames = [bytes([i]) * 300 for i in range(40)]
    nic: list[Nic] = []

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait = resume(_wait)

    @bridge
    def queue() -> int:
        nic.append(Nic(bus))
        return nic[0].send(0, frames)

    assert await queue() == len(frames)

    @bridge
    def drain(rounds: int) -> list[RxFrame]:
        got: list[RxFrame] = []
        for _ in range(rounds):
            wait(500)
            got += nic[0].receive(1)
        return got

    got = await drain(1)  # the host has taken the first frames when the line resets
    assert got, "frames arrived before the reset"
    dut.rst.value = 1
    await ClockCycles(dut.clk, 5)
    dut.rst.value = 0
    got += await drain(60)

    @bridge
    def tx_tail() -> int:
        return nic[0].regs.read("tx_tail", 0)

    tail = await tx_tail()
    good = [f.data for f in got if not f.bad]
    assert tail == len(frames), "every queued frame went out once the line was back"
    assert _is_subsequence(good, frames) and len(set(good)) == len(good), "none sent twice"
    assert len(good) >= len(frames) - 3, "at most the frames on the wire at the reset are lost"


@cocotb.test()
async def sysmon_reads_through_the_drp_window(dut: Any) -> None:
    bus = await _start(dut)

    @bridge
    def host() -> tuple[Sysmon | None, int, int]:
        nic = Nic(bus)
        bus.write32(SYSMON_BASE + 4 * 0x40, 0x12345)  # configuration register 0; 16 bits wide
        return nic.sysmon(), bus.read32(SYSMON_BASE + 4 * 0x40), bus.read32(SYSMON_BASE + 0x400)

    sysmon, config, repeat = await host()
    assert sysmon is not None
    assert round(sysmon.temperature_c, 1) == 45.0
    assert (round(sysmon.vccint_v, 2), round(sysmon.vccaux_v, 2)) == (0.85, 1.80)
    assert round(sysmon.vccbram_v, 2) == 0.85
    assert config == 0x2345, "a DRP write lands, 16 bits of it"
    assert repeat == SYSMON_CODES[0x00], "the DRP repeats every 1 KB"


def _refused(access: Callable[[], object]) -> bool:
    try:
        access()
    except BusError:
        return True
    return False


@cocotb.test()
async def windows_not_built_refuse_writes(dut: Any) -> None:
    bus = await _start(dut)

    @bridge
    def host() -> list[bool]:
        return [
            _refused(partial(bus.write32, address, 0x5A5A5A5A))
            for address in (T2T_WINDOW, SPARE_WINDOW)
        ]

    assert await host() == [True, True]


@cocotb.test()
async def t2t_window_reaches_the_exported_port(dut: Any) -> None:
    ram = AxiLiteRam(
        AxiLiteBus.from_prefix(dut, "m_t2t_axil"), dut.host_clk, dut.host_rst, size=WINDOW
    )
    bus = await _start(dut)

    @bridge
    def host() -> tuple[list[int], list[bool]]:
        bus.write32(T2T_WINDOW + 0x40, 0x11223344)
        bus.write32(T2T_WINDOW + WINDOW - 4, 0x55667788)
        read = [bus.read32(T2T_WINDOW + at) for at in (0x40, WINDOW - 4)]
        spare = [
            _refused(lambda: bus.read32(SPARE_WINDOW + 0x40)),
            _refused(lambda: bus.write32(SPARE_WINDOW + 0x40, 0)),
        ]
        return read, spare

    read, spare = await host()
    assert read == [0x11223344, 0x55667788]
    assert ram.read_dword(0x40) == 0x11223344, "the port sees the offset into the window"
    assert ram.read_dword(WINDOW - 4) == 0x55667788
    assert spare == [True, True]


def test_nic_core() -> None:
    run("nic_core", __file__, test_filter="^(?!.*exported_port)")


def test_nic_core_t2t() -> None:
    run("nic_core", __file__, {"T2T": 1}, test_filter="exported_port")
