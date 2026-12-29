"""The tick-to-trade block from the host: table layouts, reasons, log records and a driver.

The block (`csr/t2t.yaml`, docs/t2t.md) sits in its own 128 KB window of the card's address map.
Its tables are reached through one indirect port. Rows are lists of 32-bit words; byte strings
are packed four to a word, the first byte in the low bits, as the frame rings do.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum

from sw.hal.csr import CsrBlock, CsrBus
from sw.hal.nic import WINDOW_BYTES
from sw.hal.regmaps.t2t import BLOCK

T2T_BASE = 9 * WINDOW_BYTES  # after the register window and the eight ring windows
T2T_ID = 0x54325431  # "T2T1"
HEADER_BYTES = 48  # order frame bytes from the flow's header row; the template holds the rest
TEMPLATE_BYTES = 192
MAX_FRAME = HEADER_BYTES + TEMPLATE_BYTES
CREDIT_MAX = 255


DONE_MAX = 0xFF  # outstanding_cmd.done is 8 bits


class T2tError(RuntimeError):
    pass


class Table(IntEnum):
    CAM = 0
    RULES = 1
    TEMPLATES = 2
    HEADERS = 3
    LOG = 4


ROW_WORDS = {Table.CAM: 2, Table.RULES: 8, Table.TEMPLATES: 48, Table.HEADERS: 13, Table.LOG: 16}


class Reason(IntEnum):
    """Counter index, and the outcome a log record gives."""

    FIRED = 0  # a hot frame went out: committed or poisoned
    COMMITTED = 1
    POISON_RULE = 2  # speculative: a rule failed after the frame started
    POISON_FCS = 3  # the ingress frame's FCS was bad
    DEADLINE = 4  # the ingress FCS verdict would come too late
    BUSY = 5  # the flow's previous hot frame was still going out
    NO_CREDIT = 6
    KILL = 7
    DISARMED = 8  # arm_all clear
    RULE_MISS = 9  # confirmed: a rule failed, nothing went out
    NOT_OWNED = 10  # the card does not own the entry's flow
    BAD_TEMPLATE = 11  # no header row, or a frame not of its flow (the stamper poisons it)
    MOLD_DUPLICATE = 12  # a sequence number already seen: out of order, disarms all entries
    MOLD_GAP = 13  # messages went missing before this one: disarms all entries
    WATCHDOG = 14  # the host heartbeat stopped: disarms all entries, then stops triggers
    BUCKET = 15  # the flow's token bucket is empty
    OUTSTANDING = 16  # the flow has max_outstanding orders not yet reported done
    POISON_RATE = 17  # the poison limiter is empty
    DISARM_STATE = 18  # an Order Book State message for an armed book: disarms its entries
    DISARM_LINK = 19  # a port in disarm_ports lost block lock: disarms all entries
    DISARM_SESSION = 20  # RST, FIN or SoupBinTCP End of Session on an owned flow: its entries
    LOG_DROP = 21  # a log record found the ring full


ALL_ENTRIES = 0xFF  # a log record's entry for an event that disarms every entry
SEVERAL_ENTRIES = 0xFE  # ... for an event that disarms more than one, not all
KILL_KEY = 0xC1EA


# Message types the trigger taps: their bit in a rule's type mask, and where their fields lie
# (offsets in the message; None where the message has no such field).
@dataclass(frozen=True)
class Tap:
    bit: int
    order_book_id: int
    side: int
    quantity: int | None
    price: int | None


TAPS = {
    ord("A"): Tap(0, 13, 17, 22, 30),
    ord("E"): Tap(1, 13, 17, 18, None),
    ord("C"): Tap(2, 13, 17, 18, 52),
    ord("D"): Tap(3, 13, 17, None, None),
    ord("P"): Tap(4, 26, 17, 18, 30),
}
SIDE_BITS = {ord("B"): 0, ord("S"): 1}


def pack_bytes(data: bytes, words: int) -> list[int]:
    if len(data) > 4 * words:
        raise T2tError(f"{len(data)} bytes don't fit in {words} words")
    padded = data.ljust(4 * words, b"\x00")
    return [int.from_bytes(padded[i : i + 4], "little") for i in range(0, 4 * words, 4)]


def unpack_bytes(words: Sequence[int]) -> bytes:
    return b"".join(w.to_bytes(4, "little") for w in words)


def _s32(v: int) -> int:
    return v - (1 << 32) if v >> 31 else v


@dataclass(frozen=True)
class CamEntry:
    order_book_id: int
    flow: int
    slot: int  # template slot
    valid: bool = True

    def words(self) -> list[int]:
        return [self.order_book_id, int(self.valid) << 31 | (self.flow & 15) << 8 | self.slot & 63]

    @classmethod
    def from_words(cls, w: Sequence[int]) -> CamEntry:
        return cls(w[0], w[1] >> 8 & 15, w[1] & 63, bool(w[1] >> 31))


@dataclass(frozen=True)
class Rule:
    """What a tapped message must be for the entry's order to commit. A bound the message's type
    has no field for (no price in E or D, no quantity in D) passes. Prices compare as signed
    32-bit numbers, so ITCH's "no price" (0x80000000) is the lowest: any price_min above it
    rejects a message without a price."""

    type_mask: int = 0x1F
    side_mask: int = 0b11
    price_min: int = -(1 << 31)
    price_max: int = (1 << 31) - 1
    quantity_min: int = 0
    quantity_max: int = (1 << 64) - 1

    def words(self) -> list[int]:
        m32, m64 = 0xFFFFFFFF, (1 << 64) - 1
        return [
            (self.type_mask & 0x1F) | (self.side_mask & 3) << 8,
            self.price_min & m32,
            self.price_max & m32,
            self.quantity_min & m32,
            (self.quantity_min & m64) >> 32,
            self.quantity_max & m32,
            (self.quantity_max & m64) >> 32,
            0,
        ]

    @classmethod
    def from_words(cls, w: Sequence[int]) -> Rule:
        return cls(
            w[0] & 0x1F, w[0] >> 8 & 3, _s32(w[1]), _s32(w[2]), w[3] | w[4] << 32, w[5] | w[6] << 32
        )

    def passes(self, side: int, quantity: int | None, price: int | None) -> bool:
        bit = SIDE_BITS.get(side)
        if bit is None or not self.side_mask >> bit & 1:
            return False
        if quantity is not None and not self.quantity_min <= quantity <= self.quantity_max:
            return False
        return price is None or self.price_min <= price <= self.price_max


def header_words(frame_head: bytes, length: int) -> list[int]:
    """A flow's header row: the order frame's first 48 bytes and its length (without FCS)."""
    if len(frame_head) != HEADER_BYTES or not HEADER_BYTES < length <= MAX_FRAME:
        raise T2tError(f"a header row is {HEADER_BYTES} bytes and a length up to {MAX_FRAME}")
    return [*pack_bytes(frame_head, 12), length]


@dataclass(frozen=True)
class LogRecord:
    reason: Reason
    entry: int
    flow: int
    confirmed: bool
    msg_type: int
    order_book_id: int
    sequence: int  # the message's MoldUDP64 sequence number
    sof: int  # card cycle the ingress frame started
    fire: int  # cycles after sof: the fire cycle (the frame starts TX_START later)
    order_end: int  # cycles after sof: the hot frame's last beat
    verdict: int  # cycles after sof: the ingress FCS verdict
    price: int
    quantity: int
    tcp_seq: int  # the flow's SEQ for the order
    credit: int  # the entry's credits afterwards

    def words(self) -> list[int]:
        m32 = 0xFFFFFFFF
        return [
            self.reason | (self.entry & 0xFF) << 8 | (self.flow & 15) << 16
            | int(self.confirmed) << 20 | (self.msg_type & 0xFF) << 24,
            self.order_book_id,
            self.sequence & m32, self.sequence >> 32 & m32,
            self.sof & m32, self.sof >> 32 & m32,
            self.fire, self.order_end, self.verdict,
            self.price & m32,
            self.quantity & m32, self.quantity >> 32 & m32,
            self.tcp_seq, self.credit, 0, 0,
        ]  # fmt: skip

    @classmethod
    def from_words(cls, w: Sequence[int]) -> LogRecord:
        return cls(
            Reason(w[0] & 0xFF), w[0] >> 8 & 0xFF, w[0] >> 16 & 15, bool(w[0] >> 20 & 1),
            w[0] >> 24, w[1], w[2] | w[3] << 32, w[4] | w[5] << 32, w[6], w[7], w[8],
            _s32(w[9]), w[10] | w[11] << 32, w[12], w[13],
        )  # fmt: skip


def word(register: str, **fields: int) -> int:
    """A register word with the given fields set and the rest 0."""
    reg, out = BLOCK.register(register), 0
    for name, value in fields.items():
        out = reg.field(name).put(out, value)
    return out


def check_cam(entries: Sequence[CamEntry | None], type_masks: Sequence[int], rows: int) -> None:
    """Raise T2tError if the image does not fit `rows`, or if a later valid entry for a book
    takes a message type an earlier one takes: the card fires the first, so it never would."""
    if len(entries) > rows or len(type_masks) != len(entries):
        raise T2tError(f"the CAM has {rows} rows, each with a type mask")
    first: dict[tuple[int, int], int] = {}  # (book, type bit): the row that takes it
    for row, (e, types) in enumerate(zip(entries, type_masks, strict=True)):
        if e is None or not e.valid:
            continue
        for bit in range(types.bit_length()):
            if types >> bit & 1:
                earlier = first.setdefault((e.order_book_id, bit), row)
                if earlier != row:
                    raise T2tError(
                        f"Order Book ID {e.order_book_id}: rows {earlier} and {row}"
                        " take the same type"
                    )


class T2t:
    """The block over any CsrBus: the card over PCIe or JTAG, or MockNic(t2t=True)."""

    def __init__(self, bus: CsrBus) -> None:
        self.regs = CsrBlock(bus, BLOCK, base=T2T_BASE)
        if self.regs.read("id") != T2T_ID:
            raise T2tError("no tick-to-trade block in this design")
        self.cam_entries = self.regs.read_field("geometry", "cam_entries")
        self.slots = self.regs.read_field("geometry", "tpl_slots")
        self.flows = self.regs.read_field("geometry", "flows")
        self.log_records = self.regs.read_field("geometry", "log_records")
        self.feed_port = self.regs.read("feed_port")

    def rows(self, table: Table) -> int:
        return {
            Table.CAM: self.cam_entries, Table.RULES: self.cam_entries, Table.TEMPLATES: self.slots,
            Table.HEADERS: self.flows, Table.LOG: self.log_records,
        }[table]  # fmt: skip

    def write_row(self, table: Table, row: int, words: Sequence[int]) -> None:
        """Into the shadow bank; swap() makes it live."""
        if len(words) != ROW_WORDS[table] or table is Table.LOG:
            raise T2tError(f"table {table.name} takes {ROW_WORDS[table]} words a row")
        self._check_row(table, row)
        self._clear_range_error()  # the flag is sticky: only this row's writes may set it
        self.regs.write("tbl_addr", word("tbl_addr", row=row, table=table, autoinc=1))
        for w in words:
            self.regs.write("tbl_wdata", w)
        if self.regs.read_field("tbl_status", "range_error"):
            self._clear_range_error()
            raise T2tError(f"table {table.name} row {row}: the card refused the write")

    def write_cam(self, entries: Sequence[CamEntry | None], type_masks: Sequence[int]) -> None:
        """The whole CAM into the shadow bank: entries[i] in row i (None, or past the end, an
        empty row), its rule taking the message types in type_masks[i]. The card fires the first
        valid entry for a book whose rule takes the message's type, so a later entry for the same
        book that takes one of the same types could never fire on it: such an image is refused
        before any row is written."""
        check_cam(entries, type_masks, self.cam_entries)
        for row in range(self.cam_entries):
            e = entries[row] if row < len(entries) else None
            self.write_row(Table.CAM, row, e.words() if e else [0, 0])

    def _check_row(self, table: Table, row: int) -> None:
        if not 0 <= row < self.rows(table):
            raise T2tError(f"table {table.name} has {self.rows(table)} rows")

    def _clear_range_error(self) -> None:
        self.regs.write("tbl_status", word("tbl_status", range_error=1))

    def read_row(self, table: Table, row: int, active: bool = False) -> list[int]:
        self._check_row(table, row)
        out = []
        for i in range(ROW_WORDS[table]):
            at = word("tbl_addr", word=i, row=row, table=table, from_active=int(active))
            self.regs.write("tbl_addr", at)
            out.append(self.regs.read("tbl_rdata"))
        return out

    def swap(self) -> int:
        """Make the shadow bank active; returns the active bank."""
        self.regs.write("bank", word("bank", swap=1))
        return self.regs.read_field("bank", "active")

    def set_credit(self, entry: int, value: int) -> None:
        self.regs.write("credit_cmd", word("credit_cmd", entry=entry, value=value))

    def add_credit(self, entry: int, value: int) -> None:
        self.regs.write("credit_cmd", word("credit_cmd", entry=entry, value=value, add=1))

    def credit(self, entry: int) -> int:
        self.regs.write("credit_sel", entry)
        return self.regs.read("credit")

    def kill(self) -> None:
        self.regs.write("kill", word("kill", set=1))

    def unkill(self) -> None:
        self.regs.write("kill", word("kill", clear=1, key=KILL_KEY))

    @property
    def killed(self) -> bool:
        return bool(self.regs.read_field("kill", "killed"))

    def kick(self) -> None:
        """The host heartbeat: the watchdog starts again, and triggers resume if it expired."""
        self.regs.write("hb", word("hb", kick=1))

    @property
    def watchdog_expired(self) -> bool:
        return bool(self.regs.read_field("hb", "expired"))

    def fire(self, entry: int) -> None:
        """Send entry's order now, through the risk gates and BUSY, as a trigger with no feed
        message behind it. The outcome counts and logs as a trigger's does."""
        self.regs.write("fire", word("fire", entry=entry))

    def report_done(self, flow: int, orders: int) -> None:
        """Orders of a flow the exchange has finished with, so they no longer count as
        outstanding. More than the command's field holds goes in several writes."""
        while orders > 0:
            chunk = min(orders, DONE_MAX)
            self.regs.write("outstanding_cmd", word("outstanding_cmd", flow=flow, done=chunk))
            orders -= chunk

    def outstanding(self, flow: int) -> int:
        return self.regs.read("outstanding", index=flow)

    def bucket_level(self, flow: int) -> int:
        return self.regs.read("bucket_level", index=flow)

    def counters(self) -> dict[Reason, int]:
        return {r: self.regs.read("count", index=r) for r in Reason}

    def mold_next(self) -> int:
        return self.regs.read("mold_next_lo") | self.regs.read("mold_next_hi") << 32

    def read_log(self, limit: int | None = None) -> list[LogRecord]:
        """Consume up to limit records, oldest first. By default read all available records."""
        wrap = 2 * self.log_records
        head, tail = self.regs.read("log_head"), self.regs.read("log_tail")
        out: list[LogRecord] = []
        while tail != head and (limit is None or len(out) < limit):
            words = self.read_row(Table.LOG, tail % self.log_records)
            out.append(LogRecord.from_words(words))
            tail = (tail + 1) % wrap
        self.regs.write("log_tail", tail)
        return out
