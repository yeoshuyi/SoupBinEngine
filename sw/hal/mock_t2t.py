"""The tick-to-trade block as MockNic models it: the trigger half (docs/t2t.md).

Exact about what the host and the wire can observe: the registers and tables of `csr/t2t.yaml`,
which messages trigger, the hot frames (stamped as the card stamps them, committed or poisoned),
credits, counters and log records. Time is in card cycles, from constants that follow the
trigger path in docs/latency_budget.md; the trigger RTL's tests are to confirm them.

A frame the NIC's match table sends to the hot path on the feed port goes through `on_frame`:
1. MoldUDP64: messages already seen are skipped, a jump ahead is counted as a gap.
2. Each tapped message (A, E, C, D, P) whose Order Book ID is in the active CAM, and whose type
   the entry's rule takes, is a trigger. The lowest matching CAM entry wins.
3. The gates, in order: KILL, arm_all, credits, the flow owned by the card, (confirmed mode) the
   rules, the flow's previous hot frame still going out, the FCS deadline.
4. The hot frame is the flow's header row and the entry's template, stamped as the stamper
   stamps. It commits if the rules pass (speculative mode checks them as it sends) and the ingress
   FCS is good; a committed order advances the flow and takes a credit. Otherwise it is poisoned.
"""

from __future__ import annotations

from collections.abc import Callable

from sw.hal.csr import Access, BusError, Register
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import (
    CREDIT_MAX,
    HEADER_BYTES,
    ROW_WORDS,
    TAPS,
    CamEntry,
    LogRecord,
    Reason,
    Rule,
    Table,
    unpack_bytes,
)

BYTES_PER_CYCLE = 8
FIRE_DELAY = 3  # from the beat with the last needed byte to fire: FIFO write, synchroniser, match
TX_START = 1  # from fire to the preamble block in the transmitted word
PREAMBLE = 8
VERDICT_DELAY = 2  # from the ingress frame's last beat to its FCS verdict
FCS = 4
UDP_PAYLOAD_AT = 14 + 20 + 8  # IPv4 without options
MOLD_HEADER = 20
LOG_SIZE = 128
COUNTERS = 16
TABLE_ROWS = {Table.CAM: 64, Table.RULES: 64, Table.TEMPLATES: 64, Table.HEADERS: 16}


def beat(byte: int) -> int:
    """The cycle, counted from the frame's first beat, in which a byte of it passes."""
    return byte // BYTES_PER_CYCLE


class MockT2t:
    def __init__(
        self,
        flows: int,
        owned: Callable[[int], bool],
        send: Callable[[int, bytes, bool], tuple[bool, int]],
        feed_port: int = 0,
    ) -> None:
        """`owned(flow)` tells whether the card owns a flow. `send(flow, frame, poison)` puts a
        hot frame on the order port through the stamper; it returns whether the frame went out
        poisoned, and the SEQ it carried."""
        self.flows = flows
        self.feed_port = feed_port
        self._owned = owned
        self._send = send
        self._regs: dict[int, Register] = {
            r.address(i): r for r in BLOCK.registers for i in range(r.count)
        }
        self._stored = {a: r.reset for a, r in self._regs.items()}
        self.banks = [self._empty(), self._empty()]
        self.active = 0
        self.credits = [0] * TABLE_ROWS[Table.CAM]
        self.counts = [0] * COUNTERS
        self.log: list[list[int]] = [[0] * ROW_WORDS[Table.LOG] for _ in range(LOG_SIZE)]
        self.log_head = 0
        self.mold_next = 0  # 0: take the first sequence number seen
        self.busy_until = [-1] * flows  # card cycle of each flow's last hot frame's last beat

    @staticmethod
    def _empty() -> dict[Table, list[list[int]]]:
        return {t: [[0] * ROW_WORDS[t] for _ in range(n)] for t, n in TABLE_ROWS.items()}

    # Registers

    def _reg(self, name: str, index: int = 0) -> int:
        return self._stored[BLOCK.register(name).address(index)]

    def _field(self, name: str, field: str, index: int = 0) -> int:
        return BLOCK.register(name).field(field).get(self._reg(name, index))

    def read32(self, offset: int) -> int:
        reg = self._regs.get(offset)
        if reg is None:
            raise BusError(f"t2t offset {offset:#x}: SLVERR")
        index = (offset - reg.offset) // reg.stride if reg.count > 1 else 0
        if reg.name == "geometry":
            return reg.reset & ~0x1F0000 | self.flows << 16
        if reg.name == "feed_port":
            return self.feed_port
        if reg.name == "bank":
            return self.active << 8
        if reg.name == "tbl_rdata":
            return self._table_word(read=True)
        if reg.name == "credit":
            return self.credits[self._reg("credit_sel") % len(self.credits)]
        if reg.name == "log_head":
            return self.log_head
        if reg.name == "mold_next_lo":
            return self.mold_next & 0xFFFFFFFF
        if reg.name == "mold_next_hi":
            return self.mold_next >> 32
        if reg.name == "count":
            return self.counts[index]
        return self._stored[offset]

    def write32(self, offset: int, value: int) -> None:
        reg = self._regs.get(offset)
        if reg is None:
            raise BusError(f"t2t offset {offset:#x}: SLVERR")
        word = 0
        for f in reg.fields:
            if f.access is Access.RW:
                word = f.put(word, f.get(value))
            elif f.access is Access.CONST:
                word = f.put(word, f.reset)
        if any(f.access is Access.RW for f in reg.fields):
            self._stored[offset] = word
        if reg.name == "bank" and value & 1:
            self.active ^= 1
        elif reg.name == "tbl_wdata":
            self._table_word(read=False, value=value)
        elif reg.name == "credit_cmd":
            entry, amount, add = value & 0xFF, value >> 8 & 0xFF, value >> 16 & 1
            if entry < len(self.credits):
                total = self.credits[entry] + amount if add else amount
                self.credits[entry] = min(total, CREDIT_MAX)

    def _table_word(self, read: bool, value: int = 0) -> int:
        a = BLOCK.register("tbl_addr")
        addr = self._reg("tbl_addr")
        table_no, row, word = (
            a.field("table").get(addr),
            a.field("row").get(addr),
            a.field("word").get(addr),
        )
        if table_no == Table.LOG:
            if not read:
                return 0
            rows: list[list[int]] = self.log
        elif table_no in TABLE_ROWS:
            bank = self.active if read and a.field("from_active").get(addr) else self.active ^ 1
            rows = self.banks[bank][Table(table_no)]
        else:
            raise BusError(f"t2t table {table_no}: SLVERR")
        if row >= len(rows) or word >= len(rows[0]):
            raise BusError(f"t2t table {table_no} row {row} word {word}: SLVERR")
        if read:
            return rows[row][word]
        rows[row][word] = value
        if a.field("autoinc").get(addr):
            self._stored[a.address()] = a.field("word").put(addr, word + 1)
        return 0

    # The trigger

    def _count(self, reason: Reason) -> None:
        self.counts[reason] = (self.counts[reason] + 1) & 0xFFFFFFFF

    def _log(self, record: LogRecord) -> None:
        if (self.log_head - self._reg("log_tail")) % (2 * LOG_SIZE) < LOG_SIZE:
            self.log[self.log_head % LOG_SIZE] = record.words()
            self.log_head = (self.log_head + 1) % (2 * LOG_SIZE)

    def on_frame(self, frame: bytes, sof: int, bad_fcs: bool) -> None:
        """A feed frame from the hot path, which started on the line at card cycle `sof`."""
        if len(frame) < UDP_PAYLOAD_AT + MOLD_HEADER or frame[12:14] != b"\x08\x00":
            return
        if frame[14] != 0x45 or frame[23] != 17:
            return  # not IPv4 without options, or not UDP
        ingress_end = 14 + int.from_bytes(frame[16:18], "big") + FCS  # known early, from IPv4
        verdict = beat(ingress_end - 1) + VERDICT_DELAY
        sequence = int.from_bytes(frame[UDP_PAYLOAD_AT + 10 : UDP_PAYLOAD_AT + 18], "big")
        count = int.from_bytes(frame[UDP_PAYLOAD_AT + 18 : UDP_PAYLOAD_AT + 20], "big")
        at = UDP_PAYLOAD_AT + MOLD_HEADER
        for i in range(count):
            if at + 2 > len(frame):
                return
            size = int.from_bytes(frame[at : at + 2], "big")
            msg_at, at = at + 2, at + 2 + size
            if at > len(frame):
                return
            seq = sequence + i
            if self.mold_next and seq < self.mold_next:
                self._count(Reason.MOLD_DUPLICATE)
                continue
            if self.mold_next and seq > self.mold_next:
                self._count(Reason.MOLD_GAP)
            self.mold_next = seq + 1
            self._message(frame, msg_at, seq, sof, verdict, bad_fcs)
        if count == 0 and sequence > self.mold_next:  # a heartbeat says where the feed is
            if self.mold_next:
                self._count(Reason.MOLD_GAP)
            self.mold_next = sequence

    def _message(
        self, frame: bytes, at: int, seq: int, sof: int, verdict: int, bad_fcs: bool
    ) -> None:
        tap = TAPS.get(frame[at])
        if tap is None:
            return
        obid_end = at + tap.order_book_id + 4
        if obid_end > len(frame):
            return
        obid = int.from_bytes(frame[at + tap.order_book_id : obid_end], "big")
        bank = self.banks[self.active]
        for entry, words in enumerate(bank[Table.CAM]):
            cam = CamEntry.from_words(words)
            rule = Rule.from_words(bank[Table.RULES][entry])
            if cam.valid and cam.order_book_id == obid and rule.type_mask >> tap.bit & 1:
                break
        else:
            return
        side = frame[at + tap.side]
        quantity = price = None
        last = at + tap.side
        if tap.quantity is not None:
            quantity = int.from_bytes(frame[at + tap.quantity : at + tap.quantity + 8], "big")
            last = max(last, at + tap.quantity + 7)
        if tap.price is not None:
            price = int.from_bytes(frame[at + tap.price : at + tap.price + 4], "big", signed=True)
            last = max(last, at + tap.price + 3)
        confirmed = (
            bool(self._field("flow_mode", "confirmed", cam.flow)) if cam.flow < 16 else False
        )
        passes = rule.passes(side, quantity, price)
        fire = beat(last if confirmed else obid_end - 1) + FIRE_DELAY
        header = bank[Table.HEADERS][cam.flow] if cam.flow < self.flows else [0] * 13
        length = header[12]
        order_end = fire + TX_START + beat(PREAMBLE + length + FCS - 1)

        def outcome(reason: Reason, tcp_seq: int = 0) -> None:
            self._count(reason)
            self._log(
                LogRecord(
                    reason, entry, cam.flow, confirmed, frame[at], obid, seq, sof, fire,
                    order_end, verdict, price or 0, quantity or 0, tcp_seq, self.credits[entry],
                )
            )  # fmt: skip

        if self._field("ctrl", "kill"):
            return outcome(Reason.KILL)
        if not self._field("ctrl", "arm_all"):
            return outcome(Reason.DISARMED)
        if not self.credits[entry]:
            return outcome(Reason.NO_CREDIT)
        if cam.flow >= self.flows or not self._owned(cam.flow):
            return outcome(Reason.NOT_OWNED)
        if length <= HEADER_BYTES:  # the flow's header row was never written
            return outcome(Reason.BAD_TEMPLATE)
        if confirmed and not passes:
            return outcome(Reason.RULE_MISS)
        if sof + fire <= self.busy_until[cam.flow]:
            return outcome(Reason.BUSY)
        if verdict + self._field("ctrl", "deadline_margin") > order_end:
            return outcome(Reason.DEADLINE)
        template = unpack_bytes(bank[Table.TEMPLATES][cam.slot])
        order = unpack_bytes(header[:12]) + template[: length - HEADER_BYTES]
        poisoned, tcp_seq = self._send(cam.flow, order, not passes or bad_fcs)
        self._count(Reason.FIRED)
        self.busy_until[cam.flow] = sof + order_end
        if not poisoned:
            self.credits[entry] -= 1
            return outcome(Reason.COMMITTED, tcp_seq)
        if not passes:
            return outcome(Reason.POISON_RULE, tcp_seq)
        if bad_fcs:
            return outcome(Reason.POISON_FCS, tcp_seq)
        return outcome(Reason.BAD_TEMPLATE, tcp_seq)
