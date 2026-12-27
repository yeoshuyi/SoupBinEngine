"""Tests of the tick-to-trade block's model, risk half: KILL, the watchdog, rate limits, the
outstanding cap, auto-disarm and the gate's order."""

from __future__ import annotations

from collections.abc import Callable

from sw.flow.packet import ACK, FIN, PSH, RST, Segment, build_segment
from sw.hal.mock_t2t import GATES, Bucket
from sw.hal.t2t import ALL_ENTRIES, CamEntry, Reason, Rule, Table, word
from sw.hal.test_mock_t2t import EXCHANGE_MAC, OBID, Card, P, add
from sw.proto import itch, soupbintcp
from sw.proto.model import Value


def reasons(card: Card) -> list[Reason]:
    return [r.reason for r in card.t2t.read_log()]


def test_kill_is_sticky() -> None:
    card = Card(credits=5)
    card.t2t.kill()
    card.t2t.regs.write("kill", 0)  # a stray write
    card.t2t.regs.write("kill", word("kill", clear=1))  # clear without the key
    card.feed(add())
    assert card.t2t.killed and card.sent() == [] and reasons(card) == [Reason.KILL]
    card.t2t.unkill()
    card.feed(add())
    assert not card.t2t.killed and len(card.sent()) == 1


def test_the_watchdog_disarms_and_stops_triggers_until_kicked() -> None:
    card = Card(credits=5)
    card.t2t.regs.write("hb_timeout", 50_000)
    card.t2t.kick()
    kicked = card.model.cycles
    card.feed(add(), idle=40_000)
    assert len(card.sent()) == 1
    card.model.cycles = kicked + 60_000
    assert card.t2t.watchdog_expired and card.t2t.credit(0) == 0
    (record,) = card.t2t.read_log()[1:]
    assert (record.reason, record.entry, record.sof) == (
        Reason.WATCHDOG, ALL_ENTRIES, kicked + 50_000,
    )  # fmt: skip
    card.t2t.set_credit(0, 5)  # re-armed, but no heartbeat yet
    card.feed(add())
    assert card.sent() == [] and reasons(card) == [Reason.WATCHDOG]
    card.t2t.kick()
    card.feed(add())
    assert len(card.sent()) == 1 and not card.t2t.watchdog_expired


def test_each_flow_has_a_token_bucket() -> None:
    card = Card(credits=10)
    card.t2t.regs.write("bucket_period", 100_000)
    card.t2t.regs.update("limits", bucket_burst=2)
    for _ in range(3):
        card.feed(add(), idle=1_000)
    assert len(card.sent()) == 2 and reasons(card)[-1] == Reason.BUCKET
    assert card.t2t.bucket_level(0) == 0
    card.model.cycles += 100_000  # one token back
    assert card.t2t.bucket_level(0) == 1
    card.feed(add())
    assert len(card.sent()) == 1


def test_the_outstanding_cap_and_the_host_reporting_done() -> None:
    card = Card(credits=10)
    card.t2t.regs.update("limits", max_outstanding=2)
    for _ in range(3):
        card.feed(add())
    assert len(card.sent()) == 2 and card.t2t.outstanding(0) == 2
    assert reasons(card)[-1] == Reason.OUTSTANDING
    card.t2t.report_done(0, 1)
    card.feed(add())
    assert len(card.sent()) == 1 and card.t2t.outstanding(0) == 2
    card.t2t.report_done(0, 9)  # never below 0
    assert card.t2t.outstanding(0) == 0


def test_reporting_more_done_than_one_command_holds() -> None:
    card = Card(credits=10)
    done: list[int] = []
    write = card.t2t.regs.write

    def spy(name: str, value: int, **index: int) -> None:
        if name == "outstanding_cmd":
            done.append(value >> 8 & 0xFF)
        write(name, value, **index)

    card.t2t.regs.write = spy  # type: ignore[method-assign,assignment]
    card.t2t.report_done(0, 600)
    assert done == [255, 255, 90]


def test_the_poison_limiter() -> None:
    card = Card(credits=10, rule=Rule(price_max=0))  # speculative: every order is poisoned
    card.t2t.regs.update("limits", poison_burst=2)
    for _ in range(3):
        card.feed(add())
    sent = card.sent()
    assert len(sent) == 2 and all(poisoned for _, poisoned in sent)
    assert reasons(card) == [Reason.POISON_RULE, Reason.POISON_RULE, Reason.POISON_RATE]
    assert card.t2t.regs.read_field("risk_status", "poison_limited")
    card.t2t.regs.write("risk_status", word("risk_status", poison_limited=1))
    assert not card.t2t.regs.read_field("risk_status", "poison_limited")
    card.model.cycles += 161_130_000  # a second: a token back
    card.feed(add())
    assert len(card.sent()) == 1


def state(obid: int) -> bytes:
    values: dict[str, Value] = {"timestamp_ns": 1, "order_book_id": obid, "state_name": "CLOSED"}
    return itch.encode("order_book_state", values)


def test_an_order_book_state_message_disarms_its_book() -> None:
    card = Card(credits=5)
    card.load(OBID, Rule(), swap=False)
    card.t2t.write_row(Table.CAM, 1, CamEntry(OBID + 1, 0, 3).words())
    card.t2t.write_row(Table.RULES, 1, Rule().words())
    card.t2t.swap()
    card.t2t.set_credit(1, 3)
    card.feed(state(OBID))
    assert (card.t2t.credit(0), card.t2t.credit(1)) == (0, 3)
    (record,) = card.t2t.read_log()
    assert (record.reason, record.entry, record.flow, record.order_book_id, record.msg_type) == (
        Reason.DISARM_STATE, 0, 0, OBID, ord("O"),
    )  # fmt: skip
    card.feed(state(OBID))  # nothing armed on it any more: no event
    assert card.t2t.read_log() == []


def test_losing_lock_on_a_watched_port_disarms_everything() -> None:
    card = Card(credits=5)
    card.model.set_lock(1, False)  # SFP1 is not in disarm_ports
    assert card.t2t.credit(0) == 5
    card.model.set_lock(1, True)
    card.model.set_lock(0, False)
    assert card.t2t.credit(0) == 0 and reasons(card) == [Reason.DISARM_LINK]
    card.model.set_lock(0, True)
    card.t2t.set_credit(0, 5)
    card.t2t.regs.update("limits", disarm_ports=0b10)
    card.model.set_lock(1, False)
    assert card.t2t.credit(0) == 0


def inbound(flags: int, payload: bytes = b"", flow: int = 0) -> bytes:
    """A segment from the exchange to the card's flow."""
    segment = Segment(
        EXCHANGE_MAC, P.card_mac, P.exchange_ip, P.card_ip, P.session_ports[flow],
        P.local_ports[flow], 5000, 1000, flags, payload,
    )  # fmt: skip
    return build_segment(segment)


def test_the_end_of_an_owned_session_disarms_its_entries() -> None:
    for frame in (
        inbound(RST),
        inbound(FIN | ACK),
        inbound(
            PSH | ACK, soupbintcp.encode("server_heartbeat") + soupbintcp.encode("end_of_session")
        ),
    ):
        card = Card(credits=5)
        card.second_flow(OBID + 1)
        card.model.arrive(0, frame)
        assert (card.t2t.credit(0), card.t2t.credit(1)) == (0, 5)
        (record,) = card.t2t.read_log()
        assert (record.reason, record.entry, record.flow) == (Reason.DISARM_SESSION, 0, 0)
    card = Card(credits=5)
    card.model.arrive(0, inbound(PSH | ACK, soupbintcp.encode("server_heartbeat")))
    card.model.arrive(0, inbound(RST, flow=1))  # flow 1 is not the card's
    assert card.t2t.credit(0) == 5 and card.t2t.read_log() == []


def with_options(frame: bytes, options: bytes) -> bytes:
    """`frame` with TCP options after its 20-byte header: data offset and IPv4 length to match."""
    out = bytearray(frame[:54] + options + frame[54:])
    out[46] = (20 + len(options)) // 4 << 4 | out[46] & 0x0F
    out[16:18] = (int.from_bytes(frame[16:18], "big") + len(options)).to_bytes(2, "big")
    return bytes(out)


def test_the_session_payload_starts_after_the_tcp_options() -> None:
    timestamps = bytes.fromhex("0101080a") + bytes(8)
    eos = with_options(inbound(PSH | ACK, soupbintcp.encode("end_of_session")), timestamps)
    card = Card(credits=5)
    card.model.arrive(0, eos)
    assert card.t2t.credit(0) == 0
    (record,) = card.t2t.read_log()
    assert record.reason == Reason.DISARM_SESSION
    looks_like_eos = bytes.fromhex("00015a00")  # a length of 1, then "Z": options, not a packet
    card = Card(credits=5)
    card.model.arrive(0, with_options(inbound(PSH | ACK, b"\x00\x01H"), looks_like_eos))
    assert card.t2t.credit(0) == 5 and card.t2t.read_log() == []


def test_the_gate_order() -> None:
    card = Card(credits=1, rule=Rule(price_max=0), confirmed=True)
    card.t2t.regs.update("ctrl", arm_all=0)
    card.feed(add(price=0))  # one commit first, so the outstanding cap can bite
    card.t2t.regs.update("ctrl", arm_all=1)
    card.feed(add(price=0))
    card.sent()
    card.t2t.read_log()
    card.t2t.regs.write("hb_timeout", 10)
    card.model.cycles += 100  # the watchdog expires: credits go
    card.t2t.regs.write("hb_timeout", 1 << 30)  # and stays expired until a kick
    card.t2t.kill()
    card.t2t.regs.update("ctrl", arm_all=0)
    card.t2t.regs.update("limits", max_outstanding=1, bucket_burst=0, poison_burst=0)
    card.t2t.regs.write("bucket_period", 1 << 30)
    steps: list[Callable[[], object]] = [
        card.t2t.unkill,
        card.t2t.kick,
        lambda: card.t2t.regs.update("ctrl", arm_all=1),
        lambda: card.t2t.set_credit(0, 5),
        lambda: card.t2t.report_done(0, 1),
        lambda: card.t2t.regs.write("bucket_period", 0),  # more burst would add no tokens
        lambda: card.t2t.regs.write("poison_period", 0),
    ]
    seen = []
    for step in [lambda: None, *steps]:  # each step lifts the gate that stopped the last try
        step()
        card.feed(add(price=1))
        seen += [r.reason for r in card.t2t.read_log() if r.entry != ALL_ENTRIES]  # no events
    order = [g for g in GATES if g not in (Reason.NOT_OWNED, Reason.BAD_TEMPLATE)]
    assert seen == order[: len(seen)] and seen[-1] == Reason.RULE_MISS


def test_a_full_log_ring_counts_its_drops() -> None:
    card = Card(credits=0)
    for _ in range(130):
        card.feed(add())
    assert card.t2t.counters()[Reason.LOG_DROP] == 2


def test_an_empty_poison_limiter_raises_its_flag_without_a_poison() -> None:
    card = Card(credits=5)
    card.t2t.regs.update("limits", poison_burst=0)
    card.feed(add())
    assert card.sent() == [] and reasons(card) == [Reason.POISON_RATE]
    assert card.t2t.regs.read_field("risk_status", "poison_limited")


def test_a_link_flap_between_looks_still_disarms() -> None:
    card = Card(credits=5)
    card.model.block_lock[0] = False  # changed behind the model's back: no set_lock
    card.feed(add())  # dropped on the down port, but the block saw the loss
    card.model.block_lock[0] = True
    card.feed(add())
    assert card.sent() == [] and reasons(card) == [Reason.DISARM_LINK, Reason.NO_CREDIT]
    card = Card(credits=5)
    card.model.set_lock(0, False)
    card.model.set_lock(0, True)  # no frame in between
    assert card.t2t.credit(0) == 0


def test_turning_the_watchdog_on_late_starts_it_then() -> None:
    card = Card(credits=5)
    card.model.cycles += 1_000_000
    card.t2t.regs.write("hb_timeout", 50_000)
    assert not card.t2t.watchdog_expired and card.t2t.credit(0) == 5
    card.model.cycles += 49_999
    assert not card.t2t.watchdog_expired
    card.model.cycles += 1
    assert card.t2t.watchdog_expired


def test_raising_the_burst_after_idle_adds_no_tokens() -> None:
    card = Card(credits=10)
    card.t2t.regs.write("bucket_period", 1000)
    card.t2t.regs.update("limits", bucket_burst=2)
    card.model.cycles += 100_000  # full, at 2, the whole time
    card.t2t.regs.update("limits", bucket_burst=8)
    assert card.t2t.bucket_level(0) == 2
    card.model.cycles += 3000
    assert card.t2t.bucket_level(0) == 5
    card.t2t.regs.update("limits", bucket_burst=1)  # lowering it drops tokens at once
    assert card.t2t.bucket_level(0) == 1


def test_at_reset_a_flow_sends_at_most_50_orders_a_second() -> None:
    card = Card(credits=255)
    second = 161_130_000
    start = card.model.cycles
    while card.model.cycles - start < second:
        card.feed(add(), idle=100_000)
    sent = [seg for seg, poisoned in card.sent() if not poisoned]
    assert len(sent) in (49, 50)  # a full burst of 8, then 41 or 42 more


def test_an_order_book_state_message_names_each_entrys_flow() -> None:
    card = Card(credits=5)
    card.second_flow(OBID)  # entry 1, on flow 1, armed on the same book
    card.feed(state(OBID))
    assert [(r.entry, r.flow) for r in card.t2t.read_log()] == [(0, 0), (1, 1)]


def test_a_bucket_ignores_a_look_from_before_its_stamp() -> None:
    bucket = Bucket()
    assert bucket.refill(1000, 100, 4) == 4
    bucket.take(100)
    assert bucket.refill(900, 100, 4) == 3
    assert bucket.refill(1100, 100, 4) == 4


def test_a_new_bucket_period_counts_from_the_next_token() -> None:
    bucket = Bucket()
    bucket.refill(0, 10, 4)
    bucket.take(10)
    bucket.take(10)  # 2 left; the wait for the next token started at 0, under period 10
    assert bucket.refill(3, 5, 4) == 2, "period 5 from cycle 3: the wait under way keeps 10"
    assert bucket.refill(9, 5, 4) == 2
    assert bucket.refill(10, 5, 4) == 3
    assert bucket.refill(14, 5, 4) == 3
    assert bucket.refill(15, 5, 4) == 4, "the next wait is the new period"
    bucket.take(5)
    assert bucket.refill(19, 1000, 4) == 3, "taken from full at 15: that wait is under 5"
    assert bucket.refill(20, 1000, 4) == 4


def test_a_bucket_turned_on_with_room_gains_at_once() -> None:
    bucket = Bucket()
    assert bucket.refill(0, 0, 4) == 4  # no limit: full
    assert bucket.refill(10, 10, 8) == 5, "turned on with a higher burst: a token at once"
    assert bucket.refill(19, 10, 8) == 5
    assert bucket.refill(20, 10, 8) == 6


def test_the_risk_gates_see_the_cycle_before_fire() -> None:
    card = Card(credits=5)
    card.feed(add())
    (first,) = card.t2t.read_log()
    card.sent()
    for before_fire, through in ((0, True), (1, False)):  # the watchdog expires this long before
        card.t2t.regs.write("hb_timeout", 50_000)
        card.t2t.kick()  # the frame starts `idle` cycles after the kick, and fires `fire` later
        card.feed(add(), idle=50_000 + before_fire - first.fire)
        assert (len(card.sent()) == 1) is through, before_fire
        last = card.t2t.read_log()[-1]
        assert last.reason == (Reason.COMMITTED if through else Reason.WATCHDOG)
        assert card.t2t.credit(0) == 0 and last.credit == 0, "the expiry cleared the credits"
        card.t2t.regs.write("hb_timeout", 0)
        card.t2t.kick()
        card.t2t.set_credit(0, 5)


def test_a_poison_token_comes_back_a_period_after_the_orders_last_beat() -> None:
    for late, through in ((0, True), (-1, False)):
        card = Card(credits=10, rule=Rule(price_max=0))  # every order is poisoned
        card.t2t.regs.write("poison_period", 1_000)
        card.t2t.regs.update("limits", poison_burst=1)
        card.feed(add())
        (first,) = card.t2t.read_log()
        back = first.sof + first.order_end + 1_000  # the token's cycle
        idle = back - card.model.cycles - first.fire + 1 + late  # the gates look at fire - 1
        card.feed(add(), idle=idle)
        assert reasons(card)[-1] == (Reason.POISON_RULE if through else Reason.POISON_RATE)


def test_a_flow_not_built_reads_a_full_bucket() -> None:
    """The card has no bucket for a flow it doesn't build; its read-back is the burst."""
    card = Card(credits=10)  # two flows built
    card.t2t.regs.write("bucket_period", 3_000_000)
    card.t2t.regs.update("limits", bucket_burst=2)
    card.t2t.regs.update("limits", bucket_burst=8)
    assert card.t2t.bucket_level(2) == 8
    assert card.t2t.bucket_level(0) == 2  # a built flow keeps its level
