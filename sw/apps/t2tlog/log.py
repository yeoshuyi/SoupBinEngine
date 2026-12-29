"""Poll the tick-to-trade ring and decode version 1 captures."""

import csv
import math
import struct
import time
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass, fields
from itertools import batched, combinations
from pathlib import Path
from threading import Event
from typing import BinaryIO

from sw.hal.t2t import LogRecord, Reason, T2t

MAGIC = b"T2TLOG\0\0"
VERSION = 1
HEADER = struct.Struct("<8sHHI")
RECORD = struct.Struct("<16I")


def _read_header(stream: BinaryIO) -> int:
    data = stream.read(HEADER.size)
    if len(data) != HEADER.size:
        raise ValueError("truncated header")
    magic, version, size, ring = HEADER.unpack(data)
    if magic != MAGIC:
        raise ValueError("bad t2tlog magic")
    if version != VERSION:
        raise ValueError(f"unsupported t2tlog version {version}")
    if size != RECORD.size:
        raise ValueError(f"wrong record size {size}, expected {RECORD.size}")
    length = stream.seek(0, 2)
    if (length - HEADER.size) % RECORD.size:
        raise ValueError("truncated record at end of capture")
    stream.seek(HEADER.size)
    return int(ring)


def records(path: Path) -> Iterator[LogRecord]:
    """Decode complete records in capture order."""
    with path.open("rb") as stream:
        _read_header(stream)
        yield from _decode(stream)


def _decode(stream: BinaryIO) -> Iterator[LogRecord]:
    while data := stream.read(RECORD.size):
        if len(data) != RECORD.size:
            raise ValueError(f"truncated record at byte {stream.tell() - len(data)}")
        yield LogRecord.from_words(RECORD.unpack(data))


@dataclass(frozen=True)
class Stats:
    written: int
    dropped_start: int
    dropped_end: int


def drain(
    card: T2t,
    path: Path,
    *,
    count: int | None = None,
    duration: float | None = None,
    interval: float = 0.01,
    stop: Event | None = None,
) -> Stats:
    """Append complete polls until the first stop condition, leaving any excess on the card."""
    if count is not None and count < 0:
        raise ValueError("count must be non-negative")
    for name, seconds in (("interval", interval), ("duration", duration)):
        if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
            raise ValueError(f"{name} must be finite and non-negative")

    stop = stop or Event()
    written = 0
    dropped = card.regs.read("count", index=Reason.LOG_DROP)
    with path.open("a+b") as stream:
        if stream.seek(0, 2):
            stream.seek(0)
            if _read_header(stream) != card.log_records:
                raise ValueError("capture and card have different ring sizes")
            stream.seek(0, 2)
        else:
            stream.write(HEADER.pack(MAGIC, VERSION, RECORD.size, card.log_records))
            stream.flush()

        deadline = time.monotonic() + duration if duration is not None else math.inf
        while not stop.is_set() and time.monotonic() < deadline:
            if count is not None and written >= count:
                break
            batch = card.read_log(None if count is None else count - written)
            if batch:
                stream.write(b"".join(RECORD.pack(*record.words()) for record in batch))
                stream.flush()
                written += len(batch)
            if count is None or written < count:
                stop.wait(min(interval, max(0.0, deadline - time.monotonic())))
    return Stats(written, dropped, card.regs.read("count", index=Reason.LOG_DROP))


def _row(record: LogRecord) -> dict[str, object]:
    return {
        **vars(record),
        "reason": record.reason.name,
        "msg_type": chr(record.msg_type) if record.msg_type else "",
    }


def convert(path: Path, csv_path: Path | None = None, parquet_path: Path | None = None) -> None:
    """Stream one capture into either or both tabular formats."""
    if csv_path is None and parquet_path is None:
        raise ValueError("convert needs --csv or --parquet")
    paths = [p.resolve() for p in (path, csv_path, parquet_path) if p is not None]
    for left, right in combinations(paths, 2):
        if left == right or (left.exists() and right.exists() and left.samefile(right)):
            raise ValueError("input and output paths must be distinct")

    with path.open("rb") as source, ExitStack() as stack:
        _read_header(source)
        csv_writer = None
        parquet_writer = None
        if csv_path:
            stream = stack.enter_context(csv_path.open("w", encoding="utf-8", newline=""))
            csv_writer = csv.DictWriter(stream, [field.name for field in fields(LogRecord)])
            csv_writer.writeheader()
        if parquet_path:
            import pyarrow as pa
            import pyarrow.parquet as pq

            schema = pa.schema(
                [
                    ("reason", pa.string()),
                    ("entry", pa.uint8()),
                    ("flow", pa.uint8()),
                    ("confirmed", pa.bool_()),
                    ("msg_type", pa.string()),
                    ("order_book_id", pa.uint32()),
                    ("sequence", pa.uint64()),
                    ("sof", pa.uint64()),
                    ("fire", pa.uint32()),
                    ("order_end", pa.uint32()),
                    ("verdict", pa.uint32()),
                    ("price", pa.int32()),
                    ("quantity", pa.uint64()),
                    ("tcp_seq", pa.uint32()),
                    ("credit", pa.uint32()),
                ]
            )
            parquet_writer = stack.enter_context(pq.ParquetWriter(parquet_path, schema))

        for batch in batched(_decode(source), 8192):
            rows = [_row(record) for record in batch]
            if csv_writer:
                csv_writer.writerows(rows)
            if parquet_writer:
                parquet_writer.write_table(pa.Table.from_pylist(rows, schema=schema))
