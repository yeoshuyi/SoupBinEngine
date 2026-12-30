"""Replay checks at the Ethernet, message and resting-order boundaries."""

from dataclasses import replace
from pathlib import Path

import pytest

from sw.hal.nic import RxFrame
from sw.pktio import pcap, udp
from sw.pktio.feed_check import FeedCheck, PcapBook
from sw.proto.moldudp64 import Packet
from tools.synth_titan_feed.feed import Config, build, records

CONFIG = Config(events=1800, duplicates=3, reorders=2, port=31002, heartbeats=2)


@pytest.fixture
def reference(tmp_path: Path) -> PcapBook:
    path = tmp_path / "feed.pcap"
    pcap.write(path, records(build(CONFIG), CONFIG))
    return PcapBook(path, CONFIG.group, CONFIG.port)


def test_equal(reference: PcapBook) -> None:
    check = FeedCheck(reference)
    d = udp.parse(reference.frames[0])
    other = replace(Packet.decode(d.payload), session="SECOND").encode()
    for packet in (
        replace(d, dst_port=31001),
        replace(d, dst_ip="239.1.1.2"),
        replace(d, payload=other),
    ):
        assert not check.on_frame(RxFrame(udp.build(packet), 0, False, 1))
    for data in reference.frames:
        assert check.on_frame(RxFrame(data, 0, False, 2))
    assert check.errors() == []
    assert check.checkpoints == 10
    assert check.count == len(reference.frames)
    assert check.messages == len(build(CONFIG).messages)
    assert check.digest.hexdigest() == reference.digest
    assert check.book.sequencer.duplicates > 0
    # Changing an order without moving any level must still fail the final comparison.
    book = next(b for b in check.book.books.values() if b.orders)
    next(iter(book.orders.values())).quantity += 1
    assert "final book" in check.errors()


@pytest.mark.parametrize("fault", ["drop", "change", "checksum", "swap", "extra", "fcs"])
def test_corrupt(reference: PcapBook, fault: str) -> None:
    frames = reference.frames.copy()
    if fault == "drop":
        del frames[2]
    if fault in ("change", "checksum"):
        index = 6 if fault == "change" else len(frames[2]) - 1
        f = bytearray(frames[2])
        f[index] ^= 1
        frames[2] = bytes(f)
    if fault == "swap":
        frames[2], frames[3] = frames[3], frames[2]
    if fault == "extra":
        frames.append(frames[-1])
    check = FeedCheck(reference)
    for i, data in enumerate(frames):
        check.on_frame(RxFrame(data, 0, fault == "fcs" and i == 2, i))
    assert check.errors()
    assert check.first_mismatch == (len(frames) if fault == "extra" else 3)


def test_checkpoint(reference: PcapBook) -> None:
    check = FeedCheck(reference)
    for i, data in enumerate(reference.frames, 1):
        check.on_frame(RxFrame(data, 0, False, i))
        if i == min(reference.snapshots) - 1:
            check.book.instruments.clear()
        if i == min(reference.snapshots):
            assert check.checkpoints == 0
    assert "checkpoints" in check.errors()


def test_missing_messages(tmp_path: Path) -> None:
    config = replace(CONFIG, gaps=1)
    path = tmp_path / "gap.pcap"
    pcap.write(path, records(build(config), config))
    with pytest.raises(ValueError, match="incomplete"):
        PcapBook(path, config.group, config.port)
    with pytest.raises(ValueError, match="no feed"):
        PcapBook(path, config.group, 31001)


def test_no_price_and_book_errors() -> None:
    from sw.book.market import MarketBook
    from sw.pktio.feed_check import apply_order, snapshot
    from sw.proto import itch

    before, after = MarketBook(), MarketBook()
    add = next(m for m in build(CONFIG).messages if m[:1] == b"A")
    raw = itch.encode("add_order", {**itch.decode(add).values, "price": None})
    for i in (1, 2):
        before.apply(raw, i)
        apply_order(after, raw, i)
        assert snapshot(before) == snapshot(after)
    assert after.stale and after.problems
