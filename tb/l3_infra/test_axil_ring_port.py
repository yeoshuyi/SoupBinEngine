"""cocotb tests for axil_ring_port: wide RAM words through 32-bit AXI-Lite lanes."""

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge
from cocotbext.axi import AxiLiteBus, AxiLiteMaster

from tb.runner import run

WORDS = 16


async def _ram(dut: Any, mem: dict[int, int]) -> None:
    """A RAM with a registered read (two registers with RD_LATENCY 2), and the writes the port
    makes."""
    latency = int(dut.RD_LATENCY.value)
    word = 0  # the RAM's first register, ahead of its output register
    while True:
        await RisingEdge(dut.clk)
        if int(dut.ram_wr_en.value):
            mem[int(dut.ram_wr_addr.value)] = int(dut.ram_wr_data.value)
        older = word
        read = bool(int(dut.ram_rd_en.value))
        if read:
            word = mem.get(int(dut.ram_rd_addr.value), 0)
        if latency == 2 or read:
            await FallingEdge(dut.clk)
            dut.ram_rd_data.value = word if latency == 1 else older


@cocotb.test()
async def lanes_of_wide_words(dut: Any) -> None:
    rng = random.Random(12)
    width = int(dut.W.value)
    lanes = width // 32
    word_bytes = width // 8
    Clock(dut.clk, 10, unit="ns").start()
    dut.rst.value = 1
    dut.ram_rd_data.value = 0
    mem: dict[int, int] = {}
    master = AxiLiteMaster(AxiLiteBus.from_prefix(dut, "s_axil"), dut.clk, dut.rst)
    cocotb.start_soon(_ram(dut, mem))
    await ClockCycles(dut.clk, 3)
    dut.rst.value = 0
    await ClockCycles(dut.clk, 2)
    words = {k: rng.getrandbits(width) for k in range(WORDS)}
    for k, value in words.items():  # lanes in order, top lane last
        for lane in range(lanes):
            data = (value >> (32 * lane)) & 0xFFFFFFFF
            await master.write(k * word_bytes + 4 * lane, data.to_bytes(4, "little"))
    assert mem == words, "each word written whole when its top lane arrives"
    for k in rng.sample(range(WORDS), 8):
        for lane in range(lanes):
            got = int.from_bytes((await master.read(k * word_bytes + 4 * lane, 4)).data, "little")
            assert got == (words[k] >> (32 * lane)) & 0xFFFFFFFF, f"word {k} lane {lane}"
    # Byte strobes on a lower lane: only the strobed bytes of the collected lane change.
    if lanes > 1:
        value = rng.getrandbits(width)
        for lane in range(lanes - 1):
            await master.write(
                4 * lane, ((value >> (32 * lane)) & 0xFFFFFFFF).to_bytes(4, "little")
            )
        await master.write(0 + 1, b"\xab")  # byte 1 of lane 0 again
        top = (value >> (32 * (lanes - 1))) & 0xFFFFFFFF
        await master.write(4 * (lanes - 1), top.to_bytes(4, "little"))
        assert mem[0] == (value & ~(0xFF << 8)) | (0xAB << 8)
    # Past the RAM: SLVERR, nothing written.
    before = dict(mem)
    beyond = WORDS * word_bytes
    resp = await master.write(beyond + 4 * (lanes - 1), b"\x01\x02\x03\x04")
    assert int(resp.resp) == 2 and mem == before
    assert int((await master.read(beyond, 4)).resp) == 2


@pytest.mark.parametrize("width, latency", [(64, 1), (128, 1), (64, 2)])
def test_axil_ring_port(width: int, latency: int) -> None:
    params = {"W": width, "WORDS": WORDS, "AW": 9, "RD_LATENCY": latency}
    run("axil_ring_port", __file__, params, tag=f"w{width}l{latency}")
