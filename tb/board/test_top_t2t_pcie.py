"""Read the trading block through both masters at the XDMA stub's pins."""

from __future__ import annotations

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles
from cocotbext.axi import AxiBus, AxiLiteBus, AxiLiteMaster, AxiMaster, AxiResp

from sw.hal.t2t import T2T_BASE, T2T_ID
from tb.runner import BOARD_STUBS, run


@cocotb.test(timeout_time=10, timeout_unit="us")
async def block_id_over_bar_and_dma(dut: Any) -> None:
    xdma = dut.xdma_i
    gt = dut.gt_i.g_byp.ip_i
    Clock(dut.clk_100m_p, 10, unit="ns").start()
    Clock(xdma.axi_aclk, 4, unit="ns").start()
    Clock(gt.gtwiz_userclk_tx_usrclk2_out, 6206, unit="ps").start()
    xdma.axi_aresetn.value = 0
    bar = AxiLiteMaster(AxiLiteBus.from_prefix(xdma, "m_axil"), xdma.axi_aclk, dut.host_rst)
    dma = AxiMaster(AxiBus.from_prefix(xdma, "m_axi"), xdma.axi_aclk, dut.host_rst)
    await ClockCycles(dut.clk_100m_p, 2)
    assert dut.rst.value
    before = int(dut.div.value)
    await ClockCycles(dut.clk_100m_p, 20)
    assert not dut.rst.value
    assert int(dut.div.value) - before == 20
    gt.gtwiz_reset_tx_done_out.value = 1
    gt.gtwiz_buffbypass_tx_done_out.value = 1
    xdma.axi_aresetn.value = 1
    await ClockCycles(xdma.axi_aclk, 32)
    assert not dut.tx_rst.value
    word = await bar.read(T2T_BASE, 4)
    assert word.resp == AxiResp.OKAY
    assert int.from_bytes(word.data, "little") == T2T_ID

    # DMA always fetches a whole beat, including geometry and feed_port in lanes 2 and 3.
    beat = await dma.read(T2T_BASE, 32)
    assert beat.resp == AxiResp.OKAY
    assert beat.data[:4] == word.data
    assert (int.from_bytes(beat.data[8:12], "little") >> 16) & 0x1F == 16
    assert int.from_bytes(beat.data[12:16], "little") == 0


def test_top_t2t_pcie() -> None:
    run("top_t2t_pcie", __file__, extra_sources=list(BOARD_STUBS))
