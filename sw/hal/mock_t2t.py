"""The tick-to-trade block as MockNic models it (docs/t2t.md).

Exact about what the host and the wire can observe: the registers and tables of `csr/t2t.yaml`,
which messages trigger, the hot frames (stamped as the card stamps them, committed or poisoned),
credits, the risk gate, auto-disarm, counters and log records. Time is in card cycles: the NIC
model's clock (`MockNic.cycles`), with trigger-path constants that follow docs/latency_budget.md;
the trigger RTL's tests are to confirm them. Timers (the watchdog, link loss, token buckets) are
brought up to date whenever the host or a frame touches the block, each event stamped with the
cycle it happened in.

A frame the NIC's match table sends to the hot path on the feed port goes through `on_frame`:
1. MoldUDP64: a sequence number already seen, or a jump ahead, disarms every entry.
2. An Order Book State (`O`) message disarms the entries armed on its book.
3. Each tapped message (A, E, C, D, P) whose Order Book ID is in the active CAM, and whose type
   the entry's rule takes, is a trigger. The lowest matching CAM entry wins.
4. The risk gate stops it at the first that applies, in the order of GATES.
5. The hot frame is the flow's header row and the entry's template, stamped as the stamper
   stamps. It commits if the rules pass (speculative mode checks them as it sends) and the ingress
   FCS is good; a committed order advances the flow, takes a credit and counts as outstanding.
   Otherwise it is poisoned, which takes a poison token.

Frames received on the order port go through `on_order_rx`: RST, FIN or a SoupBinTCP End of
Session (`Z`) on a card-owned flow disarms that flow's entries.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from sw.hal.csr import Access, BusError, Register
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import (
    ALL_ENTRIES,
    CREDIT_MAX,
    HEADER_BYTES,
    KILL_KEY,
    MAX_FRAME,
    ROW_WORDS,
    SEVERAL_ENTRIES,
    TAPS,
    CamEntry,
    LogRecord,
    Reason,
    Rule,
    Table,
    unpack_bytes,
)

BYTES_PER_CYCLE = 8
# from the beat with the Order Book ID's last byte to a speculative fire: FIFO write, synchroniser,
# CAM match and registered go. Host fire records still date the decision itself.
GO_DELAY = 1
FIRE_DELAY = 3 + GO_DELAY
# from the beat with the last rule byte to a confirmed fire: one more, for the rules' compare
CONFIRMED_DELAY = 4 + GO_DELAY
TX_START = 1  # from fire to the preamble block in the transmitted word
PORT_REPORT = 2  # from the emitter's last beat to the order port's report that the MAC took it
PREAMBLE = 8
# from the ingress frame's last beat to the first cycle a registered poison can use its FCS
# verdict: the clock crossing, the deframer's register, the check's two and the poison's own, over
# both start lanes
VERDICT_DELAY = 7
SWAP_ARM = 6  # cycles from the bank write strobe until all tables hold the swap
FCS = 4
UDP_PAYLOAD_AT = 14 + 20 + 8  # IPv4 without options
TCP_AT = 14 + 20  # the TCP header, after an IPv4 header without options
TCP_PAYLOAD_AT = TCP_AT + 20  # in the card's own frames, which carry no TCP options
MOLD_HEADER = 20
LOG_SIZE = 128
COUNTERS = 32
CAM_WORD1_BITS = 0x80000F3F  # what a CAM entry keeps of word 1: valid, flow and slot
TABLE_ROWS = {Table.CAM: 64, Table.RULES: 64, Table.TEMPLATES: 64}
ORDER_BOOK_STATE, STATE_OBID_AT = ord("O"), 5
RST, FIN = 0x04, 0x01
END_OF_SESSION = ord("Z")
MAX_FLOWS = 16

# The risk gate's order: the contract for the RTL's risk_gate. Global stops first, then the
# entry's arming, the flow, the rate limits, the rules, and the line's timing last.
GATES = (
    Reason.KILL,
    Reason.WATCHDOG,
    Reason.DISARMED,
    Reason.NO_CREDIT,
    Reason.NOT_OWNED,
    Reason.BAD_TEMPLATE,
    Reason.OUTSTANDING,
    Reason.BUCKET,
    Reason.POISON_RATE,
    Reason.RULE_MISS,
    Reason.BUSY,
    Reason.DEADLINE,
)


def beat(byte: int) -> int:
    """The cycle, counted from the frame's first beat, in which a byte of it passes."""
    return byte // BYTES_PER_CYCLE


def order_end(fire: int, length: int) -> int:
    """The cycle of an order's last beat, on the same count as fire. A header row's length above
    MAX_FRAME counts as MAX_FRAME, the frame a whole template slot fills."""
    return fire + TX_START + beat(PREAMBLE + min(length, MAX_FRAME) + FCS - 1)


def poison_at(fire: int, length: int) -> int:
    """The cycle of the emitter's last beat for an order fired at `fire`: it starts in fire's cycle,
    and its last beat is the latest that can still poison the frame."""
    return fire + beat(min(length, MAX_FRAME) + BYTES_PER_CYCLE - 1) - 1


def hot_tx_end(fire: int, length: int, host: bool) -> int:
    """The cycle in which the card learns how an order fired at `fire` ended: the order port
    reports the emitter's last beat taken two cycles after it, on a quiet line with no gearbox
    pause. Both starts are registered. A feed record dates the start, a host record the
    decision one cycle earlier."""
    return poison_at(fire, length) + int(host) + PORT_REPORT


def busy_end(fire: int, length: int, host: bool) -> int:
    """The last cycle that is BUSY after an order fired at `fire`. The commit or poison lands at
    hot_tx_end (E), and the risk gate, which answers from registers, shows it from E + 2. A decision
    in E + 1 would still see the credit and the outstanding count from before it."""
    return hot_tx_end(fire, length, host) + 1


@dataclass(frozen=True)
class FeedMessage:
    seq: int  # MoldUDP64 sequence number
    at: int  # frame offset of the message's type byte
    end: int  # frame offset just past its last byte


@dataclass(frozen=True)
class FeedPacket:
    sequence: int
    count: int
    messages: tuple[FeedMessage, ...]  # those that fit in the frame, in order


def feed_packet(frame: bytes) -> FeedPacket | None:
    """The MoldUDP64 packet in a feed frame as the card reads it: IPv4 without options, UDP, not a
    fragment (a feed packet is never one). None for any other frame. A message that runs past the
    frame ends the list."""
    if len(frame) < UDP_PAYLOAD_AT + MOLD_HEADER or frame[12:14] != b"\x08\x00":
        return None
    fragment = int.from_bytes(frame[20:22], "big") & 0x3FFF  # more fragments, or an offset
    if frame[14] != 0x45 or frame[23] != 17 or fragment:
        return None
    sequence = int.from_bytes(frame[UDP_PAYLOAD_AT + 10 : UDP_PAYLOAD_AT + 18], "big")
    count = int.from_bytes(frame[UDP_PAYLOAD_AT + 18 : UDP_PAYLOAD_AT + 20], "big")
    messages: list[FeedMessage] = []
    at = UDP_PAYLOAD_AT + MOLD_HEADER
    for i in range(count):
        if at + 2 > len(frame):
            break
        size = int.from_bytes(frame[at : at + 2], "big")
        if at + 2 + size > len(frame):
            break
        messages.append(FeedMessage(sequence + i, at + 2, at + 2 + size))
        at += 2 + size
    return FeedPacket(sequence, count, tuple(messages))


def tap_fields(frame: bytes, at: int) -> tuple[int, int, int | None, int | None] | None:
    """The trigger's fields of the message at `at` (Order Book ID, side, quantity, price; None where
    its type has none), with `frame` cut at the message's end. None if its type is not tapped or it
    is too short for its type's fields."""
    tap = TAPS.get(frame[at])
    if tap is None:
        return None
    reads = [(tap.order_book_id, 4), (tap.side, 1)]
    reads += [(o, n) for o, n in ((tap.quantity, 8), (tap.price, 4)) if o is not None]
    if max(at + o + n for o, n in reads) > len(frame):
        return None
    obid = int.from_bytes(frame[at + tap.order_book_id : at + tap.order_book_id + 4], "big")
    quantity = price = None
    if tap.quantity is not None:
        quantity = int.from_bytes(frame[at + tap.quantity : at + tap.quantity + 8], "big")
    if tap.price is not None:
        price = int.from_bytes(frame[at + tap.price : at + tap.price + 4], "big", signed=True)
    return obid, frame[at + tap.side], quantity, price


@dataclass
class Bucket:
    """A token bucket: one token every `period` cycles, up to `burst`; period 0 is no limit.
    Each wait for a token keeps the period it started with, as the card's down-counter does: a
    new period counts from the next token, or at once while the bucket is full."""

    level: int = -1  # full on first use
    stamp: int = 0  # when the wait under way started
    wait: int = 0  # the period it started with

    def refill(self, now: int, period: int, burst: int) -> int:
        if self.level < 0 or period == 0:
            self.level, self.stamp, self.wait = burst, now, period
            return self.level
        self.level = min(self.level, burst)  # a lower burst drops tokens at once
        if self.level < burst and self.wait == 0:  # the period was off: a token is due at once
            self.level, self.stamp, self.wait = self.level + 1, now, period
        while self.level < burst and now - self.stamp >= self.wait:
            self.level += 1
            self.stamp += self.wait
            self.wait = period
        if self.level == burst:  # events come stamped in order, but not every look is later
            self.stamp, self.wait = max(self.stamp, now), period
        return self.level

    def take(self, period: int) -> None:
        if period and self.level > 0:
            self.level -= 1


@dataclass(frozen=True)
class Order:
    """What a trigger knows of the message behind an order; a host fire has none (feed False)."""

    confirmed: bool = False
    passes: bool = True
    verdict: int = 0  # cycles after sof
    bad_fcs: bool = False
    msg_type: int = 0
    obid: int = 0
    sequence: int = 0
    sof: int = 0
    price: int = 0
    quantity: int = 0
    feed: bool = True
    valid: bool = True  # the CAM row


class MockT2t:
    def __init__(
        self,
        flows: int,
        owned: Callable[[int], bool],
        send: Callable[[int, bytes, bool], tuple[bool, int]],
        now: Callable[[], int],
        link: Callable[[], list[bool]],
        feed_port: int = 0,
        *,
        extra_delay: Callable[[int, int], int] | None = None,
    ) -> None:
        """`owned(flow)` tells whether the card owns a flow. `send(flow, frame, poison)` puts a
        hot frame on the order port through the stamper; it returns whether the frame went out
        poisoned, and the SEQ it carried. `now()` is the card's cycle count, `link()` each
        port's block lock. Tests can delay a feed decision by extra_delay(type offset,
        deciding byte), both byte positions relative to the frame."""
        self.flows = flows
        self.feed_port = feed_port
        self.extra_delay = extra_delay
        # A bus strobe may land between two messages in the same feed packet.
        self.after_message: Callable[[FeedMessage], None] | None = None
        # A placed frame can see RX gaps after the length-based deadline prediction.
        self.verdict_delay = 0
        self._owned = owned
        self._send = send
        self._now = now
        self._link = link
        self._regs: dict[int, Register] = {
            r.address(i): r for r in BLOCK.registers for i in range(r.count)
        }
        self._stored = {a: r.reset for a, r in self._regs.items()}
        self.banks = [self._empty(), self._empty()]
        self.active = 0
        self.swap_ready: int | None = None
        self.credits = [0] * TABLE_ROWS[Table.CAM]
        self.counts = [0] * COUNTERS
        self.log: list[list[int]] = [[0] * ROW_WORDS[Table.LOG] for _ in range(LOG_SIZE)]
        self.log_head = 0
        self.sends = 0  # hot frames sent so far
        # Sees every record as it is written, even one the full ring drops, with the number of the
        # hot frame it is the outcome of (0 the first sent; None if nothing was sent).
        self.observer: Callable[[LogRecord, int | None], None] | None = None
        self.mold_next = 0  # 0: take the first sequence number seen
        self.busy_until = -1  # the last card cycle that is BUSY for the last hot frame
        self.decisions: set[int] = set()  # card cycles in which the feed trigger decides
        self.cursor = 0  # the table port's cursor, laid out as tbl_addr
        self.range_error = False
        self.killed = False
        self.last_kick = now()
        self.expired = False
        self.locked = list(link())
        self.buckets = [Bucket() for _ in range(MAX_FLOWS)]
        self.last_take: tuple[int, int] | None = None  # flow and decision cycle
        self.poisons = Bucket()
        self.poison_limited = False
        self.outstanding = [0] * MAX_FLOWS
        # Effects due when the order port reports a hot frame's last beat taken (a commit, a
        # poison), by cycle: the card knows how an order ended only then.
        self.pending: list[tuple[int, Callable[[], None]]] = []

    def _empty(self) -> dict[Table, list[list[int]]]:
        rows = {**TABLE_ROWS, Table.HEADERS: self.flows}  # one header row per flow
        return {t: [[0] * ROW_WORDS[t] for _ in range(n)] for t, n in rows.items()}

    # Registers

    def _reg(self, name: str, index: int = 0) -> int:
        return self._stored[BLOCK.register(name).address(index)]

    def _field(self, name: str, field: str, index: int = 0) -> int:
        return BLOCK.register(name).field(field).get(self._reg(name, index))

    def read32(self, offset: int) -> int:
        reg = self._regs.get(offset)
        if reg is None:
            raise BusError(f"t2t offset {offset:#x}: SLVERR")
        now = self._now()
        self._catch_up(now)
        index = (offset - reg.offset) // reg.stride if reg.count > 1 else 0
        live: dict[str, Callable[[], int]] = {
            "geometry": lambda: reg.reset & ~0x1F0000 | self.flows << 16,
            "feed_port": lambda: self.feed_port,
            "bank": lambda: self.active << 8,
            "tbl_rdata": lambda: self._table_word(read=True),
            "tbl_cursor": lambda: self.cursor,
            "tbl_status": lambda: int(self.range_error),
            "credit": lambda: self.credits[self._reg("credit_sel") % len(self.credits)],
            "log_head": lambda: self.log_head,
            "mold_next_lo": lambda: self.mold_next & 0xFFFFFFFF,
            "mold_next_hi": lambda: self.mold_next >> 32,
            "count": lambda: self.counts[index],
            "kill": lambda: int(self.killed) << 8,
            "hb": lambda: int(self.expired) << 8,
            "risk_status": lambda: int(self.poison_limited),
            "outstanding": lambda: self.outstanding[index],
            # a flow not built has no bucket: it reads full, as on the card
            "bucket_level": lambda: (
                self.buckets[index].refill(
                    now, self._reg("bucket_period"), self._field("limits", "bucket_burst")
                )
                if index < self.flows
                else self._field("limits", "bucket_burst")
            ),
        }
        return live[reg.name]() if reg.name in live else self._stored[offset]

    def advance_swap(self, now: int, *, feed_open: bool) -> None:
        """Apply a posted swap at the end of the first free cycle once all tables are ready.

        A cycle-driven caller supplies the feed window (early block 6 through tlast + 3)
        and holds later host accesses until completion. Any earlier host go precedes arming.
        """
        if self.swap_ready is not None and now >= self.swap_ready and not feed_open:
            self.active ^= 1
            self.swap_ready = None

    def write32(self, offset: int, value: int, *, wait_for_swap: bool = True) -> None:
        """Blocking bus access, or a strobe followed by advance_swap for a clocked caller."""
        reg = self._regs.get(offset)
        if reg is None:
            raise BusError(f"t2t offset {offset:#x}: SLVERR")
        now = self._now()
        if reg.name == "fire":  # it looks at the cycle before, so it must not catch up first
            self.fire(value & 0x3F)
            return
        self._catch_up(now)
        word = 0
        for f in reg.fields:
            if f.access is Access.RW:
                word = f.put(word, f.get(value))
            elif f.access is Access.CONST:
                word = f.put(word, f.reset)
        if any(f.access is Access.RW for f in reg.fields):
            self._stored[offset] = word
        if reg.name == "bank" and value & 1:
            self.swap_ready = now + SWAP_ARM
            if wait_for_swap:
                self.advance_swap(self.swap_ready, feed_open=False)
        elif reg.name == "tbl_addr":  # the strobe loads the cursor
            self.cursor = value & 0x373FFFF  # tbl_addr's fields only
        elif reg.name == "tbl_status" and value & 1:
            self.range_error = False
        elif reg.name == "tbl_wdata":
            self._table_word(read=False, value=value)
        elif reg.name == "credit_cmd":
            entry, amount, add = value & 0xFF, value >> 8 & 0xFF, value >> 16 & 1
            if entry < len(self.credits):
                total = self.credits[entry] + amount if add else amount
                self.credits[entry] = min(total, CREDIT_MAX)
        elif reg.name == "kill":
            if value & 1:
                self.killed = True
            elif value & 2 and value >> 16 == KILL_KEY:
                self.killed = False
        elif reg.name == "hb" and value & 1:
            self.last_kick, self.expired = now, False
        elif reg.name == "hb_timeout":  # a new timeout counts from its write
            self.last_kick = now
        elif reg.name == "risk_status" and value & 1:
            self.poison_limited = False
        elif reg.name == "outstanding_cmd":
            flow, done = value & 15, value >> 8 & 0xFF
            self.outstanding[flow] = max(0, self.outstanding[flow] - done)

    def _table_word(self, read: bool, value: int = 0) -> int:
        """A tbl_rdata read or tbl_wdata write at the cursor. Outside its table, the write is
        dropped and the read gives 0; both set tbl_status.range_error."""
        a = BLOCK.register("tbl_cursor")
        table_no, row = a.field("table").get(self.cursor), a.field("row").get(self.cursor)
        word = a.field("word").get(self.cursor)
        rows: list[list[int]] | None = None
        if table_no == Table.LOG and read:
            rows = self.log
        elif table_no in self.banks[0]:
            from_active = read and a.field("from_active").get(self.cursor)
            rows = self.banks[self.active if from_active else self.active ^ 1][Table(table_no)]
        if rows is None or row >= len(rows) or word >= ROW_WORDS[Table(table_no)]:
            self.range_error = True
            return 0
        if read:
            return rows[row][word]
        if table_no == Table.CAM and word == 1:
            value &= CAM_WORD1_BITS
        rows[row][word] = value
        if a.field("autoinc").get(self.cursor):
            self.cursor = a.field("word").put(self.cursor, word + 1)
        return 0

    # Events

    def _count(self, reason: Reason) -> None:
        self.counts[reason] = (self.counts[reason] + 1) & 0xFFFFFFFF

    def _log(self, record: LogRecord, sent: int | None = None) -> None:
        if self.observer is not None:
            self.observer(record, sent)
        if (self.log_head - self._reg("log_tail")) % (2 * LOG_SIZE) < LOG_SIZE:
            self.log[self.log_head % LOG_SIZE] = record.words()
            self.log_head = (self.log_head + 1) % (2 * LOG_SIZE)
        else:
            self._count(Reason.LOG_DROP)

    def _disarm(
        self, reason: Reason, at: int, entries: list[int] | None = None, flow: int = 0,
        msg_type: int = 0, obid: int = 0, sequence: int = 0,
    ) -> None:  # fmt: skip
        """An auto-disarm event at cycle `at`: the entries' credits go (all, if None)."""
        for e in range(len(self.credits)) if entries is None else entries:
            self.credits[e] = 0
        if entries is None:
            entry = ALL_ENTRIES
        else:
            entry = entries[0] if len(entries) == 1 else SEVERAL_ENTRIES
        self._count(reason)
        self._log(
            LogRecord(reason, entry, flow, False, msg_type, obid, sequence, at, 0, 0, 0, 0, 0, 0, 0)
        )

    def link_changed(self, now: int) -> None:
        """The NIC tells the block when a port's block lock changes, so a flap between two
        looks is not missed."""
        self._catch_up(now, before=True)

    def _catch_up(self, now: int, before: bool = False) -> None:
        """Events of the timers, the links and hot frames' ends (hot_tx_end) up to cycle `now`,
        under the settings that held until now: a register write comes after this.

        A disarm in an end's cycle comes before that end's commit, which then finds the credit
        at 0. With `before`, the caller has a disarm of its own at `now`, so ends of cycle `now`
        are left for the next catch-up, after it."""
        self._last_beats(now - 1)
        self._timers(now)
        mask = self._field("limits", "disarm_ports")
        link = self._link()
        for port, ok in enumerate(link):
            if mask >> port & 1 and self.locked[port] and not ok:
                self._disarm(Reason.DISARM_LINK, now, flow=port)
        self.locked = list(link)
        if not before:
            self._last_beats(now)

    def _last_beats(self, now: int) -> None:
        while self.pending and self.pending[0][0] <= now:
            at, effect = self.pending.pop(0)
            self._timers(at)  # the watchdog in that cycle comes first
            effect()

    def _timers(self, now: int) -> None:
        timeout = self._reg("hb_timeout")
        if timeout and not self.expired and now - self.last_kick >= timeout:
            self.expired = True
            self._disarm(Reason.WATCHDOG, self.last_kick + timeout)
        period, burst = self._reg("bucket_period"), self._field("limits", "bucket_burst")
        for bucket in self.buckets:
            bucket.refill(now, period, burst)
        self.poisons.refill(now, self._reg("poison_period"), self._field("limits", "poison_burst"))

    def _entries(self, match: Callable[[CamEntry], bool]) -> list[int]:
        """Valid active CAM entries that match and are armed."""
        cam = [CamEntry.from_words(w) for w in self.banks[self.active][Table.CAM]]
        return [e for e, c in enumerate(cam) if c.valid and match(c) and self.credits[e]]

    def on_order_rx(self, frame: bytes, flow: int | None, at: int) -> None:
        """A frame received on the order port; `flow` is the card-owned flow it belongs to."""
        self._catch_up(at, before=True)
        if flow is None:
            return
        flags = frame[47]
        ended = bool(flags & (RST | FIN))
        start = TCP_AT + 4 * max(5, frame[TCP_AT + 12] >> 4)  # after the options, if any
        data = frame[start : 14 + int.from_bytes(frame[16:18], "big")]
        i = 0
        while not ended and i + 3 <= len(data):  # SoupBinTCP packets, from the segment's start
            ended = data[i + 2] == END_OF_SESSION
            i += 2 + int.from_bytes(data[i : i + 2], "big")
        if ended:
            entries = self._entries(lambda c: c.flow == flow)
            if entries:
                self._disarm(Reason.DISARM_SESSION, at, entries, flow=flow)

    # The trigger

    def on_frame(self, frame: bytes, sof: int, bad_fcs: bool) -> None:
        """A feed frame from the hot path, which started on the line at card cycle `sof`."""
        self._catch_up(sof, before=True)
        packet = feed_packet(frame)
        if packet is None:
            return
        ingress_end = 14 + int.from_bytes(frame[16:18], "big") + FCS  # known early, from IPv4
        verdict = beat(ingress_end - 1) + VERDICT_DELAY
        for m in packet.messages:
            if self.mold_next and m.seq < self.mold_next:
                self._disarm(Reason.MOLD_DUPLICATE, sof, sequence=m.seq)
                continue
            if self.mold_next and m.seq > self.mold_next:
                self._disarm(Reason.MOLD_GAP, sof, sequence=m.seq)
            self.mold_next = m.seq + 1
            if m.at < m.end:  # length 0: a sequence number, but no type byte to act on
                self._message(frame[: m.end], m.at, m.seq, sof, verdict, bad_fcs)
            if self.after_message is not None:
                self.after_message(m)
        if packet.count == 0 and packet.sequence > self.mold_next:  # a heartbeat: where the feed is
            if self.mold_next:
                self._disarm(Reason.MOLD_GAP, sof, sequence=packet.sequence)
            self.mold_next = packet.sequence

    def _message(
        self, frame: bytes, at: int, seq: int, sof: int, verdict: int, bad_fcs: bool
    ) -> None:
        if frame[at] == ORDER_BOOK_STATE and at + STATE_OBID_AT + 4 <= len(frame):
            obid = int.from_bytes(frame[at + STATE_OBID_AT : at + STATE_OBID_AT + 4], "big")
            rows = self.banks[self.active][Table.CAM]
            for e in self._entries(lambda c: c.order_book_id == obid):
                flow = CamEntry.from_words(rows[e]).flow
                self._disarm(Reason.DISARM_STATE, sof, [e], flow, frame[at], obid, seq)
            return
        fields = tap_fields(frame, at)  # `frame` is cut at the message's end
        if fields is None:
            return
        tap = TAPS[frame[at]]
        obid_end = at + tap.order_book_id + 4
        obid, side, quantity, price = fields
        bank = self.banks[self.active]
        for entry, words in enumerate(bank[Table.CAM]):
            cam = CamEntry.from_words(words)
            rule = Rule.from_words(bank[Table.RULES][entry])
            if cam.valid and cam.order_book_id == obid and rule.type_mask >> tap.bit & 1:
                break
        else:
            return
        last = at + tap.side
        for offset, size in ((tap.quantity, 8), (tap.price, 4)):
            if offset is not None:
                last = max(last, at + offset + size - 1)
        confirmed = bool(self._field("flow_mode", "confirmed", cam.flow))
        passes = rule.passes(side, quantity, price)
        deciding = last if confirmed else obid_end - 1
        fire = beat(deciding) + (CONFIRMED_DELAY if confirmed else FIRE_DELAY)
        if self.extra_delay is not None:
            fire += self.extra_delay(at, deciding)
        self._attempt(
            entry, cam, fire, Order(confirmed, passes, verdict, bad_fcs, frame[at], obid, seq, sof,
                                    price or 0, quantity or 0),
        )  # fmt: skip

    def fire(self, entry: int) -> None:
        """A host fire: entry's order sent now through the risk gates, as a trigger with no feed
        message (no rules, no deadline). A CAM row that is not valid stops it as BAD_TEMPLATE."""
        now = self._now()
        if entry >= TABLE_ROWS[Table.CAM]:
            return
        # the card takes one order a cycle: a fire written as the trigger decides waits for it
        self.decisions = {c for c in self.decisions if c >= now}
        while now in self.decisions:
            now += 1
        cam = CamEntry.from_words(self.banks[self.active][Table.CAM][entry])
        self._attempt(entry, cam, 0, Order(sof=now, feed=False, valid=cam.valid))

    def _attempt(self, entry: int, cam: CamEntry, fire: int, order: Order) -> None:
        """Check gates at decision. A feed record dates the registered go, even on a stop."""
        bank = self.banks[self.active]
        header = bank[Table.HEADERS][cam.flow] if cam.flow < self.flows else [0] * 13
        length = header[12]
        end = order_end(fire, length)
        sof = order.sof
        now = sof + fire - (GO_DELAY if order.feed else 0)
        if order.feed:
            self.decisions.add(now)
        # The registered gates are evaluated a cycle before the decision. They see
        # that cycle's state, without a commit or poison landing in it; the line's gates (rules,
        # busy, deadline) are checked at decision.
        self._catch_up(now - 1, before=True)

        def outcome(
            block: MockT2t, reason: Reason, tcp_seq: int = 0, sent: int | None = None
        ) -> None:
            block._count(reason)
            block._log(
                LogRecord(
                    reason, entry, cam.flow, order.confirmed, order.msg_type, order.obid,
                    order.sequence, sof, fire, end, order.verdict, order.price,
                    order.quantity, tcp_seq, block.credits[entry],
                ),
                sent,
            )  # fmt: skip

        bucket_period, poison_period = self._reg("bucket_period"), self._reg("poison_period")
        bucket = self.buckets[cam.flow]
        max_out = self._field("limits", "max_outstanding")
        stops = {
            Reason.KILL: lambda: self.killed,
            Reason.WATCHDOG: lambda: self.expired,
            Reason.DISARMED: lambda: not self._field("ctrl", "arm_all"),
            Reason.NO_CREDIT: lambda: not self.credits[entry],
            Reason.NOT_OWNED: lambda: cam.flow >= self.flows or not self._owned(cam.flow),
            Reason.BAD_TEMPLATE: lambda: not order.valid or length <= HEADER_BYTES,
            Reason.OUTSTANDING: lambda: bool(max_out) and self.outstanding[cam.flow] >= max_out,
            Reason.BUCKET: lambda: (
                bool(bucket_period)
                # The gate samples last cycle's tokens before that cycle's take.
                and self.last_take != (cam.flow, now - 1)
                and bucket.refill(now - 1, bucket_period, self._field("limits", "bucket_burst"))
                == 0
            ),
            Reason.POISON_RATE: lambda: (
                bool(poison_period)
                and self.poisons.refill(
                    now - 1, poison_period, self._field("limits", "poison_burst")
                )
                == 0
            ),
            Reason.RULE_MISS: lambda: order.confirmed and not order.passes,
            Reason.BUSY: lambda: now <= self.busy_until,
            Reason.DEADLINE: lambda: (
                order.verdict + self._field("ctrl", "deadline_margin") > poison_at(fire, length)
                if order.feed
                else False
            ),
        }
        for gate in GATES:
            if gate is Reason.RULE_MISS:
                self._catch_up(now)
            if stops[gate]():
                if gate is Reason.POISON_RATE:
                    self.poison_limited = True
                # an end before the decision is logged already, ahead of this stop
                self._last_beats(now - 1)
                return outcome(self, gate)
        template = unpack_bytes(bank[Table.TEMPLATES][cam.slot])
        frame = unpack_bytes(header[:12]) + template[: length - HEADER_BYTES]
        # The gate and log use the predicted verdict. The emitter stays poisoned
        # if the actual verdict has not reached its register by the last beat.
        late = order.feed and order.verdict + self.verdict_delay > poison_at(fire, length)
        poisoned, tcp_seq = self._send(cam.flow, frame, not order.passes or order.bad_fcs or late)
        self._count(Reason.FIRED)
        sent = self.sends
        self.sends += 1
        ended = sof + hot_tx_end(fire, length, host=not order.feed)
        self.busy_until = sof + busy_end(fire, length, host=not order.feed)
        bucket.take(bucket_period)
        if bucket_period:
            self.last_take = cam.flow, now

        def commit(block: MockT2t) -> None:
            # Never below 0: a disarm in an earlier or the same cycle wins, as on the card.
            block.credits[entry] = max(0, block.credits[entry] - 1)
            block.outstanding[cam.flow] = min(block.outstanding[cam.flow] + 1, 0xFF)
            outcome(block, Reason.COMMITTED, tcp_seq, sent)

        def poison(block: MockT2t) -> None:
            block.poisons.refill(ended, poison_period, block._field("limits", "poison_burst"))
            block.poisons.take(poison_period)
            if poison_period and block.poisons.level == 0:
                block.poison_limited = True
            if not order.passes:
                outcome(block, Reason.POISON_RULE, tcp_seq, sent)
            elif order.bad_fcs or late:
                outcome(block, Reason.POISON_FCS, tcp_seq, sent)
            else:
                outcome(block, Reason.BAD_TEMPLATE, tcp_seq, sent)

        # deepcopy copies partial arguments but shares closures. Bind the block
        # explicitly so a copied order completes on the copy.
        self.pending.append((ended, partial(poison if poisoned else commit, self)))
        self.pending.sort(key=lambda p: p[0])
