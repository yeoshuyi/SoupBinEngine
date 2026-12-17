"""Classic libpcap files of Ethernet frames, with nanosecond (or microsecond) timestamps."""

from __future__ import annotations

import io
import struct
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

LINKTYPE_ETHERNET = 1
_MAGIC_US = 0xA1B2C3D4
_MAGIC_NS = 0xA1B23C4D
_GLOBAL = struct.Struct("<IHHiIII")
_RECORD = struct.Struct("<IIII")


@dataclass(frozen=True)
class Record:
    time_ns: int  # since the Unix epoch
    frame: bytes


def write(path: Path, records: Iterable[Record], snaplen: int = 65535) -> int:
    """Write `records` to `path` with nanosecond timestamps; returns the number written."""
    with path.open("wb") as f:
        return _write(f, records, snaplen)


def dumps(records: Iterable[Record], snaplen: int = 65535) -> bytes:
    """`records` as the bytes of a pcap file with nanosecond timestamps."""
    out = io.BytesIO()
    _write(out, records, snaplen)
    return out.getvalue()


def _write(f: BinaryIO, records: Iterable[Record], snaplen: int) -> int:
    count = 0
    f.write(_GLOBAL.pack(_MAGIC_NS, 2, 4, 0, 0, snaplen, LINKTYPE_ETHERNET))
    for r in records:
        seconds, ns = divmod(r.time_ns, 1_000_000_000)
        kept = r.frame[:snaplen]
        f.write(_RECORD.pack(seconds, ns, len(kept), len(r.frame)))
        f.write(kept)
        count += 1
    return count


def read(path: Path) -> Iterator[Record]:
    """The records of a pcap file (either byte order, micro- or nanosecond timestamps)."""
    with path.open("rb") as f:
        head = f.read(_GLOBAL.size)
        if len(head) != _GLOBAL.size:
            raise ValueError(f"{path}: not a pcap file (too short)")
        magic = int.from_bytes(head[:4], "little")
        order = "<"
        if magic not in (_MAGIC_US, _MAGIC_NS):
            magic = int.from_bytes(head[:4], "big")
            order = ">"
        if magic not in (_MAGIC_US, _MAGIC_NS):
            raise ValueError(f"{path}: not a pcap file (magic {head[:4].hex()})")
        scale = 1 if magic == _MAGIC_NS else 1000
        linktype = struct.unpack(order + "I", head[20:24])[0]
        if linktype != LINKTYPE_ETHERNET:
            raise ValueError(f"{path}: link type {linktype}, not Ethernet")
        record = struct.Struct(order + "IIII")
        while True:
            rh = f.read(record.size)
            if not rh:
                return
            if len(rh) != record.size:
                raise ValueError(f"{path}: truncated record header")
            seconds, frac, incl, _orig = record.unpack(rh)
            frame = f.read(incl)
            if len(frame) != incl:
                raise ValueError(f"{path}: truncated record")
            yield Record(seconds * 1_000_000_000 + frac * scale, frame)
