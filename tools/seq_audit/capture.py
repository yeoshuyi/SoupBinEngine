"""Stream a run's wire capture to disk before the daemon's frame ring wraps."""

from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event
from typing import Any

from sw.pktio import pcap
from tools.mock_titan.control import ControlClient


def _records(client: ControlClient, start: dict[str, Any], stop: Event) -> Iterator[pcap.Record]:
    cursor, fills = start["frames_head"], start["fills_head"]
    end = None
    while end is None or cursor < end:
        final = stop.is_set()
        page = client.call("poll", frames=cursor, fills=fills, depth=0)
        if final and end is None:
            end = page["frames_head"]
        if page["frames_lost"]:
            raise RuntimeError(f"capture lost {page['frames_lost']} frames at {cursor}")
        for key in ("capture_errors", "capture_truncated"):
            if page[key] != start[key]:
                raise RuntimeError(f"{key} increased by {page[key] - start[key]}")
        for number, stamp, _, frame in page["frames"]:
            if end is None or number < end:
                yield pcap.Record(stamp, bytes.fromhex(frame))
        cursor, fills = page["frames_next"], page["fills_head"]
        if cursor == page["frames_head"]:
            stop.wait(0.02)


@contextmanager
def capture(socket: str, path: Path) -> Iterator[Future[int]]:
    """Poll on a separate connection so neither control I/O nor file writes block RX."""
    with closing(ControlClient(socket)) as client, ThreadPoolExecutor(max_workers=1) as pool:
        start = client.call("poll", depth=0)
        if "frames_head" not in start:
            raise RuntimeError("exchange daemon needs --capture")
        stop = Event()
        writer = pool.submit(pcap.write, path, _records(client, start, stop))
        try:
            yield writer
        finally:
            stop.set()
            writer.result()
