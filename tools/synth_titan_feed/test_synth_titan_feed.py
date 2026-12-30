"""Tests of the synthetic feed: frames, sequencing, impairments and a self-consistent market."""

from __future__ import annotations

import itertools
from collections import Counter
from pathlib import Path

import pytest
from scapy.layers.inet import IP, UDP
from scapy.layers.l2 import Ether

from sw.pktio import pcap, udp
from sw.proto import itch
from sw.proto.moldudp64 import BLOCK, HEADER, MAX_PAYLOAD, Packet
from tools.synth_titan_feed import __main__ as cli
from tools.synth_titan_feed.feed import Config, Feed, build, records

IMPAIRED = Config(seed=3, events=4000, gaps=3, duplicates=2, reorders=2, heartbeats=4)


@pytest.fixture(scope="module")
def clean() -> Feed:
    return build(Config(seed=2, events=6000))


def _sent_packets(config: Config) -> list[Packet]:
    return [Packet.decode(udp.parse(r.frame).payload) for r in records(build(config), config)]


def test_same_seed_same_feed(tmp_path: Path) -> None:
    a, b, c = (tmp_path / f"{n}.pcap" for n in "abc")
    cli.main(["--out", str(a), "--events", "500"])
    cli.main(["--out", str(b), "--events", "500"])
    cli.main(["--out", str(c), "--events", "500", "--seed", "9"])
    assert a.read_bytes() == b.read_bytes()
    assert a.read_bytes() != c.read_bytes()
    assert len(list(pcap.read(a))) > 10


def test_frames_are_valid_udp_multicast() -> None:
    for record in records(build(IMPAIRED), IMPAIRED):
        d = udp.parse(record.frame)
        assert (d.dst_ip, d.dst_port) == (IMPAIRED.group, IMPAIRED.port)
        assert d.dst_mac == udp.multicast_mac(IMPAIRED.group)
        assert len(d.payload) <= MAX_PAYLOAD
        pkt = Ether(record.frame)
        del pkt[IP].chksum
        del pkt[UDP].chksum
        assert bytes(pkt) == record.frame


def test_clean_feed_is_gap_free(clean: Feed) -> None:
    expected = 1
    for packet in clean.packets:
        assert packet.sequence == expected and packet.messages
        expected = packet.next_sequence
    assert expected - 1 == len(clean.messages)
    last = clean.sent[-1][1]
    assert last.end_of_session and last.sequence == expected


def test_impairments_are_the_ones_requested() -> None:
    feed = build(IMPAIRED)
    sent = _sent_packets(IMPAIRED)
    assert (len(feed.dropped), len(feed.duplicated), len(feed.reordered)) == (3, 2, 2)
    data = [p for p in sent if p.messages]
    seen = Counter(p.sequence for p in data)
    clean_seqs = {p.sequence for p in feed.packets}
    assert set(seen) == clean_seqs - set(feed.dropped)
    assert {s for s, n in seen.items() if n > 1} == set(feed.duplicated)
    # Each swapped pair gives exactly one step back; a duplicate follows its original directly.
    backwards = [b.sequence for a, b in itertools.pairwise(data) if b.sequence < a.sequence]
    assert len(backwards) == len(feed.reordered)
    heartbeats = [p for p in sent if not p.messages and not p.end_of_session]
    assert len(heartbeats) == IMPAIRED.heartbeats
    assert sent[-1].end_of_session


def test_market_is_consistent(clean: Feed) -> None:
    """A naive replay: every execution and delete refers to a live order, books never cross."""
    books: dict[int, dict[int, list[int | str]]] = {}  # obid -> order id -> [side, price, qty]
    types: Counter[str] = Counter()
    last_second = 0
    for raw in clean.messages:
        msg = itch.decode(raw)
        types[msg.name] += 1
        if msg.name == "seconds":
            assert msg.number("second") >= last_second
            last_second = msg.number("second")
            continue
        assert 0 <= msg.number("timestamp_ns") < 1_000_000_000
        if msg.name == "order_book_directory":
            books[msg.number("order_book_id")] = {}
            assert msg["strike_price"] is None, "futures carry the no-price pattern"
        if msg.name in ("system_event", "order_book_directory", "order_book_state"):
            continue
        book = books[msg.number("order_book_id")]
        if msg.name == "add_order":
            assert msg.number("order_id") not in book
            book[msg.number("order_id")] = [
                msg.text("side"),
                msg.number("price"),
                msg.number("quantity"),
            ]
        elif msg.name in ("order_executed", "order_executed_with_price", "order_delete"):
            order = book[msg.number("order_id")]
            assert order[0] == msg.text("side")
            if msg.name == "order_delete":
                del book[msg.number("order_id")]
            else:
                left = int(order[2]) - msg.number("executed_quantity")
                assert left >= 0
                order[2] = left
                if left == 0:
                    del book[msg.number("order_id")]
        bids = [int(o[1]) for o in book.values() if o[0] == "B"]
        asks = [int(o[1]) for o in book.values() if o[0] == "S"]
        if bids and asks:
            assert max(bids) < min(asks), "the book crossed"
    assert set(types) == {
        "seconds",
        "system_event",
        "order_book_directory",
        "order_book_state",
        "add_order",
        "order_executed",
        "order_executed_with_price",
        "order_delete",
        "trade",
    }


def test_messages_start_at_every_alignment(clean: Feed) -> None:
    """Message starts land on every byte lane of the 64-bit datapath, and some packets are full."""
    lanes = set()
    for packet in clean.packets:
        pos = udp.HEADERS_LEN + HEADER.length
        for m in packet.messages:
            lanes.add((pos + BLOCK.length) % 8)
            pos += BLOCK.length + len(m)
    assert lanes == set(range(8))
    sizes = [len(p.encode()) for p in clean.packets]
    assert max(sizes) <= MAX_PAYLOAD
    assert sum(s > MAX_PAYLOAD - 60 for s in sizes) >= 3, "some packets are filled to the maximum"


def test_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "feed.pcap"
    feed = build(IMPAIRED)
    frames = list(records(feed, IMPAIRED))
    pcap.write(path, frames)
    assert cli.main(["--count", str(path)]) == 0
    messages = sum(len(packet.messages) for _, packet in feed.sent)
    mean = sum(len(r.frame) for r in frames) / len(frames)
    assert f"{messages} messages, {len(frames)} frames, {mean:.2f} bytes" in capsys.readouterr().out
