"""Tests of the exchange's market data: the host's book, rebuilt from the published feed, equals
the engine's book after every event."""

from __future__ import annotations

import random

import pytest

from sw.book.market import MarketBook
from sw.proto import itch
from sw.proto.moldudp64 import MAX_PAYLOAD, Packet
from tools.mock_titan.engine import DAY, IOC, Engine, InstrumentSpec
from tools.mock_titan.publisher import NS_PER_SECOND, Publisher

SPECS = [
    InstrumentSpec(0x1000 + i, f"SIM{i}", round_lot=(1, 5)[i % 2], partition=i % 2)
    for i in range(4)
]
START = 1_798_675_200 * NS_PER_SECOND


def depth(book: MarketBook, obid: int, side: str) -> list[tuple[int, int, int]]:
    return [(lv.price, lv.quantity, lv.orders) for lv in book.book(obid).depth(side)]


def feed(book: MarketBook, packets: list[Packet]) -> None:
    for p in packets:
        assert len(p.encode()) <= MAX_PAYLOAD
        book.on_datagram(p.encode())


def test_the_book_from_the_feed_equals_the_engine_after_every_event() -> None:
    rng = random.Random(2)
    engine, pub, book = Engine(SPECS), Publisher("SIM0000001"), MarketBook()
    now = START + 5
    pub.start(now, SPECS)
    feed(book, pub.flush())
    live: list[tuple[str, str]] = []
    for n in range(3000):
        now += rng.randrange(1, NS_PER_SECOND // 20)
        if live and rng.random() < 0.2:
            who, token = live.pop(rng.randrange(len(live)))
            events = engine.cancel(now, who, token)
        elif live and rng.random() < 0.1:
            who, token = live.pop(rng.randrange(len(live)))
            order = engine.orders.get((who, token))
            events = (
                engine.replace(now, who, token, f"R{n}", order.quantity * 2, order.price + 1)
                if order
                else []
            )
            live.append((who, f"R{n}"))
        else:
            spec = rng.choice(SPECS)
            who = rng.choice("abc")
            events = engine.enter(
                now, who, f"T{n}", spec.order_book_id, rng.choice("BS"),
                spec.round_lot * rng.randrange(1, 9), 500 + rng.randrange(-8, 9),
                rng.choice([DAY, DAY, IOC]),
            )  # fmt: skip
            live.append((who, f"T{n}"))
        pub.on_events(events)
        if rng.random() < 0.5 or n == 2999:
            feed(book, pub.flush())
            for spec in SPECS:
                for side in "BS":
                    assert depth(book, spec.order_book_id, side) == engine.books[
                        spec.order_book_id
                    ].depth(side)
    assert not book.problems and not book.stale and not book.sequencer.gaps
    assert {i.symbol for i in book.instruments.values()} == {s.symbol for s in SPECS}
    assert book.sequencer.expected == pub.next_sequence


def test_packets_sequences_seconds_heartbeats_and_retransmission() -> None:
    engine, pub = Engine(SPECS), Publisher("SIM0000001")
    pub.start(START, SPECS)
    for i in range(400):
        pub.on_events(
            engine.enter(START + i * NS_PER_SECOND // 100, "a", f"T{i}", 0x1000, "B", 1, i)
        )
    packets = pub.flush()
    assert len(packets) > 1 and all(len(p.encode()) <= MAX_PAYLOAD for p in packets)
    assert [p.sequence for p in packets] == [1] + [p.next_sequence for p in packets[:-1]]
    names = [itch.decode(m).name for p in packets for m in p.messages]
    assert names.count("seconds") == 4 and names[0] == "seconds"
    assert pub.flush() == []
    assert pub.heartbeat() == Packet("SIM0000001", packets[-1].next_sequence)
    again = pub.retransmit(3, 10)
    assert again.sequence == 3 and list(again.messages) == pub.history[2:12]
    assert pub.retransmit(pub.next_sequence, 5).messages == ()  # nothing sent there yet
    with pytest.raises(ValueError):
        pub.retransmit(0, 5)
    with pytest.raises(ValueError):
        pub.retransmit(pub.next_sequence + 1, 5)  # would look like a heartbeat announcing a gap
    Publisher("X").start(START, [InstrumentSpec(1, "A" * 32)])  # the longest symbol fits
    end = pub.end(START + 10 * NS_PER_SECOND)
    assert itch.decode(end[0].messages[-1]).values["event_code"] == "C"
    assert end[-1].end_of_session and end[-1].sequence == pub.next_sequence
