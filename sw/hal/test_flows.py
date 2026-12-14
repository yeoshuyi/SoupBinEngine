"""Tests for sw.hal.flows against a register-level model of the flow command block (flow_host and
flow_table as the RTL tests check them)."""

from __future__ import annotations

import pytest

from sw.hal.csr import CsrBlock, WordBus
from sw.hal.flows import (
    CtrFormat,
    Field,
    Flow,
    FlowError,
    Flows,
    FlowTag,
    ctr_cfg,
)
from sw.hal.nic import FrameHeader
from sw.hal.regmaps.nic import BLOCK

MASK = {0: 32, 1: 32, 2: 32, 3: 32, 4: 32, 5: 16, 6: 64, 7: 48, 8: 1}


class FlowBus(WordBus):
    """The flow_* registers over a model table. A command takes `busy_reads` status reads to
    finish; a hand-over waits `pending_reads` reads of the flow's state (a frame in progress)."""

    def __init__(self, count: int = 4, busy_reads: int = 2, pending_reads: int = 0) -> None:
        self.regs: dict[int, int] = {}
        self.count = count
        self.busy_reads = busy_reads
        self.pending_reads = pending_reads
        self.fields = [[0] * 9 for _ in range(count)]
        self.fpga = [False] * count
        self.want: dict[int, bool] = {}
        self.pending = 0
        self.busy = 0
        self.refused = False
        self.rd = 0
        self.commands: list[tuple[int, int, int, int]] = []

    def _addr(self, name: str) -> int:
        return BLOCK.register(name).address()

    def read32(self, address: int) -> int:
        if address == self._addr("flow_status"):
            if self.busy:
                self.busy -= 1
            return int(bool(self.busy)) | int(self.refused) << 1 | self.count << 8
        if address == self._addr("flow_rd_lo"):
            return self.rd & 0xFFFFFFFF
        if address == self._addr("flow_rd_hi"):
            return self.rd >> 32
        return self.regs.get(address, 0)

    def write32(self, address: int, value: int) -> None:
        self.regs[address] = value
        if address == self._addr("flow_go") and not self.busy:
            self._execute()

    def _execute(self) -> None:
        cmd = self.regs[self._addr("flow_cmd")]
        op, flow, field = cmd & 3, cmd >> 4 & 15, cmd >> 8 & 15
        value = (
            self.regs[self._addr("flow_value_lo")] | self.regs[self._addr("flow_value_hi")] << 32
        )
        self.commands.append((op, flow, field, value))
        self.busy = self.busy_reads
        self.refused = False
        if op == 0:
            if self.fpga[flow] and field != Field.ACK:
                self.refused = True
            else:
                self.fields[flow][field] = value & ((1 << MASK[field]) - 1)
        elif op == 1:
            if bool(value & 1) != self.fpga[flow]:
                self.want[flow] = bool(value & 1)
                self.pending = self.pending_reads
        else:
            if self.want.get(flow) is not None and field == Field.ENABLE:
                if self.pending:
                    self.pending -= 1
                else:
                    self.fpga[flow] = self.want.pop(flow)
            self.rd = self.fields[flow][field]
            if field == Field.ENABLE:
                self.rd |= int(self.fpga[flow]) << 1 | int(flow in self.want) << 2


def flows(bus: FlowBus) -> Flows:
    return Flows(CsrBlock(bus, BLOCK))


FLOW = Flow(0x0A000001, 0x0A090001, 40000, 9000, 0x11223344, 0x55667788, 0x9ABC, 0x1234, 7)


def test_set_up_writes_every_field_and_enables() -> None:
    bus = FlowBus()
    table = flows(bus)
    assert table.count == 4
    table.set_up(2, FLOW)
    assert bus.fields[2] == [
        FLOW.local_ip, FLOW.remote_ip, 40000 << 16 | 9000, FLOW.seq, FLOW.ack, FLOW.ip_id,
        FLOW.ctr, 7, 1,
    ]  # fmt: skip
    assert table.read(2, Field.SEQ) == FLOW.seq
    assert table.state(2).enable and not table.state(2).fpga


def test_writes_are_refused_while_the_card_owns_the_flow_but_the_ack() -> None:
    bus = FlowBus()
    table = flows(bus)
    table.set_up(0, FLOW)
    table.give(0)
    assert bus.fpga[0]
    table.write(0, Field.ACK, 5)
    with pytest.raises(FlowError):
        table.write(0, Field.SEQ, 5)


def test_take_back_waits_for_the_frame_and_returns_the_state() -> None:
    bus = FlowBus(pending_reads=3)
    table = flows(bus)
    table.set_up(1, FLOW)
    table.give(1)
    bus.fields[1][Field.SEQ] = 0xDEAD  # the card sent frames meanwhile
    back = table.take_back(1)
    assert not bus.fpga[1] and back.seq == 0xDEAD and back.local_port == 40000
    assert back.ip_id == FLOW.ip_id and back.cfg == 7


def test_a_hand_over_that_never_ends_raises() -> None:
    bus = FlowBus(pending_reads=10**6)
    table = flows(bus)
    with pytest.raises(FlowError, match="never ended"):
        table.give(0)


def test_a_command_that_never_finishes_raises() -> None:
    with pytest.raises(FlowError, match="did not finish"):
        flows(FlowBus(busy_reads=10**6)).read(0, Field.SEQ)


def test_a_flow_beyond_the_table_is_refused_on_the_host() -> None:
    bus = FlowBus(count=2)
    with pytest.raises(IndexError):
        flows(bus).read(2, Field.SEQ)
    assert not bus.commands
    with pytest.raises(IndexError):
        flows(FlowBus(count=0)).read(0, Field.SEQ)


def test_values_cross_as_two_lanes() -> None:
    bus = FlowBus()
    flows(bus).write(3, Field.CTR, 0x0123456789ABCDEF)
    assert bus.commands[-1] == (0, 3, Field.CTR, 0x0123456789ABCDEF)


def test_ctr_cfg_layout() -> None:
    cfg = ctr_cfg(CtrFormat.DEC, 14, 4, 3, ord("O"))
    assert cfg >> 46 == 1 and cfg >> 41 & 31 == 14 and cfg >> 25 & 0xFFFF == 4
    assert cfg >> 24 & 1 and cfg >> 8 & 0xFFFF == 3 and cfg & 0xFF == ord("O")
    assert not ctr_cfg(CtrFormat.BIN, 8, 0) >> 24 & 1
    with pytest.raises(ValueError):
        ctr_cfg(CtrFormat.HEX, 17, 0)


def test_frame_header_carries_the_tag() -> None:
    tag = FlowTag(9, ctr=True)
    header = FrameHeader(100, stamp=True, flow=tag.flow, ctr=tag.ctr)
    assert header.pack() >> 20 & 0x3F == 0b11_1001
    assert FrameHeader.unpack(header.pack()) == header


def test_a_flow_number_beyond_the_header_is_refused() -> None:
    with pytest.raises(ValueError):
        FrameHeader(60, stamp=True, flow=16).pack()
