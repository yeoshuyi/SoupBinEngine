"""Tests of the console's capture: decoding, TCP reassembly, the ring, filters and pcap."""

from __future__ import annotations

from pathlib import Path

import pytest

from sw.apps.console.capture import Capture, Filter
from sw.apps.console.runtime import Config, Runtime
from sw.flow.packet import ACK, PSH, SYN, Segment, build_segment
from sw.pktio import pcap
from sw.pktio.profile import Profile
from sw.proto import ouch, soupbintcp
from sw.proto.model import Value

P = Profile()
MAC_A, MAC_B = bytes.fromhex("020000000001"), bytes.fromhex("020000000002")


def segment(seq: int, payload: bytes = b"", flags: int = PSH | ACK) -> bytes:
    return build_segment(
        Segment(MAC_A, MAC_B, P.card_ip, P.exchange_ip, 40000, 4000, seq, 1, flags, payload)
    )


def enter(token: int, price: int) -> bytes:
    values: dict[str, Value] = {
        "order_token": f"{token:014d}", "order_book_id": 7, "side": "B", "quantity": 1,
        "price": price, "time_in_force": 0, "open_close": 0, "client_account": "",
        "customer_info": "", "exchange_info": "", "display_quantity": 0, "client_category": 0,
        "reserved_1": "",
    }  # fmt: skip
    order = ouch.encode("enter_order", values)
    return soupbintcp.encode("unsequenced_data", payload=order)


def lab_capture() -> tuple[Runtime, Capture]:
    rt = Runtime(Config(seed=3))
    rt.run(3)
    return rt, rt.capture


def test_the_lab_traffic_decodes_down_to_its_messages() -> None:
    rt, cap = lab_capture()
    rows = cap.rows(limit=10**6)
    protocols = {r.protocol for r in rows}
    assert {"itch", "ouch", "soupbintcp", "tcp"} <= protocols
    assert {r.direction for r in rows} == {"to_card", "from_card", "to_host"}
    assert not rt.lab.captured and rt.cable_frames == len([r for r in rows if r.source == "cable"])
    secret = rt.config.accounts[0].password
    logins = [r for r in rows if "login_request" in r.summary]
    assert logins and all(dict(f for la in r.layers for f in la.fields)["password"] == "*****"
                          and secret not in str(r.to_dict()["layers"]) for r in logins)  # fmt: skip
    adds = [r for r in rows if r.protocol == "itch" and "add_order" in r.summary]
    assert adds and all(r.books for r in adds) and "side=" in adds[0].summary
    assert [la.name for la in adds[0].layers][:4] == ["Ethernet", "IPv4", "UDP", "MoldUDP64"]
    accepted = [r for r in rows if "order_accepted" in r.summary and r.source == "cable"]
    assert accepted and all(r.direction == "to_card" and r.books for r in accepted)
    copies = [r for r in rows if "order_accepted" in r.summary and r.source == "host"]
    assert len(copies) == len(accepted)  # the host sees what the card received


def test_filters_and_the_cursor() -> None:
    _, cap = lab_capture()
    ouch_rows = cap.rows(limit=10**6, match=Filter(protocol="ouch"))
    assert ouch_rows and all(r.protocol == "ouch" for r in ouch_rows)
    book9 = cap.rows(limit=10**6, match=Filter(book=9))
    assert book9 and all(9 in r.books for r in book9)
    sent = cap.rows(limit=10**6, match=Filter(direction="from_card", flow=":4000"))
    assert all(r.direction == "from_card" and ":4000" in r.flow for r in sent)
    first = cap.rows(limit=5)
    assert [r.index for r in first] == [1, 2, 3, 4, 5]
    assert [r.index for r in cap.rows(after=5, limit=2)] == [6, 7]
    assert [r.index for r in cap.last(2)] == [cap.total - 1, cap.total]
    assert cap.last(0) == []
    row = first[0].to_dict()
    assert row["hex"] == first[0].frame.hex() and row["length"] == len(first[0].frame)


def test_the_ring_keeps_the_latest_and_counts_them_all() -> None:
    cap = Capture(P.feed_udp_port, size=3)
    for i in range(5):
        cap.add(i, "cable", "from_card", segment(1000 + i, flags=ACK))
    assert cap.total == 5 and [r.index for r in cap.rows()] == [3, 4, 5]


def test_packets_split_over_segments_or_sharing_one_are_decoded_whole() -> None:
    cap = Capture(P.feed_udp_port)
    a, b, c = enter(1, 990), enter(2, 991), enter(3, 992)
    cap.add(0, "cable", "from_card", segment(99, flags=SYN))
    rows = [
        cap.add(1, "cable", "from_card", segment(100, a + b[:5])),  # one and a piece
        cap.add(2, "cable", "from_card", segment(100 + len(a) + 5, b[5:] + c)),  # the rest, and one
        cap.add(3, "cable", "from_card", segment(100, a + b[:5])),  # sent again: nothing new
    ]
    assert rows[0].protocol == "ouch" and rows[0].summary.count("enter_order") == 1
    assert (
        rows[1].summary.count("enter_order") == 2
        and "order_token=00000000000003" in rows[1].summary
    )
    assert rows[2].protocol == "tcp" and any(
        ("note", "retransmission") in la.fields for la in rows[2].layers
    )


def test_a_gap_or_a_stream_joined_midway_starts_again_at_a_segment() -> None:
    cap = Capture(P.feed_udp_port)
    a, b = enter(1, 990), enter(2, 991)
    joined = cap.add(0, "cable", "from_card", segment(5000, a))  # no SYN seen
    assert joined.protocol == "ouch"
    gap = cap.add(1, "cable", "from_card", segment(5000 + len(a) + 100, b))  # 100 bytes lost
    assert gap.protocol == "ouch" and any(("note", "gap: stream restarted") in la.fields
                                          for la in gap.layers)  # fmt: skip
    junk = cap.add(2, "cable", "from_card", segment(5000 + len(a) + 100 + len(b), b"\x00\x01Z"))
    assert junk.protocol in ("tcp", "soupbintcp")


def test_frames_that_are_not_ours_still_get_a_row() -> None:
    cap = Capture(P.feed_udp_port)
    assert cap.add(0, "host", "to_host", b"\x01\x02").protocol == "other"
    bad_mold = cap.add(1, "cable", "to_card", udp_frame(P.feed_udp_port, b"short"))
    assert bad_mold.protocol == "udp" and "error" in dict(bad_mold.layers[-1].fields)
    other = cap.add(2, "cable", "to_card", udp_frame(9, b"hello"))
    assert other.protocol == "udp" and other.flow.endswith(":9")


def udp_frame(port: int, payload: bytes) -> bytes:
    from sw.pktio import udp

    return udp.build(udp.Datagram(MAC_A, MAC_B, P.exchange_ip, P.feed_group, 5000, port, payload))


def test_pcap_of_the_ring_reads_back(tmp_path: Path) -> None:
    _, cap = lab_capture()
    path = tmp_path / "c.pcap"
    path.write_bytes(cap.pcap(Filter(protocol="itch")))
    records = list(pcap.read(path))
    itch_rows = cap.rows(limit=10**6, match=Filter(protocol="itch"))
    assert [r.frame for r in records] == [r.frame for r in itch_rows]
    assert records[0].time_ns == itch_rows[0].time_ns


def test_follow_renumbers_the_rows_already_there_once() -> None:
    cap = Capture(P.feed_udp_port)
    cap.add(0, "cable", "from_card", segment(1, flags=ACK))
    cap.follow(100)
    cap.add(1, "cable", "from_card", segment(2, flags=ACK))
    assert [r.index for r in cap.rows()] == [101, 102] and cap.total == 102
    with pytest.raises(ValueError, match="once"):
        cap.follow(500)


def test_a_resent_segment_with_new_bytes_decodes_only_the_new() -> None:
    cap = Capture(P.feed_udp_port)
    a, b = enter(1, 990), enter(2, 991)
    cap.add(0, "cable", "from_card", segment(99, flags=SYN))
    cap.add(1, "cable", "from_card", segment(100, a))
    both = cap.add(2, "cable", "from_card", segment(100, a + b))  # a again, then b
    assert both.summary.count("enter_order") == 1 and "order_token=00000000000002" in both.summary


def test_bytes_lost_mid_packet_drop_the_piece_held() -> None:
    cap = Capture(P.feed_udp_port)
    a, b, c = enter(1, 990), enter(2, 991), enter(3, 992)
    cap.add(0, "cable", "from_card", segment(99, flags=SYN))
    cap.add(1, "cable", "from_card", segment(100, a + b[:5]))  # holds 5 bytes of b
    after = cap.add(2, "cable", "from_card", segment(100 + len(a) + len(b) + 7, c))  # b's rest lost
    assert after.protocol == "ouch" and "order_token=00000000000003" in after.summary
