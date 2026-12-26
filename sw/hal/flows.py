"""The order port's flow table (port 0 of a NIC built with flows), through the flow_* registers.

The host sets a TCP flow up field by field, hands it to the card, and takes it back. While the card
owns a flow it stamps the IP ID, SEQ, ACK and, on frames that carry it, the app counter into the
flow's host frames (sent with a FlowTag) and advances them by every frame that reaches the wire
whole; the host may still write the ACK. Taking a flow back waits for its frame in progress, and
then its state is read back to carry on from.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from sw.hal.csr import CsrBlock

COMMAND_POLLS = 100
FLIP_POLLS = 1000

# The retransmit ring: every committed frame of a card-owned flow that takes sequence space, as
# it went on the wire (without its FCS), so the host can resend what the card sent. It is a
# history: the newest frame overwrites the oldest.
RETX_SLOTS = 128
RETX_SLOT_BYTES = 256  # 32 words of 8 bytes: a header word, then the frame
RETX_MAX = RETX_SLOT_BYTES - 8


@dataclass(frozen=True)
class RetxFrame:
    flow: int
    hot: bool  # sent by the card itself (its own order), not a host frame it stamped
    data: bytes

    def header(self) -> int:
        """The slot's first word: length, flow, and whether the card sent it."""
        return len(self.data) | (self.flow & 15) << 16 | int(self.hot) << 24

    @classmethod
    def from_slot(cls, slot: bytes) -> RetxFrame:
        word = int.from_bytes(slot[:8], "little")
        length = word & 0xFFFF
        return cls(word >> 16 & 15, bool(word >> 24 & 1), slot[8 : 8 + length])


class FlowError(RuntimeError):
    pass


class Op(IntEnum):
    WRITE = 0
    OWN = 1
    READ = 2


class Field(IntEnum):
    LOCAL_IP = 0
    REMOTE_IP = 1
    PORTS = 2  # local << 16 | remote
    SEQ = 3
    ACK = 4
    IP_ID = 5
    CTR = 6  # BCD digits for a decimal counter
    CTR_CFG = 7  # see ctr_cfg
    ENABLE = 8


class CtrFormat(IntEnum):
    BIN = 0
    DEC = 1
    HEX = 2


def ctr_cfg(
    fmt: CtrFormat, width: int, offset: int, type_off: int | None = None, type_val: int = 0
) -> int:
    """The counter layout: `width` bytes or digits at TCP payload `offset`, in frames whose payload
    byte `type_off` is `type_val` (any frame, with type_off None)."""
    if not 0 <= width <= 16:
        raise ValueError(f"counter width {width}")
    type_en = type_off is not None
    return (
        fmt << 46
        | width << 41
        | offset << 25
        | int(type_en) << 24
        | (type_off or 0) << 8
        | type_val
    )


@dataclass(frozen=True)
class FlowTag:
    """A host frame of a flow, to be stamped if the card owns the flow."""

    flow: int
    ctr: bool = False  # the frame carries the app counter (the host leaves it zero)


@dataclass(frozen=True)
class FlowState:
    enable: bool
    fpga: bool  # the card owns it
    pending: bool  # a hand-over waits for a frame in progress
    wrapped: bool  # the counter stepped past its last value


@dataclass(frozen=True)
class Flow:
    local_ip: int
    remote_ip: int
    local_port: int
    remote_port: int
    seq: int
    ack: int
    ip_id: int
    ctr: int = 0
    cfg: int = 0


class Flows:
    def __init__(self, regs: CsrBlock) -> None:
        self.regs = regs
        self.count = regs.read_field("flow_status", "flows")

    def _run(self, op: Op, flow: int, field: int = 0, value: int = 0) -> tuple[bool, int]:
        if not 0 <= flow < self.count:
            raise IndexError(f"flow {flow}: the table has {self.count}")
        self.regs.write("flow_cmd", op | flow << 4 | field << 8)
        self.regs.write("flow_value_lo", value & 0xFFFFFFFF)
        self.regs.write("flow_value_hi", value >> 32)
        self.regs.write("flow_go", 1)
        for _ in range(COMMAND_POLLS):
            status = self.regs.read("flow_status")
            if not status & 1:
                rd = self.regs.read("flow_rd_lo") | self.regs.read("flow_rd_hi") << 32
                return bool(status >> 1 & 1), rd
        raise FlowError("the flow command did not finish")

    def write(self, flow: int, field: Field, value: int) -> None:
        refused, _ = self._run(Op.WRITE, flow, field, value)
        if refused:
            raise FlowError(f"flow {flow}: {field.name} is the card's while it owns the flow")

    def read(self, flow: int, field: Field) -> int:
        return self._run(Op.READ, flow, field)[1]

    def state(self, flow: int) -> FlowState:
        bits = self.read(flow, Field.ENABLE)
        return FlowState(bool(bits & 1), bool(bits & 2), bool(bits & 4), bool(bits & 8))

    def set_up(self, index: int, flow: Flow) -> None:
        """Write a flow the host owns and enable it."""
        for field, value in (
            (Field.LOCAL_IP, flow.local_ip),
            (Field.REMOTE_IP, flow.remote_ip),
            (Field.PORTS, flow.local_port << 16 | flow.remote_port),
            (Field.SEQ, flow.seq),
            (Field.ACK, flow.ack),
            (Field.IP_ID, flow.ip_id),
            (Field.CTR, flow.ctr),
            (Field.CTR_CFG, flow.cfg),
            (Field.ENABLE, 1),
        ):
            self.write(index, field, value)

    def give(self, flow: int) -> None:
        """Hand the flow to the card, once its frame in progress (if any) ends."""
        self._flip(flow, True)

    def take_back(self, flow: int) -> Flow:
        """Take the flow back and return its state, to carry on from."""
        self._flip(flow, False)
        ports = self.read(flow, Field.PORTS)
        return Flow(
            local_ip=self.read(flow, Field.LOCAL_IP),
            remote_ip=self.read(flow, Field.REMOTE_IP),
            local_port=ports >> 16,
            remote_port=ports & 0xFFFF,
            seq=self.read(flow, Field.SEQ),
            ack=self.read(flow, Field.ACK),
            ip_id=self.read(flow, Field.IP_ID),
            ctr=self.read(flow, Field.CTR),
            cfg=self.read(flow, Field.CTR_CFG),
        )

    def _flip(self, flow: int, fpga: bool) -> None:
        self._run(Op.OWN, flow, 0, int(fpga))
        for _ in range(FLIP_POLLS):
            state = self.state(flow)
            if not state.pending:
                if state.fpga != fpga:
                    raise FlowError(f"flow {flow}: the hand-over did not take")
                return
        raise FlowError(f"flow {flow}: a frame in progress never ended")
