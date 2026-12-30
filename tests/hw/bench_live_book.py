"""Time the receive ring and book, excluding injection and pcap preparation.

python -m tests.hw.bench_live_book --pcap build/feed/short.pcap [--profile]
"""

from __future__ import annotations

import argparse
import cProfile
import itertools
import pstats
import struct
import time
from pathlib import Path

from sw.book.market import MarketBook
from sw.hal.mock_nic import MockNic
from sw.hal.nic import (
    DMA_REGIONS,
    INDEX_WRAP,
    SLOT_BYTES,
    SLOTS,
    Nic,
    Ring,
    RxFrame,
    lanes_for,
    window,
)
from sw.hal.xdma import XdmaBus
from sw.pktio import udp
from sw.pktio.feed_check import FeedCheck, PcapBook, snapshot
from sw.pktio.profile import Profile


class BurstMock(MockNic):
    """Supply XDMA's byte reads from MockNic RAM, including the cost of decoding DMA words."""

    def dma_read(self, address: int, size: int) -> bytes:
        start = address - window(0, Ring.RX_DATA)
        if start >= 0 and start + size <= SLOTS * SLOT_BYTES:
            return bytes(self._rx_data[0][start : start + size])
        offset = (address - window(0, Ring.RX_HEADER)) // 4
        assert offset >= 0
        return struct.pack(f"<{size // 4}I", *self._rx_header[0][offset : offset + size // 4])


class Before(Nic):
    """Original receive loop for the benchmark's aligned batches, one data read per frame."""

    def receive(self, port: int, limit: int = SLOTS) -> list[RxFrame]:
        tail = self._rx_tail[port]
        count = min(limit, self.rx_waiting(port))
        out = []
        for i, header in enumerate(self._rx_headers(port, tail, count)):
            start = window(port, Ring.RX_DATA) + (tail + i) % SLOTS * SLOT_BYTES
            words = self.bus.read_words(start, lanes_for(header.length))
            data = b"".join(w.to_bytes(4, "little") for w in words)[: header.length]
            out.append(RxFrame(data, port, header.bad, header.ts_sof))
        if count:
            self._rx_tail[port] = (tail + count) % INDEX_WRAP
            self.regs.write("rx_tail", self._rx_tail[port], port)
        return out


def bench(ref: PcapBook, before: bool, profile: bool) -> None:
    card = BurstMock()
    nic = Before(XdmaBus(card, DMA_REGIONS)) if before else Nic(XdmaBus(card, DMA_REGIONS))
    book = MarketBook()
    check = FeedCheck(ref)
    profiler = cProfile.Profile()
    drain = apply = 0.0
    for batch in itertools.batched(ref.frames, 32):
        for data in batch:
            card.arrive(0, data)
        start = time.perf_counter()
        frames = nic.receive(0)
        mid = time.perf_counter()
        if profile:
            profiler.enable()
        for frame in frames:
            if before:
                book.on_datagram(frame.data[udp.HEADERS_LEN :])
            else:
                check.on_frame(frame)
        if profile:
            profiler.disable()
        drain += mid - start
        apply += time.perf_counter() - mid
        assert [f.data for f in frames] == list(batch)
    if before:
        assert snapshot(book) == snapshot(ref.book)
    else:
        assert not check.errors()
    print(
        f"{'before' if before else 'after'}: {len(ref.frames) / (drain + apply):.0f} frames/s "
        f"({len(ref.frames)} frames, drain {drain:.3f}s, book {apply:.3f}s)"
    )
    if profile:
        pstats.Stats(profiler).strip_dirs().sort_stats("cumulative").print_stats(20)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pcap", required=True, type=Path)
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args(argv)
    ref = PcapBook(args.pcap, Profile().feed_group, 31002)
    for before in (True, False):
        bench(ref, before, args.profile)


if __name__ == "__main__":
    main()
