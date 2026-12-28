"""Tests of the tick-to-trade block's model (trigger half) through its register map."""

from __future__ import annotations

import pytest

from sw.flow.packet import PSH, Segment, build_segment, parse_segment
from sw.flow.tcp import Counter
from sw.hal.csr import BusError
from sw.hal.flows import CtrFormat, Flow
from sw.hal.mock_nic import MockNic
from sw.hal.mock_t2t import (
    BYTES_PER_CYCLE,
    CONFIRMED_DELAY,
    FCS,
    FIRE_DELAY,
    GO_DELAY,
    PREAMBLE,
    TX_START,
    VERDICT_DELAY,
    busy_end,
    feed_packet,
    hot_tx_end,
    poison_at,
)
from sw.hal.nic import Nic
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import (
    HEADER_BYTES,
    MAX_FRAME,
    ROW_WORDS,
    TAPS,
    CamEntry,
    LogRecord,
    Reason,
    Rule,
    T2t,
    T2tError,
    Table,
    header_words,
    pack_bytes,
    word,
)
from sw.pktio.profile import Profile, apply_port_roles
from sw.pktio.udp import Datagram, build, multicast_mac
from sw.proto import itch, ouch, soupbintcp
from sw.proto.fields.sgx_titan_itch import PROTOCOL
from sw.proto.model import Value
from sw.proto.moldudp64 import Packet

P = Profile()
EXCHANGE_MAC = bytes.fromhex("b49691000001")
TOKEN = Counter(CtrFormat.DEC, 14, 4, 3, ord("O"))
OBID = 7
SETTLE = 200  # cycles from a feed frame's end past its orders' last beats
SEQ, ACK = 1000, 5000


def ip(text: str) -> int:
    return int.from_bytes(bytes(int(b) for b in text.split(".")), "big")


def order_frame(price: int = 101, flow: int = 0) -> bytes:
    """An Enter Order as the host builds it for the card: stamped fields zero."""
    values: dict[str, Value] = {
        "order_token": "", "order_book_id": OBID, "side": "S", "quantity": 5, "price": price,
        "time_in_force": 3, "open_close": 0, "client_account": "", "customer_info": "",
        "exchange_info": "", "display_quantity": 0, "client_category": 1, "reserved_1": "",
    }  # fmt: skip
    payload = soupbintcp.encode("unsequenced_data", payload=ouch.encode("enter_order", values))
    payload = payload[: TOKEN.offset] + bytes(TOKEN.width) + payload[TOKEN.offset + TOKEN.width :]
    segment = Segment(
        P.card_mac, EXCHANGE_MAC, P.card_ip, P.exchange_ip, P.local_ports[flow],
        P.session_ports[flow], 0, 0, PSH | 0x10, payload,
    )  # fmt: skip
    return build_segment(segment)


class Card:
    """The NIC model with the block, a card-owned flow 0 and entry 0 armed on OBID."""

    def __init__(self, credits: int = 1, rule: Rule | None = None, confirmed: bool = False) -> None:
        self.model = MockNic(flows=2, t2t=True)
        self.nic = Nic(self.model)
        apply_port_roles(self.nic, P)
        self.flows = self.nic.flows()
        flow = Flow(
            ip(P.card_ip), ip(P.exchange_ip), P.local_ports[0], P.session_ports[0], SEQ, ACK, 7,
            TOKEN.encode(100), TOKEN.cfg(),
        )  # fmt: skip
        self.flows.set_up(0, flow)
        self.flows.give(0)
        self.t2t = T2t(self.model)
        self.load(OBID, rule or Rule())
        self.t2t.set_credit(0, credits)
        self.t2t.regs.update("flow_mode", index=0, confirmed=int(confirmed))
        self.t2t.regs.update("ctrl", arm_all=1)
        self.sequence = 1

    def load(self, obid: int, rule: Rule, swap: bool = True) -> None:
        """A whole table image, entry 0 armed on `obid`, into the shadow bank."""
        frame = order_frame()
        self.t2t.write_row(Table.HEADERS, 0, header_words(frame[:HEADER_BYTES], len(frame)))
        self.t2t.write_row(Table.TEMPLATES, 3, pack_bytes(frame[HEADER_BYTES:], 48))
        self.t2t.write_row(Table.CAM, 0, CamEntry(obid, 0, 3).words())
        self.t2t.write_row(Table.RULES, 0, rule.words())
        if swap:
            self.t2t.swap()

    def second_flow(self, obid: int, header: bool = True) -> None:
        """Flow 1 owned by the card, entry 1 armed on `obid` with it, in a whole new image."""
        flow = Flow(
            ip(P.card_ip), ip(P.exchange_ip), P.local_ports[1], P.session_ports[1], 77, 88, 1,
            TOKEN.encode(500), TOKEN.cfg(),
        )  # fmt: skip
        self.flows.set_up(1, flow)
        self.flows.give(1)
        self.load(OBID, Rule(), swap=False)
        frame = order_frame(flow=1)
        if header:
            self.t2t.write_row(Table.HEADERS, 1, header_words(frame[:HEADER_BYTES], len(frame)))
        self.t2t.write_row(Table.TEMPLATES, 4, pack_bytes(frame[HEADER_BYTES:], 48))
        self.t2t.write_row(Table.CAM, 1, CamEntry(obid, 1, 4).words())
        self.t2t.write_row(Table.RULES, 1, Rule().words())
        self.t2t.swap()
        self.t2t.set_credit(1, 5)

    def feed(
        self,
        *messages: bytes,
        pad: int = 0,
        bad: bool = False,
        sequence: int = 0,
        idle: int = 1000,
        settle: int = SETTLE,
    ) -> None:
        """A feed frame, after `idle` cycles of quiet line (so earlier hot frames are out), then
        `settle` cycles for its orders' last beats, when they commit or poison."""
        self.model.cycles += idle
        seq = sequence or self.sequence
        payload = Packet("SESSION001", seq, tuple(messages)).encode() + bytes(pad)
        self.sequence = max(self.sequence, seq + len(messages))
        datagram = Datagram(
            EXCHANGE_MAC, multicast_mac(P.feed_group), P.exchange_ip, P.feed_group, 50000,
            P.feed_udp_port, payload,
        )  # fmt: skip
        self.model.arrive(0, build(datagram), bad=bad)
        self.model.cycles += settle

    def sent(self) -> list[tuple[Segment, bool]]:
        out = [(parse_segment(s.data), s.poison) for s in self.model.wire[0]]
        self.model.wire[0].clear()
        return out


def add(side: str = "S", quantity: int = 5, price: int = 100, obid: int = OBID) -> bytes:
    values: dict[str, Value] = {
        "timestamp_ns": 1, "order_id": 9, "order_book_id": obid, "side": side,
        "order_book_position": 1, "quantity": quantity, "price": price, "order_attributes": 0,
        "lot_type": 2, "ranking_time": 0,
    }  # fmt: skip
    return itch.encode("add_order", values)


def executed_with_price(price: int, quantity: int = 5) -> bytes:
    values: dict[str, Value] = {
        "timestamp_ns": 1, "order_id": 9, "order_book_id": OBID, "side": "B",
        "executed_quantity": quantity, "match_id": 1, "combo_group_id": 0, "reserved_1": "",
        "reserved_2": "", "trade_price": price, "occurred_at_cross": "N", "printable": "Y",
    }  # fmt: skip
    return itch.encode("order_executed_with_price", values)


def test_registers_tables_banks_and_credits() -> None:
    card = Card()
    t = card.t2t
    assert (t.cam_entries, t.slots, t.flows, t.log_records, t.feed_port) == (64, 64, 2, 128, 0)
    rule = Rule(0b101, 0b01, -50, 2_000_000, 3, (1 << 64) - 2)
    t.write_row(Table.RULES, 5, rule.words())
    assert Rule.from_words(t.read_row(Table.RULES, 5)) == rule
    assert t.read_row(Table.RULES, 5, active=True) == [0] * ROW_WORDS[Table.RULES]
    active = t.swap()
    assert Rule.from_words(t.read_row(Table.RULES, 5, active=True)) == rule
    assert t.swap() != active  # the bank that was active is the shadow again
    t.set_credit(9, 250)
    t.add_credit(9, 10)
    assert t.credit(9) == 255
    t.set_credit(9, 4)
    assert t.credit(9) == 4
    with pytest.raises(T2tError):
        t.write_row(Table.TEMPLATES, 64, [0] * 48)
    with pytest.raises(T2tError):
        t.write_row(Table.LOG, 0, [0] * 16)
    # The same row written twice: the address write restarts the cursor.
    t.write_row(Table.CAM, 0, [1, 2])
    t.write_row(Table.CAM, 0, [3, 4])
    assert t.read_row(Table.CAM, 0) == [3, 4]
    assert t.regs.read_field("tbl_cursor", "word") == 1  # where the last read left it
    # Outside a table the card drops the write, reads 0 and flags it, without a bus error.
    t.regs.write("tbl_addr", word("tbl_addr", table=Table.CAM, row=0, word=2))
    t.regs.write("tbl_wdata", 9)
    assert t.regs.read("tbl_rdata") == 0 and t.regs.read_field("tbl_status", "range_error")
    t.regs.write("tbl_status", word("tbl_status", range_error=1))
    assert not t.regs.read_field("tbl_status", "range_error")
    t.regs.write("tbl_addr", word("tbl_addr", table=Table.LOG, row=0))
    t.regs.write("tbl_wdata", 9)  # the log is read only
    assert t.regs.read_field("tbl_status", "range_error")
    t.write_row(Table.CAM, 0, [5, 6])  # a stray access before it doesn't fail a good row
    assert t.read_row(Table.CAM, 0) == [5, 6]
    with pytest.raises(T2tError):
        t.read_row(Table.CAM, t.rows(Table.CAM))
    t.regs.write("tbl_addr", 0x3FFFFFF)
    assert t.regs.read("tbl_cursor") == 0x373FFFF
    plain = MockNic(flows=1)
    with pytest.raises(BusError):
        T2t(plain)


def test_a_trigger_commits_an_order_stamped_for_its_flow() -> None:
    card = Card(credits=2)
    card.feed(add())
    ((order, poisoned),) = card.sent()
    assert not poisoned
    assert order.seq == SEQ and order.ack == ACK and order.ip_id == 7  # parse checked checksums
    assert order.payload[TOKEN.offset : TOKEN.offset + 14] == b"00000000000100"
    assert (
        order.payload
        == order_frame()[54:][: TOKEN.offset]
        + b"00000000000100"
        + order_frame()[54 + TOKEN.offset + 14 :]
    )
    flow = card.model.flow_table.flows[0]
    assert flow.seq == SEQ + len(order.payload) and flow.ip_id == 8
    assert card.t2t.credit(0) == 1
    counts = card.t2t.counters()
    assert (counts[Reason.FIRED], counts[Reason.COMMITTED]) == (1, 1)
    (record,) = card.t2t.read_log()
    assert (record.reason, record.entry, record.flow, record.order_book_id) == (
        Reason.COMMITTED, 0, 0, OBID,
    )  # fmt: skip
    assert (record.msg_type, record.price, record.quantity, record.tcp_seq) == (65, 100, 5, SEQ)
    assert record.credit == 1 and record.sequence == 1
    obid_end = 14 + 20 + 8 + 20 + 2 + TAPS[ord("A")].order_book_id + 4
    assert record.fire == (obid_end - 1) // BYTES_PER_CYCLE + FIRE_DELAY
    length = len(order_frame())
    assert record.order_end == record.fire + TX_START + (PREAMBLE + length + FCS - 1) // 8
    assert card.t2t.read_log() == []
    card.feed(add())  # the second credit: the next order carries the next token
    ((second, _),) = card.sent()
    assert second.payload[TOKEN.offset : TOKEN.offset + 14] == b"00000000000101"
    assert second.seq == SEQ + len(order.payload)
    card.feed(add())
    assert card.sent() == [] and card.t2t.counters()[Reason.NO_CREDIT] == 1


def test_speculative_poisons_a_rule_failure_and_confirmed_sends_nothing() -> None:
    speculative = Card(credits=1, rule=Rule(price_max=99))
    speculative.feed(add(price=100))
    ((_, poisoned),) = speculative.sent()
    assert poisoned and speculative.t2t.credit(0) == 1
    assert speculative.model.flow_table.flows[0].seq == SEQ  # a poisoned order takes nothing
    assert speculative.t2t.counters()[Reason.POISON_RULE] == 1
    confirmed = Card(credits=1, rule=Rule(price_max=99), confirmed=True)
    confirmed.feed(add(price=100))
    assert confirmed.sent() == [] and confirmed.t2t.counters()[Reason.RULE_MISS] == 1
    confirmed.feed(add(price=99))
    ((_, poisoned),) = confirmed.sent()
    assert not poisoned
    (_, record) = confirmed.t2t.read_log()
    price_end = 14 + 20 + 8 + 20 + 2 + 30 + 4
    assert record.confirmed and record.fire == (price_end - 1) // BYTES_PER_CYCLE + CONFIRMED_DELAY


def test_a_bad_ingress_fcs_poisons_the_order() -> None:
    card = Card()
    card.feed(add(), bad=True)
    ((_, poisoned),) = card.sent()
    assert poisoned and card.t2t.counters()[Reason.POISON_FCS] == 1 and card.t2t.credit(0) == 1


@pytest.mark.parametrize(
    ("rule", "message", "fires"),
    [
        (Rule(side_mask=0b01), add(side="S"), False),  # buys only
        (Rule(side_mask=0b10), add(side="S"), True),
        (Rule(price_min=-200, price_max=-100), add(price=-150), True),  # signed prices
        (Rule(price_min=-200, price_max=-100), add(price=150), False),
        (Rule(quantity_min=1 << 40), add(quantity=(1 << 40) - 1), False),  # 64-bit quantities
        (Rule(quantity_min=1 << 40), add(quantity=1 << 40), True),
        (Rule(price_min=500), executed_with_price(500), True),  # C: the trade price
        (Rule(price_min=500), executed_with_price(499), False),
    ],
)
def test_rule_compares(rule: Rule, message: bytes, fires: bool) -> None:
    card = Card(rule=rule, confirmed=True)
    card.feed(message)
    assert len(card.sent()) == int(fires)


def test_gates_and_what_does_not_trigger() -> None:
    card = Card(credits=5, rule=Rule(type_mask=1 << TAPS[ord("A")].bit))
    card.feed(executed_with_price(100), add(obid=OBID + 1))  # type not taken; other book
    assert card.sent() == [] and sum(card.t2t.counters().values()) == 0
    card.t2t.kill()
    card.feed(add())
    card.t2t.unkill()
    card.t2t.regs.update("ctrl", arm_all=0)
    card.feed(add())
    card.t2t.regs.update("ctrl", arm_all=1)
    card.flows.take_back(0)
    card.feed(add())
    assert card.sent() == []
    counts = card.t2t.counters()
    assert (counts[Reason.KILL], counts[Reason.DISARMED], counts[Reason.NOT_OWNED]) == (1, 1, 1)
    assert [r.reason for r in card.t2t.read_log()] == [
        Reason.KILL,
        Reason.DISARMED,
        Reason.NOT_OWNED,
    ]
    card.t2t.write_row(Table.CAM, 0, CamEntry(OBID, 0, 3, valid=False).words())
    card.t2t.write_row(Table.CAM, 1, CamEntry(OBID, 1, 3).words())  # flow 1: no header row
    card.t2t.write_row(Table.RULES, 0, Rule().words())  # would take the message if valid
    card.t2t.write_row(Table.RULES, 1, Rule().words())
    card.t2t.swap()
    card.t2t.set_credit(1, 1)
    card.flows.give(0)
    card.feed(add())
    assert card.sent() == []  # entry 0 is no longer valid, so entry 1 is the match
    assert card.t2t.counters()[Reason.NOT_OWNED] == 2  # flow 1 was never set up


def test_one_hot_frame_in_flight_per_flow() -> None:
    card = Card(credits=5)
    card.feed(add(), add(), settle=0)  # the second message triggers while the first order goes out
    assert len(card.sent()) == 1 and card.t2t.counters()[Reason.BUSY] == 1
    card.feed(add(), idle=0)  # the next frame, straight after: still going out
    assert card.sent() == [] and card.t2t.counters()[Reason.BUSY] == 2
    card.feed(add())  # after a quiet line
    assert len(card.sent()) == 1


def test_a_host_fire_as_the_trigger_decides_waits_a_cycle() -> None:
    card = Card(credits=5)
    decision = (
        card.model.cycles + 1000 + (14 + 20 + 8 + 20 + 2 + 13 + 4 - 1) // 8 + FIRE_DELAY - GO_DELAY
    )
    card.feed(add(), settle=0)
    card.model.cycles = decision
    card.t2t.fire(0)
    card.model.cycles += 1000
    stopped, order = card.t2t.read_log()
    assert (stopped.reason, stopped.sof) == (Reason.BUSY, decision + 1)
    assert (order.reason, order.sof + order.fire) == (Reason.COMMITTED, decision + 1)


@pytest.mark.parametrize("confirmed, last", [(False, 80), (True, 97)])
def test_extra_delay_moves_the_decision_across_the_deadline(confirmed: bool, last: int) -> None:
    card = Card(credits=2, confirmed=confirmed)
    block = card.model.t2t
    assert block is not None and block.extra_delay is None
    fire = last // BYTES_PER_CYCLE + (CONFIRMED_DELAY if confirmed else FIRE_DELAY)
    margin = 2
    card.t2t.regs.update("ctrl", deadline_margin=margin)
    limit = (poison_at(fire, len(order_frame())) - margin - VERDICT_DELAY + 1) * BYTES_PER_CYCLE
    pad = limit + 1 - FCS - 64 - len(add())
    card.feed(add(), pad=pad)

    def delay(at: int, deciding_byte: int) -> int:
        assert (at, deciding_byte) == (64, last)
        return 1

    block.extra_delay = delay
    card.feed(add(), pad=pad)
    stop, sent = card.t2t.read_log()
    assert (stop.reason, sent.reason) == (Reason.DEADLINE, Reason.COMMITTED)
    assert (stop.fire, sent.fire) == (fire, fire + 1)
    assert sent.order_end == stop.order_end + 1
    assert sent.verdict == stop.verdict
    assert sent.sof + sent.fire - GO_DELAY in block.decisions
    assert block.busy_until == sent.sof + busy_end(sent.fire, len(order_frame()), host=False)


def test_delayed_good_verdict_can_poison_without_changing_the_gate() -> None:
    card = Card(credits=2)
    block = card.model.t2t
    assert block is not None
    fire = 80 // BYTES_PER_CYCLE + FIRE_DELAY
    margin = 2
    card.t2t.regs.update("ctrl", deadline_margin=margin)
    limit = (poison_at(fire, len(order_frame())) - margin - VERDICT_DELAY + 1) * BYTES_PER_CYCLE
    for delay in (margin, margin + 1):
        block.verdict_delay = delay
        card.feed(add(), pad=limit - FCS - 64 - len(add()))
    good, late = card.t2t.read_log()
    assert good.verdict == late.verdict == poison_at(fire, len(order_frame())) - margin
    assert (good.reason, late.reason) == (Reason.COMMITTED, Reason.POISON_FCS)
    assert [bad for _, bad in card.sent()] == [False, True]
    assert card.t2t.credit(0) == 1


def test_the_fcs_deadline() -> None:
    length = len(order_frame())
    fire = (14 + 20 + 8 + 20 + 2 + 13 + 4 - 1) // BYTES_PER_CYCLE + FIRE_DELAY
    margin = 2
    base = 14 + 20 + 8 + 20 + 2 + len(add())  # the ingress frame without padding
    # The largest ingress frame (with FCS) whose verdict comes in time:
    limit = (poison_at(fire, length) - margin - VERDICT_DELAY + 1) * BYTES_PER_CYCLE
    ok, late = Card(credits=2), Card(credits=2)
    ok.feed(add(), pad=limit - FCS - base)
    late.feed(add(), pad=limit - FCS - base + 1)
    assert len(ok.sent()) == 1
    assert late.sent() == [] and late.t2t.counters()[Reason.DEADLINE] == 1
    late.t2t.regs.update("ctrl", deadline_margin=1)  # one cycle less margin lets it go
    late.feed(add(), pad=limit - FCS - base + 1)
    assert len(late.sent()) == 1


def test_a_row_length_above_the_slot_counts_as_the_whole_slot() -> None:
    card = Card(credits=2)
    card.load(OBID, Rule(), swap=False)
    head = pack_bytes(order_frame()[:HEADER_BYTES], 12)
    card.t2t.write_row(Table.HEADERS, 0, [*head, 1000])  # header_words refuses such a length
    card.t2t.swap()
    end = TX_START + (PREAMBLE + MAX_FRAME + FCS - 1) // BYTES_PER_CYCLE
    card.t2t.fire(0)
    card.model.cycles += end + 2  # past BUSY for the 240 bytes sent
    card.t2t.fire(0)
    card.model.cycles += SETTLE
    assert [len(s.data) for s in card.model.wire[0]] == [MAX_FRAME, MAX_FRAME]
    assert [r.order_end for r in card.t2t.read_log()] == [end, end]
    assert card.t2t.counters()[Reason.BUSY] == 0


def test_moldudp64_duplicates_and_gaps_disarm_everything() -> None:
    card = Card(credits=5)
    card.feed(add(), sequence=1)
    card.feed(add(), sequence=1)  # the same sequence again: out of order, so disarm
    assert len(card.sent()) == 1 and card.t2t.counters()[Reason.MOLD_DUPLICATE] == 1
    assert card.t2t.credit(0) == 0
    card.t2t.set_credit(0, 5)  # re-arming is the host's
    card.feed(add(), sequence=5)  # 2..4 went missing: disarm, then this message finds no credit
    assert card.sent() == [] and card.t2t.counters()[Reason.MOLD_GAP] == 1
    assert card.t2t.mold_next() == 6 and card.t2t.counters()[Reason.NO_CREDIT] == 1
    card.feed(sequence=9)  # a heartbeat ahead: a gap too
    assert card.t2t.mold_next() == 9 and card.t2t.counters()[Reason.MOLD_GAP] == 2
    reasons = [r.reason for r in card.t2t.read_log()]
    assert reasons == [
        Reason.COMMITTED, Reason.MOLD_DUPLICATE, Reason.MOLD_GAP, Reason.NO_CREDIT, Reason.MOLD_GAP,
    ]  # fmt: skip


@pytest.mark.parametrize("flags_offset", [0x2000, 0x0001, 0x2001])
def test_a_fragment_is_no_feed_packet(flags_offset: int) -> None:
    """More fragments, or an offset: the card drops it before MoldUDP64, so it neither triggers
    nor moves the sequence."""
    card = Card(credits=5)
    datagram = Datagram(
        EXCHANGE_MAC, multicast_mac(P.feed_group), P.exchange_ip, P.feed_group, 50000,
        P.feed_udp_port, Packet("SESSION001", 7, (add(),)).encode(),
    )  # fmt: skip
    whole = build(datagram)
    fragment = whole[:20] + flags_offset.to_bytes(2, "big") + whole[22:]
    assert feed_packet(whole) is not None and feed_packet(fragment) is None
    card.t2t.set_credit(0, 5)
    card.model.cycles += 1000
    assert card.model.t2t is not None
    card.model.t2t.on_frame(fragment, card.model.cycles, False)
    card.model.cycles += SETTLE
    assert card.sent() == [] and card.t2t.mold_next() == 0 and card.t2t.read_log() == []


def test_the_shadow_bank_changes_nothing_until_the_swap() -> None:
    card = Card(credits=5)
    card.load(OBID + 1, Rule(), swap=False)
    card.feed(add())
    assert len(card.sent()) == 1  # still the active image
    card.t2t.swap()
    card.feed(add())
    card.feed(add(obid=OBID + 1))
    assert len(card.sent()) == 1
    # The shadow bank holds the image from two swaps back: a CAM row written alone goes live with
    # that image's other rows.
    card.t2t.write_row(Table.CAM, 0, CamEntry(OBID + 2, 0, 3).words())
    card.t2t.swap()
    card.feed(add(obid=OBID + 2))
    assert len(card.sent()) == 1


@pytest.mark.parametrize("opens", [6, 7])
def test_a_posted_swap_uses_the_first_free_cycle_after_arming(opens: int) -> None:
    card = Card(credits=2)
    card.load(OBID + 1, Rule(), swap=False)
    block = card.model.t2t
    assert block is not None
    old = block.active
    start = card.model.cycles
    block.write32(BLOCK.register("bank").address(0), word("bank", swap=1), wait_for_swap=False)
    # The write arms at +6. A frame opening then keeps the old image until it closes.
    for cycle in range(21):
        block.advance_swap(start + cycle, feed_open=opens <= cycle < 20)
        assert block.active == old ^ int(cycle >= (20 if opens == 6 else 6))
        if cycle == opens:
            card.feed(add(obid=OBID if opens == 6 else OBID + 1))
            assert len(card.sent()) == 1
    card.feed(add(obid=OBID + 1))
    assert len(card.sent()) == 1


@pytest.mark.parametrize("gap, stop", [(1, Reason.BUSY), (2, Reason.BUCKET)])
def test_the_gate_sees_the_last_bucket_take_two_cycles_later(gap: int, stop: Reason) -> None:
    card = Card(credits=2)
    card.t2t.regs.update("limits", bucket_burst=1)
    card.t2t.regs.write("bucket_period", 100_000)
    card.t2t.fire(0)
    card.model.cycles += gap
    assert card.t2t.bucket_level(0) == 0
    card.t2t.fire(0)
    card.model.cycles += SETTLE
    assert [r.reason for r in card.t2t.read_log()] == [stop, Reason.COMMITTED]


def test_the_log_ring_stops_when_full() -> None:
    card = Card(credits=0)
    for _ in range(130):
        card.feed(add())
    records = card.t2t.read_log()
    assert len(records) == 128 and card.t2t.counters()[Reason.NO_CREDIT] == 130
    card.feed(add())
    assert len(card.t2t.read_log()) == 1


def test_log_records_round_trip() -> None:
    record = LogRecord(
        Reason.POISON_FCS, 63, 15, True, ord("P"), 0xFFFFFFFF, (1 << 64) - 1, (1 << 64) - 1, 9,
        40, 30, -(1 << 31), (1 << 64) - 1, 0xFFFFFFFF, 255,
    )  # fmt: skip
    assert LogRecord.from_words(record.words()) == record


def message(name: str, **values: Value) -> bytes:
    base: dict[str, Value] = {
        "timestamp_ns": 1, "order_id": 9, "order_book_id": OBID, "side": "B",
        "executed_quantity": 5, "match_id": 1, "combo_group_id": 0, "reserved_1": "",
        "reserved_2": "", "quantity": 5, "trade_price": 100, "printable": "Y",
        "occurred_at_cross": "N",
    }  # fmt: skip
    (spec,) = [m for m in PROTOCOL.messages if m.name == name]
    names = {f.name for f in spec.fields}
    return itch.encode(name, {k: v for k, v in {**base, **values}.items() if k in names})


@pytest.mark.parametrize("name", ["order_executed", "order_delete", "trade"])
def test_the_other_taps(name: str) -> None:
    card = Card(credits=1)
    card.feed(message(name))
    assert len(card.sent()) == 1
    (record,) = card.t2t.read_log()
    tap = TAPS[record.msg_type]
    obid_end = 14 + 20 + 8 + 20 + 2 + tap.order_book_id + 4
    assert record.fire == (obid_end - 1) // BYTES_PER_CYCLE + FIRE_DELAY  # speculative


def test_a_message_shorter_than_its_type_is_not_a_trigger() -> None:
    card = Card(credits=1)
    card.feed(add()[:-12])  # cut inside the price
    assert card.sent() == [] and sum(card.t2t.counters().values()) == 0


def test_an_empty_header_row_and_a_frame_not_of_its_flow() -> None:
    card = Card(credits=5)
    card.second_flow(OBID + 1, header=False)
    card.feed(add(obid=OBID + 1))
    assert card.sent() == [] and card.t2t.counters()[Reason.BAD_TEMPLATE] == 1
    wrong = order_frame(flow=1)  # flow 1's ports in flow 0's header row: the stamper poisons it
    card.load(OBID, Rule(), swap=False)
    card.t2t.write_row(Table.HEADERS, 0, header_words(wrong[:HEADER_BYTES], len(wrong)))
    card.t2t.swap()
    card.feed(add())
    (sent,) = card.model.wire[0]  # its checksums are not for these ports: no parsing it
    assert sent.poison and card.t2t.counters()[Reason.BAD_TEMPLATE] == 2
    assert card.t2t.credit(0) == 5 and card.model.flow_table.flows[0].seq == SEQ


def test_one_hot_frame_at_a_time_on_the_order_port() -> None:
    card = Card(credits=5)
    card.second_flow(OBID + 1)
    card.feed(add(), add(obid=OBID + 1))  # two flows, one MAC: the second waits its turn
    ((first, _),) = card.sent()
    assert first.src_port == P.local_ports[0] and card.t2t.counters()[Reason.BUSY] == 1
    card.feed(add(obid=OBID + 1))
    ((second, _),) = card.sent()
    assert second.src_port == P.local_ports[1] and second.seq == 77


def load_length(card: Card, length: int) -> None:
    """Entry 0's order made `length` bytes long, its IP length with it, so the stamper takes it."""
    base = order_frame()
    ethernet_ip_tcp = 14 + 20 + 20
    payload = (base[ethernet_ip_tcp:] + bytes(MAX_FRAME))[: length - ethernet_ip_tcp]
    frame = build_segment(
        Segment(P.card_mac, EXCHANGE_MAC, P.card_ip, P.exchange_ip, P.local_ports[0],
                P.session_ports[0], 0, 0, PSH | 0x10, payload)
    )  # fmt: skip
    assert len(frame) == length
    card.load(OBID, Rule(), swap=False)
    card.t2t.write_row(Table.HEADERS, 0, header_words(frame[:HEADER_BYTES], length))
    card.t2t.write_row(Table.TEMPLATES, 3, pack_bytes(frame[HEADER_BYTES:], 48))
    card.t2t.swap()


# every length modulo 8, and the longest frame
@pytest.mark.parametrize("length", [*range(168, 176), MAX_FRAME])
@pytest.mark.parametrize("host", [True, False])
@pytest.mark.parametrize("late", [0, 1])
def test_busy_ends_where_the_card_ends_it(length: int, host: bool, late: int) -> None:
    """A fire in the last BUSY cycle is stopped, and one a cycle later goes. The card's port
    reports the last beat two cycles after the emitter finishes. Both requesters now start
    one cycle after the decision, so the spacing between decisions is the same."""
    after = 2 if 1 <= length % 8 <= 4 else 1
    card = Card(credits=5)
    load_length(card, length)
    end = TX_START + (PREAMBLE + length + FCS - 1) // BYTES_PER_CYCLE  # from the fire
    obid_end = 14 + 20 + 8 + 20 + 2 + TAPS[ord("A")].order_book_id + 4
    fire = 0 if host else (obid_end - 1) // BYTES_PER_CYCLE + FIRE_DELAY
    sof = card.model.cycles + 1000
    for at in (sof, sof + end + after + late):
        card.model.cycles = at
        if host:
            card.t2t.fire(0)
        else:
            card.feed(add(), idle=0, settle=0)
    card.model.cycles += SETTLE
    assert card.t2t.counters()[Reason.BUSY] == 1 - late
    assert [(len(s.data), s.poison) for s in card.model.wire[0]] == [(length, False)] * (1 + late)
    assert card.t2t.read_log()[-1].fire == fire


@pytest.mark.parametrize("credits", [1, 2])
def test_the_gates_see_a_commit_two_cycles_after_the_ports_report(credits: int) -> None:
    """A fire in hot_tx_end's cycle or the next still sees the credit from before the commit: it is
    BUSY, not NO_CREDIT, and its record follows the commit's. The cycle after sees the commit."""
    length = len(order_frame())
    end = hot_tx_end(0, length, host=True)
    after = Reason.NO_CREDIT if credits == 1 else Reason.COMMITTED
    for offset, want in ((end, Reason.BUSY), (end + 1, Reason.BUSY), (end + 2, after)):
        card = Card(credits=credits)
        card.t2t.fire(0)
        card.model.cycles += offset
        card.t2t.fire(0)
        card.model.cycles += SETTLE
        assert [r.reason for r in card.t2t.read_log()] == [Reason.COMMITTED, want], offset
    assert end + 1 == busy_end(0, length, host=True)


@pytest.mark.parametrize(
    "messages",
    [(b"", add()), (add(), b"", add()), (add(), b""), (b"",)],
    ids=["first", "middle", "last", "alone"],
)
def test_a_zero_length_message_is_counted_and_passed_over(messages: tuple[bytes, ...]) -> None:
    """It has no type byte, so it makes no record, but it takes a sequence number."""
    card = Card(credits=5)
    card.feed(*messages, sequence=1)
    adds = [1 + i for i, m in enumerate(messages) if m]
    assert sorted(r.sequence for r in card.t2t.read_log()) == adds  # logged by outcome
    assert len(card.sent()) == min(len(adds), 1)  # a second add finds the first one's frame busy
    assert card.t2t.mold_next() == 1 + len(messages)


def test_a_zero_length_message_can_be_a_duplicate() -> None:
    card = Card()
    card.feed(b"", sequence=1)
    card.feed(b"", sequence=1)
    assert card.t2t.counters()[Reason.MOLD_DUPLICATE] == 1 and card.t2t.credit(0) == 0


def test_a_heartbeat_first_sets_the_sequence_without_a_gap() -> None:
    card = Card()
    card.feed(sequence=5)
    assert card.t2t.mold_next() == 5 and card.t2t.counters()[Reason.MOLD_GAP] == 0


def test_write_cam_loads_every_row_and_refuses_an_entry_that_could_never_fire() -> None:
    """The card fires the first entry for a book whose rule takes the message's type: a later
    entry for the book that takes the same type would never fire on it."""
    t = Card().t2t
    a, e = 1 << TAPS[ord("A")].bit, 1 << TAPS[ord("E")].bit
    entries = [
        CamEntry(7, 0, 1),
        None,
        CamEntry(9, 1, 2),
        CamEntry(7, 1, 3),
        CamEntry(7, 0, 4, False),
    ]
    t.write_cam(entries, [a, 0, a, e, a])  # book 7: A then E; an invalid row never matches
    got = [CamEntry.from_words(t.read_row(Table.CAM, r)) for r in (0, 2, 3, 4)]
    assert got == [entries[0], entries[2], entries[3], entries[4]]
    assert t.read_row(Table.CAM, 1) == [0, 0]
    assert all(t.read_row(Table.CAM, r) == [0, 0] for r in range(5, t.cam_entries))
    t.write_row(Table.CAM, 1, CamEntry(5, 0, 0).words())
    with pytest.raises(T2tError, match="Order Book ID 9: rows 1 and 2 take the same type"):
        t.write_cam([CamEntry(9, 0, 0), CamEntry(9, 0, 1), CamEntry(9, 1, 1)], [a, e, e])
    assert CamEntry.from_words(t.read_row(Table.CAM, 1)).order_book_id == 5  # nothing written
    with pytest.raises(T2tError, match="64 rows"):
        t.write_cam([None] * 65, [0] * 65)


def test_the_observer_sees_every_record_with_the_frame_it_sent() -> None:
    card = Card(credits=1)
    assert card.model.t2t is not None
    seen: list[tuple[Reason, int | None]] = []
    card.model.t2t.observer = lambda record, sent: seen.append((record.reason, sent))
    card.model.t2t.log_head = 128  # the ring is full: the records are dropped, still observed
    card.feed(add(), bad=True)  # poisoned: frame 0
    card.feed(add())  # committed: frame 1
    card.feed(add())  # out of credit: nothing sent
    assert seen == [(Reason.POISON_FCS, 0), (Reason.COMMITTED, 1), (Reason.NO_CREDIT, None)]
    assert card.t2t.counters()[Reason.LOG_DROP] == 3
