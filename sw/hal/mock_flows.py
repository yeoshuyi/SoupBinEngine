"""The order port's flow table and stamper, as MockNic models them (docs/flow.md).

Exact about what the host can observe: the flow commands and their answers, the frames the
stamper sends (the stamped fields, the fixed checksums, the poisoned ones) and how flows advance.
Not about timing: a frame is stamped and finished at once, so a hand-over never waits.
"""

from __future__ import annotations

from dataclasses import dataclass

from sw.hal.flows import RETX_MAX, RETX_SLOT_BYTES, RETX_SLOTS, CtrFormat, Field, Op, RetxFrame

IP_ID_AT, SEQ_AT, ACK_AT, PAYLOAD_AT = 18, 38, 42, 54
IP_CSUM_AT, TCP_CSUM_AT, IP_START, TCP_START = 24, 50, 14, 34
KEY_AT = 26  # local IP, remote IP, local port, remote port: 12 bytes
WIDTHS = {
    Field.LOCAL_IP: 32, Field.REMOTE_IP: 32, Field.PORTS: 32, Field.SEQ: 32, Field.ACK: 32,
    Field.IP_ID: 16, Field.CTR: 64, Field.CTR_CFG: 48, Field.ENABLE: 1,
}  # fmt: skip


@dataclass
class MockFlow:
    enable: bool = False
    fpga: bool = False
    local_ip: int = 0
    remote_ip: int = 0
    ports: int = 0  # local << 16 | remote
    seq: int = 0
    ack: int = 0
    ip_id: int = 0
    ctr: int = 0  # BCD (decimal) or hex digits, or binary
    cfg: int = 0
    wrapped: bool = False

    @property
    def fmt(self) -> int:
        return self.cfg >> 46 & 3

    @property
    def width(self) -> int:
        return self.cfg >> 41 & 0x1F

    @property
    def offset(self) -> int:
        return self.cfg >> 25 & 0xFFFF

    def key(self) -> bytes:
        return (
            self.local_ip.to_bytes(4, "big")
            + self.remote_ip.to_bytes(4, "big")
            + self.ports.to_bytes(4, "big")
        )

    def ctr_bytes(self) -> bytes:
        """The counter as it goes on the wire: width bytes or digits, most significant first."""
        out = []
        for i in reversed(range(min(self.width, 16))):
            if self.fmt == CtrFormat.BIN:
                out.append(self.ctr >> (8 * i) & 0xFF if i < 8 else 0)
            else:
                d = self.ctr >> (4 * i) & 0xF
                out.append(0x30 + d if d < 10 else 0x41 + d - 10)
        return bytes(out)

    def step(self) -> None:
        v, carry = self.ctr, 1
        if self.fmt == CtrFormat.BIN:
            for i in range(min(8 * self.width, 64)):
                bit = v >> i & 1
                v = v & ~(1 << i) | ((bit ^ carry) << i)
                carry &= bit
        else:
            top = 9 if self.fmt == CtrFormat.DEC else 15
            for i in range(min(self.width, 16)):
                d = v >> (4 * i) & 0xF
                if carry:
                    v = v & ~(0xF << (4 * i)) | ((0 if d == top else (d + 1) & 0xF) << (4 * i))
                carry = carry and d == top
        self.ctr = v
        if carry:
            self.wrapped = True


def _fold(total: int) -> int:
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return total


def _fix(frame: bytearray, at: int, start: int, stamped: dict[int, int]) -> None:
    """Add the stamped bytes (whose old values were zero) into the checksum at `at`, which covers
    the frame from `start` on."""
    delta = sum(b << 8 if (o - start) % 2 == 0 else b for o, b in stamped.items() if o >= start)
    hc = int.from_bytes(frame[at : at + 2], "big")
    frame[at : at + 2] = (~_fold((~hc & 0xFFFF) + delta) & 0xFFFF).to_bytes(2, "big")


class RetxRing:
    """The retransmit ring as the card keeps it: RETX_SLOTS slots, the newest overwriting the
    oldest, frames over RETX_MAX bytes counted and not kept."""

    def __init__(self) -> None:
        self.data = bytearray(RETX_SLOTS * RETX_SLOT_BYTES)
        self.head = 0
        self.oversize = 0

    def record(self, flow: int, frame: bytes, hot: bool) -> None:
        if len(frame) > RETX_MAX:
            self.oversize = (self.oversize + 1) & 0xFFFFFFFF
            return
        at = self.head % RETX_SLOTS * RETX_SLOT_BYTES
        slot = RetxFrame(flow, hot, frame).header().to_bytes(8, "little") + frame
        self.data[at : at + RETX_SLOT_BYTES] = slot.ljust(RETX_SLOT_BYTES, b"\0")
        self.head = (self.head + 1) & 0xFFFFFFFF


class MockFlowTable:
    def __init__(self, count: int) -> None:
        self.flows = [MockFlow() for _ in range(count)]
        self.retx = RetxRing()

    def command(self, op: int, flow: int, field: int, value: int) -> tuple[bool, int]:
        """A flow_* register command: (refused, read value)."""
        f = self.flows[flow % len(self.flows)] if self.flows else MockFlow()
        if op == Op.WRITE:
            if f.fpga and field != Field.ACK:
                return True, 0
            if field not in WIDTHS:
                return True, 0
            value &= (1 << WIDTHS[Field(field)]) - 1
            name = {
                Field.LOCAL_IP: "local_ip", Field.REMOTE_IP: "remote_ip", Field.PORTS: "ports",
                Field.SEQ: "seq", Field.ACK: "ack", Field.IP_ID: "ip_id", Field.CTR: "ctr",
                Field.CTR_CFG: "cfg",
            }.get(Field(field))  # fmt: skip
            if name is not None:
                setattr(f, name, value)
                if field == Field.CTR:
                    f.wrapped = False
            else:
                f.enable = bool(value)
            return False, 0
        if op == Op.OWN:
            f.fpga = bool(value & 1)  # no frame is ever in progress here
            return False, 0
        if op == Op.READ:
            if field == Field.ENABLE:
                return False, int(f.enable) | int(f.fpga) << 1 | int(f.wrapped) << 3
            values: dict[int, int] = {
                Field.LOCAL_IP: f.local_ip, Field.REMOTE_IP: f.remote_ip, Field.PORTS: f.ports,
                Field.SEQ: f.seq, Field.ACK: f.ack, Field.IP_ID: f.ip_id, Field.CTR: f.ctr,
                Field.CTR_CFG: f.cfg,
            }  # fmt: skip
            return False, values.get(field, 0)  # fields 9..15 read 0, as on the card
        return False, 0

    def owned(self, flow: int) -> MockFlow | None:
        if not 0 <= flow < len(self.flows):
            return None
        f = self.flows[flow]
        return f if f.enable and f.fpga else None

    def inbound(self, frame: bytes) -> int | None:
        """The card-owned flow a received IPv4/TCP frame belongs to (peer to us), if any."""
        if len(frame) < PAYLOAD_AT or frame[12:14] != b"\x08\x00" or frame[23] != 6:
            return None
        key = frame[30:34] + frame[26:30] + frame[36:38] + frame[34:36]  # as the flow holds it
        for i, f in enumerate(self.flows):
            if f.enable and f.fpga and f.key() == key:
                return i
        return None

    def send(
        self, frame: bytes, stamp: bool, ctr: bool, flow: int, poison: bool, hot: bool = False
    ) -> tuple[bytes, bool]:
        """A frame through the stamper (a host frame, or the card's own if `hot`): the frame on
        the wire and whether it is poisoned. It advances its flow if it goes out whole."""
        f = self.owned(flow)
        if not stamp or f is None:
            return frame, poison
        out = bytearray(frame)
        stamped: dict[int, int] = {}
        values = (
            (IP_ID_AT, f.ip_id.to_bytes(2, "big")),
            (SEQ_AT, f.seq.to_bytes(4, "big")),
            (ACK_AT, f.ack.to_bytes(4, "big")),
        )
        # As the RTL does: bytes are written and checked only where the frame has them, but the
        # checksum change counts every stamped byte.
        for at, data in (*values, *(((PAYLOAD_AT + f.offset, f.ctr_bytes()),) if ctr else ())):
            for i, b in enumerate(data):
                stamped[at + i] = b
                if at + i < len(out):
                    out[at + i] = b

        def differs(at: int, want: bytes) -> bool:
            return any(at + i < len(frame) and frame[at + i] != b for i, b in enumerate(want))

        bad = (len(frame) > 14 and frame[14] != 0x45) or (len(frame) > 46 and frame[46] >> 4 != 5)
        bad = bad or differs(KEY_AT, f.key())
        type_en, type_off, type_val = f.cfg >> 24 & 1, f.cfg >> 8 & 0xFFFF, f.cfg & 0xFF
        if ctr and type_en:
            bad = bad or differs(PAYLOAD_AT + type_off, bytes([type_val]))
        if len(out) >= IP_CSUM_AT + 2:
            _fix(out, IP_CSUM_AT, IP_START, {o: b for o, b in stamped.items() if o < TCP_START})
        if len(out) >= TCP_CSUM_AT + 2:
            _fix(out, TCP_CSUM_AT, TCP_START, stamped)
        poisoned = poison or bad
        if not poisoned:
            self.commit(f, frame, ctr)
            self._keep(flow, bytes(out), hot)
        return bytes(out), poisoned

    def hot(self, flow: int, frame: bytes, ctr: bool, poison: bool) -> None:
        """A hot frame of the flow (pre-stamped by the hot path) that went out: it advances the
        flow unless poisoned."""
        f = self.owned(flow)
        if f is not None and not poison:
            self.commit(f, frame, ctr)
            self._keep(flow, frame, True)

    def _keep(self, flow: int, frame: bytes, hot: bool) -> None:
        if self._advance(frame):  # a pure ACK takes no sequence space: nothing to resend
            self.retx.record(flow, frame, hot)

    @staticmethod
    def _advance(frame: bytes) -> int:
        total_len = int.from_bytes(frame[16:18], "big")
        flags = frame[47] if len(frame) > 47 else 0
        return total_len - 40 + (flags >> 1 & 1) + (flags & 1)

    def commit(self, f: MockFlow, frame: bytes, ctr: bool) -> None:
        f.seq = (f.seq + self._advance(frame)) & 0xFFFFFFFF
        f.ip_id = (f.ip_id + 1) & 0xFFFF
        if ctr:
            f.step()
