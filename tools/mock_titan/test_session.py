"""Tests of the lab exchange's SoupBinTCP/OUCH order server."""

from __future__ import annotations

from sw.book.market import MarketBook
from sw.proto import itch, ouch, soupbintcp
from sw.proto.codec import Decoded
from sw.proto.model import Value
from tools.mock_titan.engine import CancelReason, InstrumentSpec, RejectCode
from tools.mock_titan.exchange import Account, Exchange, ServerSession, State
from tools.mock_titan.publisher import NS_PER_SECOND

SPECS = [InstrumentSpec(7, "SIMA", partition=0), InstrumentSpec(9, "SIMB", partition=1)]
ACCOUNTS = [Account("CARD01", "pw", 0), Account("BOT001", "pw", 0), Account("CARD02", "pw", 1)]
T0 = 1_798_675_200 * NS_PER_SECOND


def exchange(**kw: int) -> Exchange:
    ex = Exchange(SPECS, ACCOUNTS, **kw)  # type: ignore[arg-type]
    ex.start(T0)
    return ex


def login(user: str = "CARD01", password: str = "pw", session: str = "", seq: int = 0) -> bytes:
    values: dict[str, Value] = {
        "username": user,
        "password": password,
        "requested_session": session,
        "requested_sequence_number": seq,
    }
    return soupbintcp.encode("login_request", values)


def order(
    token: str, obid: int = 7, side: str = "B", qty: int = 10, price: int = 100, tif: int = 0
) -> bytes:
    values: dict[str, Value] = {
        "order_token": token,
        "order_book_id": obid,
        "side": side,
        "quantity": qty,
        "price": price,
        "time_in_force": tif,
        "open_close": 0,
        "client_account": "",
        "customer_info": "",
        "exchange_info": "",
        "display_quantity": 0,
        "client_category": 1,
        "reserved_1": "",
    }
    return soupbintcp.encode("unsequenced_data", payload=ouch.encode("enter_order", values))


def packets(s: ServerSession) -> list[Decoded]:
    return soupbintcp.PacketReader().feed(s.take())


def replies(s: ServerSession) -> list[Decoded]:
    """The OUCH messages in the session's sequenced data."""
    return [ouch.decode(p.payload) for p in packets(s) if p.name == "sequenced_data"]


def open_session(ex: Exchange, user: str = "CARD01", partition: int = 0) -> ServerSession:
    s = ex.connect(partition)
    s.receive(T0, login(user))
    assert [p.name for p in packets(s)] == ["login_accepted"]
    return s


def test_login_order_and_market_data() -> None:
    ex = exchange()
    s = ex.connect(0)
    s.receive(T0, login())
    got = packets(s)
    assert got[0].name == "login_accepted"
    assert got[0].values == {"session": "SIM0000001", "sequence_number": 1}
    s.receive(T0 + 1, order("T1"))
    (accepted,) = replies(s)
    assert accepted.name == "order_accepted" and accepted.values["order_state"] == 1
    assert accepted.values["order_token"] == "T1" and accepted.values["timestamp"] == (T0 + 1) % (
        86_400 * NS_PER_SECOND
    )
    book = MarketBook()
    for p in ex.publisher.flush():
        book.on_datagram(p.encode())
    assert [(lv.price, lv.quantity) for lv in book.book(7).depth("B")] == [(100, 10)]


def test_login_rejects() -> None:
    ex = exchange()
    cases = [
        (0, login(password="no"), "A"),
        (1, login(), "A"),  # CARD01 belongs to partition 0
        (0, login("NOBODY"), "A"),
        (0, login(session="OTHER00001"), "S"),
    ]
    for partition, request, code in cases:
        s = ex.connect(partition)
        s.receive(T0, request)
        assert [(p.name, p.values) for p in packets(s)] == [
            ("login_rejected", {"reject_reason_code": code})
        ]
        assert s.closed
    open_session(ex)
    second = ex.connect(0)
    second.receive(T0, login())
    assert packets(second)[0].values == {"reject_reason_code": "S"}  # already logged in
    assert ex.stats.login_rejects == 5 and ex.stats.logins == 1


def test_fills_reach_both_owners_and_the_feed() -> None:
    ex = exchange()
    card, bot = open_session(ex), open_session(ex, "BOT001")
    bot.receive(T0 + 1, order("S1", side="S", qty=10, price=100))
    card.receive(T0 + 2, order("B1", side="B", qty=4, price=101, tif=3))
    card_msgs = replies(card)
    assert [m.name for m in card_msgs] == ["order_accepted", "order_executed"]
    assert card_msgs[0].values["order_state"] == 2  # an IOC never rests
    bot_msgs = replies(bot)
    assert [m.name for m in bot_msgs] == ["order_accepted", "order_executed"]
    assert bot_msgs[1].values["traded_quantity"] == 4 and bot_msgs[1].values["trade_price"] == 100
    assert ex.engine.position("CARD01", 7).quantity == 4
    names = [n for p in ex.publisher.flush() for n in (itch_name(m) for m in p.messages)]
    assert names[-2:] == ["add_order", "order_executed"]


def itch_name(raw: bytes) -> str:
    return itch.decode(raw).name


def test_duplicate_tokens_and_replace() -> None:
    ex = exchange()
    s = open_session(ex)
    s.receive(T0, order("T1"))
    s.receive(T0, order("T1"))
    msgs = replies(s)
    assert msgs[-1].name == "order_rejected"
    assert msgs[-1].values["reject_code"] == RejectCode.DUPLICATE_TOKEN
    assert ex.stats.duplicate_tokens == 1
    replace: dict[str, Value] = {
        "existing_order_token": "T1",
        "replacement_order_token": "T2",
        "quantity": 20,
        "price": 99,
        "open_close": 0,
        "client_account": "",
        "customer_info": "",
        "exchange_info": "",
        "display_quantity": 0,
        "client_category": 1,
        "reserved_1": "",
    }
    s.receive(
        T0, soupbintcp.encode("unsequenced_data", payload=ouch.encode("replace_order", replace))
    )
    msgs = replies(s)
    assert [m.name for m in msgs] == ["order_canceled", "order_accepted"]
    assert (
        msgs[0].values["reason"] == CancelReason.REPLACED and msgs[1].values["order_token"] == "T2"
    )
    cancel = ouch.encode("cancel_order", {"order_token": "T2"})
    s.receive(T0, soupbintcp.encode("unsequenced_data", payload=cancel))
    assert [m.name for m in replies(s)] == ["order_canceled"]
    assert ex.engine.books[7].depth("B") == []


def test_the_throttle() -> None:
    ex = exchange(throttle=5)
    s = open_session(ex)
    for i in range(7):
        s.receive(T0 + i, order(f"T{i}", price=90 + i))
    msgs = replies(s)
    assert [m.name for m in msgs] == ["order_accepted"] * 5 + ["order_rejected"] * 2
    assert msgs[-1].values["reject_code"] == RejectCode.THROTTLED
    assert ex.stats.throttle_breaches == 2
    s.receive(T0 + 6 + NS_PER_SECOND, order("T9"))  # every attempt has left the window
    assert [m.name for m in replies(s)] == ["order_accepted"]


def test_heartbeats_timeout_cancel_on_disconnect_and_replay() -> None:
    ex = exchange()
    s = open_session(ex)
    s.receive(T0, order("T1"))
    s.poll(T0 + NS_PER_SECOND // 2)
    assert [p.name for p in packets(s)] == ["sequenced_data"]
    s.poll(T0 + NS_PER_SECOND // 2 + NS_PER_SECOND)
    assert [p.name for p in packets(s)] == ["server_heartbeat"]
    s.receive(T0 + 2 * NS_PER_SECOND, soupbintcp.encode("client_heartbeat"))
    s.poll(T0 + 17 * NS_PER_SECOND)
    assert not s.closed  # 15 s of silence is allowed
    s.poll(T0 + 17 * NS_PER_SECOND + 1)
    assert s.closed and s.reason == "client timeout" and ex.stats.timeouts == 1
    assert ex.engine.books[7].depth("B") == []  # canceled on disconnect
    again = ex.connect(0)
    again.receive(T0 + 18 * NS_PER_SECOND, login(seq=1))
    got = packets(again)
    assert got[0].values["sequence_number"] == 1
    assert [ouch.decode(p.payload).name for p in got[1:]] == ["order_accepted", "order_canceled"]
    third = ex.connect(0)
    again.receive(T0 + 19 * NS_PER_SECOND, soupbintcp.encode("logout_request"))
    assert again.closed and again.reason == "logout"
    third.receive(T0 + 20 * NS_PER_SECOND, login())
    assert [(p.name, p.values["sequence_number"]) for p in packets(third)] == [
        ("login_accepted", 3)
    ]


def test_a_stream_in_one_byte_pieces_and_bad_clients() -> None:
    ex = exchange()
    s = ex.connect(0)
    for b in login() + order("T1"):
        s.receive(T0, bytes([b]))
    assert [p.name for p in packets(s)] == ["login_accepted", "sequenced_data"]
    early = ex.connect(0)
    early.receive(T0, order("T2"))
    assert early.closed and ex.stats.malformed == 1
    s.receive(T0, soupbintcp.encode("unsequenced_data", payload=b"~junk"))
    assert not s.closed and ex.stats.malformed == 2


def test_end_of_day() -> None:
    ex = exchange()
    s = open_session(ex)
    bot = open_session(ex, "BOT001")
    waiting = ex.connect(0)  # connected, never logged in
    s.receive(T0, order("T1"))
    bot.receive(T0, order("S1", side="S", price=120))
    replies(s)
    last = ex.end_of_day(T0 + 5)
    got = packets(s)
    assert [p.name for p in got] == ["sequenced_data", "end_of_session"]
    assert ouch.decode(got[0].payload).values["reason"] == CancelReason.SESSION_END
    assert s.state is State.CLOSED and bot.closed and waiting.closed
    assert ex.engine.orders == {}
    names = [itch.decode(m).name for p in last for m in p.messages]
    assert names[-3:] == ["order_delete", "order_delete", "system_event"]
    assert last[-1].end_of_session


def test_throttled_cancels_server_types_and_unexpected_packets() -> None:
    ex = exchange(throttle=2)
    s = open_session(ex)
    s.receive(T0, order("T1") + order("T2"))
    cancel = soupbintcp.encode(
        "unsequenced_data", payload=ouch.encode("cancel_order", {"order_token": "T1"})
    )
    s.receive(T0 + 1, cancel)
    assert [m.name for m in replies(s)] == ["order_accepted", "order_accepted"]  # cancel dropped
    assert ex.stats.throttle_breaches == 1 and len(ex.engine.orders) == 2
    server_type = ouch.encode(
        "order_rejected", {"timestamp": 0, "order_token": "X", "reject_code": 1}
    )
    s.receive(T0 + 2, soupbintcp.encode("unsequenced_data", payload=server_type))
    assert ex.stats.malformed == 1 and ex.stats.orders == 3 and not s.closed
    s.receive(T0 + 3, soupbintcp.encode("login_request", {"username": "CARD01", "password": "pw",
              "requested_session": "", "requested_sequence_number": 0}))  # fmt: skip
    assert s.closed and s.reason == "unexpected login_request"
    assert ex.engine.orders == {}  # canceled on disconnect


def test_good_packets_before_a_bad_one_are_handled() -> None:
    ex = exchange()
    s = open_session(ex)
    s.receive(T0, order("T1") + b"\x00\x01~")
    assert ex.stats.orders == 1 and s.closed and ex.stats.malformed == 1
    assert ex.engine.orders == {}  # rested, then canceled on disconnect
    names = [itch.decode(m).name for p in ex.publisher.flush() for m in p.messages]
    assert names[-2:] == ["add_order", "order_delete"]


def test_sessions_without_cancel_on_disconnect_and_odd_logins() -> None:
    ex = Exchange(SPECS, ACCOUNTS, cancel_on_disconnect=False)
    ex.start(T0)
    s = open_session(ex)
    s.receive(T0, order("T1"))
    s.receive(T0, soupbintcp.encode("logout_request"))
    assert len(ex.engine.orders) == 1  # left on the book
    again = ex.connect(0)
    again.receive(T0 + 1, login(seq=99))  # past the end: the next message
    assert packets(again)[0].values["sequence_number"] == 2
    silent = ex.connect(0, now_ns=T0)
    silent.poll(T0 + 16 * NS_PER_SECOND)
    assert silent.closed and silent.reason == "client timeout"


def test_replies_reach_an_owner_with_no_open_session_by_replay() -> None:
    ex = Exchange(SPECS, ACCOUNTS, cancel_on_disconnect=False)
    ex.start(T0)
    bot = open_session(ex, "BOT001")
    bot.receive(T0, order("S1", side="S", qty=10, price=100))
    bot.receive(T0, soupbintcp.encode("logout_request"))
    card = open_session(ex)
    card.receive(T0 + 1, order("B1", qty=4, price=100, tif=3))
    assert [m.name for m in replies(card)] == ["order_accepted", "order_executed"]
    back = ex.connect(0)
    back.receive(T0 + 2, login("BOT001", seq=2))
    got = packets(back)
    assert got[0].values["sequence_number"] == 2
    assert [ouch.decode(p.payload).name for p in got[1:]] == ["order_executed"]
