"""Tests of the console's capture: decoding, TCP reassembly, the ring, filters and pcap."""

from __future__ import annotations

from pathlib import Path

import pytest

from sw.apps.console.capture import MAX_PARTS, MAX_STREAMS, PASSWORD, Capture, Decoder, Filter
from sw.apps.console.runtime import Config, Runtime
from sw.flow.packet import ACK, FIN, PSH, RST, SYN, Segment, build_segment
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
    assert not rt.venue.captured and rt.cable_frames == len(
        [r for r in rows if r.source == "cable"]
    )
    password = rt.config.accounts[0].password
    width = PASSWORD.stop - PASSWORD.start
    secret = password.ljust(width)  # as on the wire: two bytes alone turn up by chance
    logins = [r for r in rows if "login_request" in r.summary]
    assert logins and all(dict(f for la in r.layers for f in la.fields)["password"] == "*****"
                          for r in logins)  # fmt: skip
    assert secret.encode() not in b"".join(r.frame for r in rows)
    assert secret.encode().hex() not in str([r.to_dict() for r in rows])
    assert secret.encode() not in cap.pcap()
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


def login(password: str = "hunter2") -> bytes:
    return soupbintcp.encode(
        "login_request",
        {"username": "CARD01", "password": password, "requested_session": "",
         "requested_sequence_number": 1},
    )  # fmt: skip


def opened(cap: Capture, seq: int = 99) -> None:
    cap.add(0, "cable", "from_card", segment(seq, flags=SYN))


def test_a_login_split_over_frames_has_its_password_blanked_in_both() -> None:
    cap = Capture(P.feed_udp_port)
    opened(cap)
    raw = login()
    first = cap.add(1, "cable", "from_card", segment(100, raw[:12]))  # 3 bytes of the password
    second = cap.add(2, "cable", "from_card", segment(112, raw[12:]))
    assert "login_request" in second.summary
    kept = [r.frame for r in cap.rows()]
    assert all(b"hunter" not in f and b"ter2" not in f for f in kept)
    assert kept[1].count(b"*") == 3 and kept[2].count(b"*") == 7  # the field is 10 wide
    assert first.frame.count(b"hun") == 1  # the row given back was made before the login ended
    for i in range(50):
        cap.add(3 + i, "cable", "from_card", segment(100 + len(raw) + i * len(raw), raw))
    (stream,) = cap._decoders["cable"]._streams.values()
    assert not stream.held and len(stream.parts) <= 1  # nothing kept for packets done with


def test_a_poisoned_segment_stays_out_of_the_stream() -> None:
    cap = Capture(P.feed_udp_port)
    opened(cap)
    poisoned = cap.add(1, "cable", "from_card", segment(100, enter(1, 990)), bad=True)
    real = cap.add(2, "cable", "from_card", segment(100, enter(2, 991)))  # the same SEQ
    assert poisoned.bad and "order_token=00000000000001" in poisoned.summary
    assert any(("note", "bad FCS: not part of the stream") in la.fields for la in poisoned.layers)
    assert real.protocol == "ouch" and "order_token=00000000000002" in real.summary


def test_sequence_numbers_wrap_and_rst_or_fin_end_a_stream() -> None:
    cap = Capture(P.feed_udp_port)
    a, b = enter(1, 990), enter(2, 991)
    opened(cap, 2**32 - 10)
    assert cap.add(1, "cable", "from_card", segment(2**32 - 9, a)).protocol == "ouch"
    wrapped = (2**32 - 9 + len(a)) % 2**32
    assert "00000000000002" in cap.add(2, "cable", "from_card", segment(wrapped, b)).summary
    assert cap.add(3, "cable", "from_card", segment(wrapped, b)).protocol == "tcp"  # resent
    cap.add(4, "cable", "from_card", segment(5, flags=RST | ACK))
    assert cap.add(5, "cable", "from_card", segment(wrapped, b)).protocol == "ouch"  # not a resend
    cap.add(6, "cable", "from_card", segment(1, flags=RST | ACK))
    assert cap.add(5, "cable", "from_card", segment(777, a)).protocol == "ouch"  # joined anew
    cap.add(6, "cable", "from_card", segment(777 + len(a), b"", flags=FIN | ACK))
    assert cap.add(7, "cable", "from_card", segment(777, a)).protocol == "ouch"  # not a resend


def test_the_streams_followed_are_bounded() -> None:
    decoder = Decoder(P.feed_udp_port)
    for port in range(MAX_STREAMS + 50):
        frame = build_segment(
            Segment(MAC_A, MAC_B, P.card_ip, P.exchange_ip, port, 4000, 1, 1, SYN, b"")
        )
        decoder.decode(port, 0, "cable", "from_card", frame)
    assert len(decoder._streams) == MAX_STREAMS


def test_malformed_headers_get_a_row_with_the_error() -> None:
    cap = Capture(P.feed_udp_port)
    good = bytearray(segment(100, enter(1, 990)))
    short_ip = bytearray(good)
    short_ip[14] = 0x44  # a 16-byte IPv4 header
    assert "header 16 bytes" in str(cap.add(0, "cable", "from_card", bytes(short_ip)).layers)
    short_tcp = bytearray(good)
    short_tcp[14 + 20 + 12] = 0x20  # an 8-byte TCP header
    row = cap.add(1, "cable", "from_card", bytes(short_tcp))
    assert row.protocol == "tcp" and "data offset 8" in str(row.layers)
    fragment = bytearray(good)
    fragment[14 + 6] = 0x20  # more fragments
    assert "fragment" in str(cap.add(2, "cable", "from_card", bytes(fragment)).layers)
    mold = udp_frame(P.feed_udp_port, b"\xff" * 10 + bytes(10))  # a session that is not ASCII
    assert cap.add(3, "cable", "to_card", mold).protocol == "udp"


def test_a_decoder_failure_is_a_row_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    cap = Capture(P.feed_udp_port)

    def broken(*args: object) -> None:
        raise IndexError("boom")

    monkeypatch.setattr(Decoder, "decode", broken)
    row = cap.add(0, "cable", "to_card", b"x" * 60)
    assert row.summary == "not decoded" and "IndexError: boom" in str(row.layers)
    assert cap.total == 1


def kept(cap: Capture) -> bytes:
    return b"".join(r.frame for r in cap.rows(limit=10**6)) + cap.pcap()


def test_a_resent_login_has_its_password_blanked_too() -> None:
    raw = login()
    whole = Capture(P.feed_udp_port)  # sent whole, then all of it again
    opened(whole)
    whole.add(1, "cable", "from_card", segment(100, raw))
    assert "retransmission" in str(whole.add(2, "cable", "from_card", segment(100, raw)).layers)
    more = Capture(P.feed_udp_port)  # sent again with new bytes after it
    opened(more)
    more.add(1, "cable", "from_card", segment(100, raw))
    assert (
        "enter_order"
        in more.add(2, "cable", "from_card", segment(100, raw + enter(1, 990))).summary
    )
    early = Capture(P.feed_udp_port)  # the first piece sent again before the rest came
    opened(early)
    early.add(1, "cable", "from_card", segment(100, raw[:12]))
    early.add(2, "cable", "from_card", segment(100, raw[:12]))
    early.add(3, "cable", "from_card", segment(112, raw[12:]))
    for cap in (whole, more, early):
        assert b"hun" not in kept(cap) and b"ter2" not in kept(cap)


def test_a_login_split_across_a_restart_is_blanked_in_both() -> None:
    cap = Capture(P.feed_udp_port)
    opened(cap)
    raw = login()
    cap.add(1, "cable", "from_card", segment(100, raw[:12]))
    cap.follow(1000)
    cap.add(2, "cable", "from_card", segment(112, raw[12:]))
    assert [r.index for r in cap.rows()] == [1001, 1002, 1003]
    assert b"hun" not in kept(cap) and b"ter2" not in kept(cap)


def test_a_bad_frame_resending_a_known_password_is_blanked() -> None:
    cap = Capture(P.feed_udp_port)
    opened(cap)
    raw = login()
    cap.add(1, "cable", "from_card", segment(100, raw))
    cap.add(2, "cable", "from_card", segment(105, raw[5:]), bad=True)
    assert b"hun" not in kept(cap)


def test_bytes_from_before_a_joined_stream_began_are_a_resend() -> None:
    cap = Capture(P.feed_udp_port)
    a = enter(1, 990)
    cap.add(0, "cable", "from_card", segment(5000, a[:20]))  # joined here, half a packet
    early = cap.add(1, "cable", "from_card", segment(4990, bytes(10)))  # bytes before it
    assert "retransmission" in str(early.layers)
    assert cap.add(2, "cable", "from_card", segment(5020, a[20:])).protocol == "ouch"


def test_a_bad_frame_inside_an_unfinished_login_is_blanked_when_it_ends() -> None:
    cap = Capture(P.feed_udp_port)
    opened(cap)
    raw = login()
    cap.add(1, "cable", "from_card", segment(100, raw[:14]))
    cap.add(2, "cable", "from_card", segment(100, raw[:14]), bad=True)
    cap.add(3, "cable", "from_card", segment(114, raw[14:]))
    assert b"hun" not in kept(cap)


def test_a_stalled_packet_keeps_a_bounded_list_of_segments() -> None:
    cap = Capture(P.feed_udp_port)
    opened(cap)
    for i in range(MAX_PARTS + 20):
        cap.add(i, "cable", "from_card", segment(100, login()[:12]))
    (stream,) = cap._decoders["cable"]._streams.values()
    assert len(stream.parts) == MAX_PARTS
