"""Measure feed triggers between the RX descrambler and the registered TX start block."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge
from cocotb.utils import get_sim_time

from sw.hal.t2t import LogRecord, Reason
from tb.lib.baser import BT_START_0, BT_START_4, SYNC_CTRL

CLK_PS = 6206

# In phase, the deciding block takes one RX cycle to write, one clk to cross,
# then one each to match, register go and register the start. Confirmed fire
# also registers the rule result. These depths exclude any lane shift or gap.
D_SPEC = 5
D_CONF = 6


@dataclass
class Frame:
    lane: int
    blocks: list[int] = field(default_factory=list)  # rx_clk edges in ps, excluding gearbox gaps
    sof: int = -1
    verdict: int = -1
    bad: bool = False


@dataclass
class Order:
    sof: int
    start_ps: int = -1
    last: int = -1
    committed: bool | None = None


class Probe:
    """Start on an idle link before the first frame. Only trig_go opens an order."""

    def __init__(self, dut: Any, rx_ps: int) -> None:
        self.rx_ps = rx_ps
        self.frames: list[Frame] = []
        self.orders: list[Order] = []
        self.budget_checked = 0  # speculative byte-80 triggers held to the 100 ns budget
        assert int(dut.SYNC_STAGES.value) == 1
        ports = dut.u_nic.g_port
        self.rx = ports[int(dut.FEED_PORT.value)].port_i.mac_i.rx_i
        cocotb.start_soon(self._receive())
        cocotb.start_soon(self._monitor(dut.u_t2t, ports[0].port_i.mac_i.tx_i.frame_i))

    async def _receive(self) -> None:
        rx = self.rx
        frame = None
        while True:
            await RisingEdge(rx.rx_clk)
            await ReadOnly()  # the gearbox has just loaded the combinational descrambler
            if not int(rx.gb_valid.value):
                continue
            if int(rx.dsc_header.value) == SYNC_CTRL:
                kind = int(rx.dsc_payload.value) & 0xFF
                if kind in (BT_START_0, BT_START_4):
                    frame = Frame(0 if kind == BT_START_0 else 4)
                    self.frames.append(frame)
                    continue
            if frame is not None:
                frame.blocks.append(int(get_sim_time("ps")))
                if int(rx.dsc_header.value) == SYNC_CTRL:  # include a partial final block
                    frame = None

    async def _monitor(self, core: Any, tx: Any) -> None:
        heads = verdicts = 0
        order = None
        while True:
            # Sample the combinational handshakes while stable, before the accepting edge.
            await FallingEdge(core.clk)
            now = int(core.now.value)
            if int(core.trig_early_valid.value) and not int(core.trig_early_blk.value):
                self.frames[heads].sof = now - 2  # itch_trig_rx dates block 0 this way
                heads += 1
            if int(core.trig_fcs_valid.value):
                frame = self.frames[verdicts]
                frame.verdict = now
                frame.bad = bool(core.trig_fcs_bad.value)
                verdicts += 1
            if int(core.trig_go.value):
                assert order is None
                order = Order(int(core.end_sof.value))
                self.orders.append(order)
            if order is None:
                continue
            if (
                int(core.hot_tx_tvalid.value)
                and int(core.hot_tx_tready.value)
                and int(core.hot_tx_tlast.value)
            ):
                order.last = now
            if int(core.commit.value) or int(core.poison.value):
                assert int(core.end_feed.value) and order.last >= 0
                order.committed = bool(core.commit.value)
                order = None
            elif int(core.hot_tx_started.value):
                assert int(tx.started.value) and int(tx.s_axis_tstart.value)
                assert order.start_ps == -1
                await RisingEdge(core.clk)  # TX scrambler registers the start block
                order.start_ps = int(get_sim_time("ps"))

    def check(
        self,
        frame: Frame,
        order: Order,
        record: LogRecord,
        last: int,
        *,
        type_at: int = 64,
        cut_cycles: int = 0,
    ) -> dict[str, float]:
        assert frame.sof == record.sof == order.sof
        assert order.start_ps >= 0
        index = (last + frame.lane) // 8
        deciding = frame.blocks[index]
        if frame.lane and type_at != 64:
            # The aligned type takes two registers after its second block.
            # Only the in-phase golden replay drives later messages.
            assert self.rx_ps == CLK_PS
            deciding = max(deciding, frame.blocks[type_at // 8 + 1] + 2 * CLK_PS)
        span = order.start_ps - frame.blocks[0]
        depth = order.start_ps - deciding
        # The deciding block's actual edge includes lane 4's four-byte shift and any
        # gearbox gaps. The FIFO pointer crosses on the first clk strictly after its
        # write. This half-open interval admits exactly one TX edge at any phase.
        fixed = (D_CONF if record.confirmed else D_SPEC) + cut_cycles
        phase = depth - self.rx_ps - (fixed - 2) * CLK_PS
        assert 0 < phase <= CLK_PS, (
            f"fixed depth: {depth} ps from block {index}, expected {fixed} cycles "
            f"in phase (rx_ps={self.rx_ps}, CDC phase={phase} ps)"
        )
        if not record.confirmed and last <= 80:
            # The quiet-line budget excludes the fixed cost of a verified MAC cut.
            quiet = span - cut_cycles * CLK_PS
            assert quiet <= 16 * CLK_PS and quiet < 100_000, f"speculative span {quiet} ps"
            self.budget_checked += 1
        assert order.committed == (record.reason == Reason.COMMITTED)
        if order.committed:
            assert 0 <= frame.verdict < order.last and not frame.bad, (
                f"commit at sof {record.sof}: verdict={frame.verdict} bad={frame.bad} "
                f"emitter last={order.last}"
            )
        return {
            "fabric": span / 1000,
            "fabric_cycles": span / CLK_PS,
            "depth_cycles": depth / CLK_PS,
            "deciding_byte": last,
            "deadline_slack": order.last - frame.verdict,
        }
