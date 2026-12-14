"""cocotb tests for flow_host on a flow_table (harness flow_host_table.sv).

From host_clk, random commands against a model: writes of every field (refused on an FPGA-owned
flow except F_ACK), reads of every field (F_ENABLE with the owner, pending and wrapped bits), and
owner flips. Some flips land while a frame of that flow is in progress (the test holds one open
in clk), so they must show pending until the frame ends, then take effect.
"""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer

from tb.runner import run

N = 4
OP_WRITE, OP_OWN, OP_READ = range(3)
F_LOCAL_IP, F_REMOTE_IP, F_PORTS, F_SEQ, F_ACK, F_IP_ID, F_CTR, F_CTR_CFG, F_ENABLE = range(9)
MASK = {0: 32, 1: 32, 2: 32, 3: 32, 4: 32, 5: 16, 6: 64, 7: 48, 8: 1}


async def command(dut: Any, op: int, flow: int, field: int, value: int) -> tuple[bool, int]:
    await FallingEdge(dut.host_clk)
    dut.host_op.value, dut.host_flow.value = op, flow
    dut.host_field.value, dut.host_value.value = field, value
    dut.host_go.value = 1
    await FallingEdge(dut.host_clk)
    dut.host_go.value = 0
    for _ in range(40):
        await RisingEdge(dut.host_clk)
        await Timer(1, unit="ps")
        if not int(dut.host_busy.value):
            return bool(int(dut.host_refused.value)), int(dut.host_rd_value.value)
    raise AssertionError("busy never fell")


@cocotb.test()
async def commands_match_the_model(dut: Any) -> None:
    rng = random.Random(33)
    Clock(dut.host_clk, 10000, unit="ps").start()
    Clock(dut.clk, 6206, unit="ps").start()
    dut.host_go.value = 0
    dut.frm_begin.value = dut.frm_end.value = dut.frm_flow.value = 0
    dut.host_rst.value = dut.rst.value = 1
    await ClockCycles(dut.host_clk, 4)
    dut.host_rst.value = dut.rst.value = 0
    fields = [[0] * 9 for _ in range(N)]
    fpga = [False] * N
    seen = {"refused": 0, "pending": 0, "reads": 0, "writes": 0, "flips": 0}
    for _ in range(800):
        flow = rng.randrange(N)
        roll = rng.random()
        if roll < 0.45:
            field = rng.randrange(9)
            value = rng.getrandbits(64)
            refused, _ = await command(dut, OP_WRITE, flow, field, value)
            expect = fpga[flow] and field != F_ACK
            assert refused == expect, (flow, field, fpga[flow])
            if not expect:
                fields[flow][field] = value & ((1 << MASK[field]) - 1)
            seen["refused" if expect else "writes"] += 1
        elif roll < 0.8:
            field = rng.randrange(9)
            refused, value = await command(dut, OP_READ, flow, field, 0)
            want = fields[flow][field]
            if field == F_ENABLE:
                want |= int(fpga[flow]) << 1
            assert not refused and value == want, (flow, field, hex(value), hex(want))
            seen["reads"] += 1
        else:
            to = rng.random() < 0.6
            hold = rng.random() < 0.3
            if hold:  # a frame of this flow is in progress: the flip waits for its end
                await FallingEdge(dut.clk)
                dut.frm_begin.value, dut.frm_flow.value = 1, flow
                await FallingEdge(dut.clk)
                dut.frm_begin.value = 0
            await command(dut, OP_OWN, flow, 0, int(to))
            if hold:
                _, status = await command(dut, OP_READ, flow, F_ENABLE, 0)
                # Asking for the owner it already has changes nothing, and waits for nothing.
                assert (status >> 2 & 1) == int(to != fpga[flow]), "a flip waits for the frame"
                assert (status >> 1 & 1) == int(fpga[flow]), "not flipped yet"
                seen["pending"] += to != fpga[flow]
                await FallingEdge(dut.clk)
                dut.frm_end.value = 1
                await FallingEdge(dut.clk)
                dut.frm_end.value = 0
            fpga[flow] = to
            _, status = await command(dut, OP_READ, flow, F_ENABLE, 0)
            assert status >> 1 & 3 == int(to), "flipped, nothing pending"
            seen["flips"] += 1
    assert int(dut.host_lost.value) == 0
    assert min(seen.values()) >= 20, seen


def test_flow_host() -> None:
    harness = Path(__file__).with_name("flow_host_table.sv")
    run("flow_host_table", __file__, extra_sources=[harness])
