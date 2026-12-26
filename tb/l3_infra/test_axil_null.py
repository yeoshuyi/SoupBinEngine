"""cocotb tests for axil_null: every access is answered with DECERR, reads with zero."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge
from cocotbext.axi import AxiLiteBus, AxiLiteMaster

from tb.runner import run

AW = 20
DECERR = 3
INPUTS = ("awaddr", "awvalid", "wdata", "wstrb", "wvalid", "bready", "araddr", "arvalid", "rready")


async def _reset(dut: Any) -> None:
    Clock(dut.clk, 4, unit="ns").start()
    for name in INPUTS:
        getattr(dut, f"s_axil_{name}").value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 3)
    dut.rst.value = 0


def _pauses(rng: random.Random) -> Any:
    while True:
        yield rng.random() < 0.4


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def every_access_gets_decerr(dut: Any) -> None:
    await _reset(dut)
    master = AxiLiteMaster(AxiLiteBus.from_prefix(dut, "s_axil"), dut.clk, dut.rst)
    rng = random.Random(3)
    write_if, read_if = master.write_if, master.read_if
    for channel in (
        write_if.aw_channel,
        write_if.w_channel,
        write_if.b_channel,
        read_if.ar_channel,
        read_if.r_channel,
    ):
        channel.set_pause_generator(_pauses(random.Random(rng.random())))
    writes = [master.init_write(rng.randrange(0, 1 << AW, 4), rng.randbytes(4)) for _ in range(100)]
    reads = [master.init_read(rng.randrange(0, 1 << AW, 4), 4) for _ in range(100)]
    for write in writes:
        await write.wait()
        assert write.data.resp == DECERR
    for read in reads:
        await read.wait()
        assert read.data.resp == DECERR
        assert read.data.data == bytes(4)


async def _cycle(dut: Any) -> None:
    """Move to the next cycle, where inputs may be driven."""
    await RisingEdge(dut.clk)


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def answers_one_cycle_after_valid(dut: Any) -> None:
    await _reset(dut)
    dut.s_axil_bready.value = 1
    dut.s_axil_rready.value = 1
    for request, ready, response in (
        (("awvalid", "wvalid"), ("awready", "wready"), "bvalid"),
        (("arvalid",), ("arready",), "rvalid"),
    ):
        await _cycle(dut)
        for name in request:
            getattr(dut, f"s_axil_{name}").value = 1
        await ReadOnly()
        assert all(int(getattr(dut, f"s_axil_{name}").value) for name in ready)
        assert not int(getattr(dut, f"s_axil_{response}").value)
        await _cycle(dut)
        for name in request:
            getattr(dut, f"s_axil_{name}").value = 0
        await ReadOnly()
        assert int(getattr(dut, f"s_axil_{response}").value)
        await FallingEdge(dut.clk)


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def waiting_reads_and_writes_alternate(dut: Any) -> None:
    await _reset(dut)
    await _cycle(dut)
    for name in ("awvalid", "wvalid", "arvalid", "bready", "rready"):
        getattr(dut, f"s_axil_{name}").value = 1
    taken: list[str] = []
    while len(taken) < 6:
        await ReadOnly()
        write, read = int(dut.s_axil_awready.value), int(dut.s_axil_arready.value)
        assert not (write and read), "one transaction at a time"
        if write or read:
            taken.append("write" if write else "read")
        await _cycle(dut)
    assert taken == ["write", "read"] * 3


def test_axil_null() -> None:
    run("axil_null", __file__, {"AW": AW})
