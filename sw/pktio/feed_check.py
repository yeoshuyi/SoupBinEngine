"""Compare an ordered receive stream with a synthetic MoldUDP64 capture and its full book."""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

from sw.book.market import MarketBook
from sw.book.order_book import BookError
from sw.hal.match import parse
from sw.hal.nic import RxFrame
from sw.pktio import pcap, udp
from sw.pktio.feed import feed_entry, market_state
from sw.proto.moldudp64 import Packet


def snapshot(book: MarketBook) -> dict[str, object]:
    """Freeze mutable orders too. Equal depth alone can hide an incorrect order ID."""
    state = market_state(book)
    seq = book.sequencer
    state.update(
        orders={
            k: {key: (o.side, o.price, o.quantity) for key, o in b.orders.items()}
            for k, b in book.books.items()
        },
        second=book.second,
        unknown=book.unknown_types.copy(),
        session=seq.session,
        duplicates=seq.duplicates,
        missing=seq.missing,
        ended=seq.ended,
    )
    return state


class PcapBook:
    """Build the reference before replay. The first matching packet selects a session."""

    def __init__(self, path: Path, group: str, port: int) -> None:
        self.key = feed_entry(group, port).key
        self.frames: list[bytes] = []
        self.total_frames = 0
        self.session = b""
        digest = hashlib.sha256()
        for record in pcap.read(path):
            self.total_frames += 1
            data = record.frame
            if not self.key.matches(parse(data)):
                continue
            payload = udp.parse(data).payload
            if not self.frames:
                self.session = payload[:10]
            if payload[:10] == self.session:
                self.frames.append(data)
                digest.update(data)
        if not self.frames:
            raise ValueError(f"no feed for {group}:{port}")
        self.digest = digest.hexdigest()
        self.octets = sum(map(len, self.frames))
        self.book = MarketBook()
        self.snapshots: dict[int, dict[str, object]] = {}
        points = {len(self.frames) * i // 11 for i in range(1, 11)}
        first = 0
        for i, data in enumerate(self.frames, 1):
            packet = Packet.decode(_payload(data))
            if i == 1:
                first = packet.sequence
            self.book.on_packet(packet)
            if i in points:
                self.snapshots[i] = snapshot(self.book)
        seq = self.book.sequencer
        if (
            self.book.stale
            or seq.missing
            or seq.gaps
            or not packet.end_of_session
            or seq.expected != packet.sequence
            or packet.sequence <= first
        ):
            raise ValueError("incomplete or stale pcap book")
        self.first = first
        self.messages = packet.sequence - first

    def matches(self, data: bytes) -> bool:
        return (
            self.key.matches(parse(data))
            and data[udp.HEADERS_LEN : udp.HEADERS_LEN + 10] == self.session
        )


def _payload(frame: bytes) -> bytes:
    """UDP was checked on loading the capture. Exclude any Ethernet padding."""
    end = udp.ETH_LEN + int.from_bytes(frame[16:18], "big")
    return frame[udp.HEADERS_LEN : end]


# Only for byte-identical copies of messages already validated by MarketBook. The four
# order types share the ID, book and side offsets. No strategy consumes Update objects
# here, so avoid decoding unrelated fields and querying both best levels twice per change.
_ORDER = struct.Struct("!5xQIc")
_ADD = struct.Struct("!Qi")
_EXECUTE = struct.Struct("!Q")


def apply_order(book: MarketBook, raw: bytes, sequence: int) -> None:
    kind = raw[:1]
    if kind not in (b"A", b"E", b"C", b"D"):
        book.apply(raw, sequence)
        return
    order_id, obid, side_byte = _ORDER.unpack_from(raw)
    side = side_byte.decode("ascii")
    orders = book.book(obid)
    try:
        if kind == b"A":
            quantity, price = _ADD.unpack_from(raw, 22)
            orders.add(order_id, side, None if price == -(1 << 31) else price, quantity)
        elif kind == b"D":
            orders.delete(order_id, side)
        else:
            (quantity,) = _EXECUTE.unpack_from(raw, 18)
            orders.execute(order_id, side, quantity)
    except BookError as e:
        book.problems.append(f"sequence {sequence}: {e}")
        book.stale = True


class FeedCheck:
    def __init__(self, reference: PcapBook) -> None:
        self.reference = reference
        self.book = MarketBook()
        self.digest = hashlib.sha256()
        self.count = self.messages = self.checkpoints = 0
        self.first_mismatch: int | None = None

    def on_frame(self, frame: RxFrame) -> bool:
        """Consume a feed frame. Return False for traffic that belongs to another reader."""
        ref, data = self.reference, frame.data
        exact = self.count < len(ref.frames) and data == ref.frames[self.count]
        if not exact and not ref.matches(data):
            return False
        self.count += 1
        self.digest.update(data)
        if not exact or frame.bad:
            self.first_mismatch = self.first_mismatch or self.count
        if self.first_mismatch is not None:
            # Keep comparing and counting after a failure, but never trust changed data.
            return True
        seq = self.book.sequencer
        for number, raw in seq.receive(Packet.decode(_payload(data))):
            if number != ref.first + self.messages:
                self.book.stale = True
            apply_order(self.book, raw, number)
            self.messages += 1
        if self.count in ref.snapshots and snapshot(self.book) == ref.snapshots[self.count]:
            self.checkpoints += 1
        return True

    def errors(self) -> list[str]:
        ref = self.reference
        errors = []
        if (
            self.count != len(ref.frames)
            or self.digest.hexdigest() != ref.digest
            or self.first_mismatch
        ):
            errors.append(f"frames {self.count}/{len(ref.frames)}, mismatch {self.first_mismatch}")
        if self.messages != ref.messages or self.book.stale or self.book.sequencer.gaps:
            errors.append(f"messages {self.messages}/{ref.messages}")
        if self.checkpoints != len(ref.snapshots):
            errors.append("checkpoints")
        if snapshot(self.book) != snapshot(ref.book):
            errors.append("final book")
        return errors
