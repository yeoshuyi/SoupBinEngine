"""Tests of the MoldUDP64, ITCH, OUCH and SoupBinTCP codecs."""

from __future__ import annotations

import pytest

from sw.proto import itch, moldudp64, ouch, soupbintcp
from sw.proto.codec import UnknownMessage
from sw.proto.model import Value
from sw.proto.moldudp64 import MoldError, Packet

ADD: dict[str, Value] = {
    "timestamp_ns": 123,
    "order_id": 99,
    "order_book_id": 0xDEADBEEF,
    "side": "B",
    "order_book_position": 1,
    "quantity": 10,
    "price": None,
    "order_attributes": 0,
    "lot_type": 2,
    "ranking_time": 5,
}


def test_mold_packet_round_trip() -> None:
    packet = Packet("SESSION001", 1000, (b"abc", b"", b"x" * 300))
    raw = packet.encode()
    assert raw[:10] == b"SESSION001"
    assert int.from_bytes(raw[10:18], "big") == 1000
    assert int.from_bytes(raw[18:20], "big") == 3
    assert Packet.decode(raw) == packet
    assert packet.next_sequence == 1003


def test_mold_heartbeat_and_end_of_session() -> None:
    heartbeat = Packet("S", 7)
    assert Packet.decode(heartbeat.encode()) == heartbeat and heartbeat.next_sequence == 7
    end = Packet("S", 7, end_of_session=True)
    raw = end.encode()
    assert raw[18:20] == b"\xff\xff"
    assert Packet.decode(raw) == end
    with pytest.raises(MoldError):
        Packet("S", 7, (b"m",), end_of_session=True).encode()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"short", "shorter than the header"),
        (Packet("S", 1, (b"ab",)).encode()[:-1], "past the end"),
        (Packet("S", 1, (b"ab",)).encode() + b"\0", "after the last message"),
        (Packet("S", 1, (b"ab",)).encode()[:20], "ends before message 0"),
        (Packet("S", 1, end_of_session=True).encode() + b"\0", "trailing bytes"),
    ],
)
def test_mold_rejects_malformed_packets(raw: bytes, message: str) -> None:
    with pytest.raises(MoldError, match=message):
        Packet.decode(raw)


def test_mold_request_round_trip() -> None:
    raw = moldudp64.encode_request("SESSION001", 55, 10)
    assert len(raw) == 20
    assert moldudp64.decode_request(raw) == ("SESSION001", 55, 10)
    with pytest.raises(MoldError):
        moldudp64.decode_request(raw + b"\0")


def test_itch_decode_by_type() -> None:
    raw = itch.encode("add_order", ADD)
    assert raw[0:1] == b"A" and len(raw) == 45
    msg = itch.decode(raw)
    assert msg.name == "add_order"
    assert msg["price"] is None
    assert msg.number("order_book_id") == 0xDEADBEEF
    assert msg.text("side") == "B"
    with pytest.raises(TypeError):
        msg.number("price")
    assert itch.decode(raw + b"later").values == msg.values, "fields added later are ignored"
    with pytest.raises(ValueError, match="needs 45"):
        itch.decode(raw[:-1])
    with pytest.raises(UnknownMessage):
        itch.decode(b"~" + raw[1:])


def test_ouch_enter_order() -> None:
    values: dict[str, Value] = {
        "order_token": "T000000000001",
        "order_book_id": 7,
        "side": "S",
        "quantity": 5,
        "price": 12345,
        "time_in_force": 0,
        "open_close": 0,
        "client_account": "ACC",
        "customer_info": "",
        "exchange_info": "",
        "display_quantity": 0,
        "client_category": 1,
        "reserved_1": "",
    }
    raw = ouch.encode("enter_order", values)
    assert len(raw) == 114
    assert ouch.decode(raw).values == values
    assert ouch.decode(ouch.encode("cancel_order", {"order_token": "T1"})).name == "cancel_order"


TS = 34_200_000_000_123  # 09:30 and a bit, in nanoseconds
REPLIES: list[tuple[str, int, dict[str, Value]]] = [
    (
        "replace_order",
        122,
        {
            "existing_order_token": "T000000000001",
            "replacement_order_token": "T000000000002",
            "quantity": 9,
            "price": -250,
            "open_close": 0,
            "client_account": "ACC",
            "customer_info": "",
            "exchange_info": "",
            "display_quantity": 0,
            "client_category": 1,
            "reserved_1": "",
        },
    ),
    (
        "order_accepted",
        139,
        {
            "timestamp": TS,
            "order_token": "T000000000001",
            "order_book_id": 7,
            "side": "B",
            "order_id": 0x0102030405060708,
            "quantity": 5,
            "price": 12345,
            "time_in_force": 0,
            "open_close": 0,
            "client_account": "ACC",
            "order_state": 1,
            "customer_info": "",
            "exchange_info": "",
            "pre_trade_quantity": 5,
            "display_quantity": 0,
            "client_category": 1,
            "reserved_1": "",
        },
    ),
    ("order_rejected", 27, {"timestamp": TS, "order_token": "T9", "reject_code": -4}),
    (
        "order_canceled",
        37,
        {
            "timestamp": TS,
            "order_token": "T1",
            "order_book_id": 7,
            "side": "S",
            "order_id": 3,
            "reason": 1,
        },
    ),
    (
        "order_executed",
        54,
        {
            "timestamp": TS,
            "order_token": "T1",
            "order_book_id": 7,
            "traded_quantity": 2,
            "trade_price": 12340,
            "execution_number": 77,
            "match_group_number": 5,
            "deal_source": 1,
            "match_attributes": 0,
        },
    ),
]


@pytest.mark.parametrize(("name", "length", "values"), REPLIES, ids=[r[0] for r in REPLIES])
def test_ouch_replace_and_server_messages(name: str, length: int, values: dict[str, Value]) -> None:
    raw = ouch.encode(name, values)
    assert len(raw) == length
    assert ouch.decode(raw).name == name and ouch.decode(raw).values == values
    if "timestamp" in values:
        assert (
            raw[1:9] == TS.to_bytes(8, "big")
            and raw[9:11] == str(values["order_token"])[:2].encode()
        )


def test_ouch_type_bytes() -> None:
    assert {m.name: m.type for m in ouch.PROTOCOL.messages if m.type} == {
        "enter_order": "O",
        "cancel_order": "X",
        "replace_order": "U",
        "order_accepted": "A",
        "order_rejected": "J",
        "order_canceled": "C",
        "order_executed": "E",
    }
    executed = ouch.encode("order_executed", dict(REPLIES[-1][2]))
    assert executed[23:27] == (7).to_bytes(4, "big") and executed[35:39] == (12340).to_bytes(
        4, "big"
    )


def test_soupbin_packets_and_stream_reassembly() -> None:
    login = soupbintcp.encode(
        "login_request",
        {
            "username": "USER01",
            "password": "secret",
            "requested_session": "",
            "requested_sequence_number": 1,
        },
    )
    assert len(login) == 2 + 47 and login[2:3] == b"L"
    order = ouch.encode("cancel_order", {"order_token": "T1"})
    data = soupbintcp.encode("unsequenced_data", payload=order)
    heartbeat = soupbintcp.encode("client_heartbeat")
    assert heartbeat == b"\x00\x01R"
    stream = login + data + heartbeat
    reader = soupbintcp.PacketReader()
    got = []
    for i in range(0, len(stream), 3):  # arbitrary TCP segment boundaries
        got += reader.feed(stream[i : i + 3])
    assert [p.name for p in got] == ["login_request", "unsequenced_data", "client_heartbeat"]
    assert got[0]["username"] == "USER01" and got[0]["requested_sequence_number"] == 1
    assert got[1].payload == order
    assert reader.pending == 0
    with pytest.raises(ValueError, match="length prefix"):
        soupbintcp.decode(login[:-1])
