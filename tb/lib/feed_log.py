"""The decode log of feed_rx (rtl/l4_proto) as the host software reads the same frames: a MoldUDP64
event per packet from the sequence model (tb/lib/mold_rx) and a record per ITCH message from the
host's decoder (sw/proto); and the check that the card model (sw/hal/mock_t2t) reads the same
trigger fields."""

from __future__ import annotations

import random
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from sw.hal.mock_t2t import feed_packet, tap_fields
from sw.hal.t2t import TAPS as CARD_TAPS
from sw.pktio import udp
from sw.proto.moldudp64 import Packet
from tb.lib.frames import mixed
from tb.lib.itch_taps import IDX, Rec, tapped
from tb.lib.mold_rx import Event, Tracker
from tools.synth_titan_feed.feed import Config, build, records

Line = Event | Rec
UDP = 17


@dataclass(frozen=True)
class Sent:
    """A frame on the feed port, and whether it arrives with a bad FCS (tuser on its last beat)."""

    frame: bytes
    bad: bool = False


def is_udp(frame: bytes) -> bool:
    return len(frame) >= 24 and frame[12:14] == b"\x08\x00" and frame[23] == UDP


def expected(frames: Iterable[Sent], tracker: Tracker) -> Iterator[Line]:
    """The log, in order: every UDP frame's event, then its messages' records."""
    for sent in frames:
        if not is_udp(sent.frame):
            continue
        payload = udp.parse(sent.frame).payload
        packet = Packet.decode(payload)
        yield tracker.header(payload[:10], packet.sequence, int.from_bytes(payload[18:20], "big"))
        tracker.verdict(not sent.bad)
        for m in packet.messages:
            yield tapped(m)[0]


def check_card(frames: Iterable[Sent], log: list[Line]) -> int:
    """The card model reads each frame's messages, in order, with the trigger fields the log's
    records hold. Returns the number of messages it read."""
    recs: Iterator[Rec] = (r for r in log if isinstance(r, Rec))
    n = 0
    for sent in frames:
        packet = feed_packet(sent.frame)
        if packet is None:
            continue
        for m in packet.messages:
            rec = next(recs)
            n += 1
            assert rec.type == sent.frame[m.at], (n, rec)
            fields = tap_fields(sent.frame[: m.end], m.at)
            if sent.frame[m.at] not in CARD_TAPS:
                continue
            assert fields is not None, (n, rec)
            obid, side, quantity, price = fields
            v = rec.values
            assert (obid, side) == (v[IDX["order_book_id"]], v[IDX["side"]]), (n, rec, fields)
            if quantity is not None:
                assert quantity == v[IDX["quantity"]], (n, rec, fields)
            if price is not None:
                assert price & 0xFFFFFFFF == v[IDX["price"]], (n, rec, fields)
    assert next(recs, None) is None, "the card model read fewer messages"
    return n


def feed_frames(seed: int, events: int, session: str) -> list[bytes]:
    """A synthetic feed for one session, with gaps, duplicates, reordering and heartbeats."""
    config = Config(
        seed=seed, events=events, session=session, gaps=3, duplicates=3, reorders=3, heartbeats=5
    )
    return [r.frame for r in records(build(config), config)]


def other_traffic(rng: random.Random) -> bytes:
    """A frame that is not UDP (TCP among them), as a session shares the port with the feed. No
    VLAN tags: the parser looks inside them."""
    while True:
        frame = mixed(rng)
        if len(frame) >= 60 and not is_udp(frame) and frame[12:14] != b"\x81\x00":
            return frame
