"""Model of a record from sgx_titan_itch_taps (rtl/l4_proto): the hot-path fields of one SGX Titan
ITCH message, as the host's decoder (sw/proto) reads them, and the record read off the ports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sw.proto import itch
from sw.proto.fields.sgx_titan_itch import PROTOCOL
from sw.proto.model import Value

TAPS = PROTOCOL.taps
IDX = {t.name: i for i, t in enumerate(TAPS)}
PORT = {  # tap name -> output port
    "order_book_id": "m_order_book_id",
    "side": "m_side",
    "quantity": "m_quantity",
    "price": "m_price",
    "timestamp_ns": "m_timestamp_ns",
    "second": "m_second",
    "printable": "m_printable",
}


@dataclass(frozen=True)
class Rec:
    type: int
    present: int
    values: tuple[int, ...]  # per tap, 0 where absent
    state: bool


def tapped(data: bytes, whole: bool = True) -> tuple[Rec, int | None]:
    """The record the message gives, from the decoder (if `whole`: not cut by the frame's end),
    and the offset of its last tapped byte."""
    try:
        m = PROTOCOL.by_type(chr(data[0]))
    except KeyError:
        return Rec(data[0], 0, (0,) * len(TAPS), False), None
    full = len(data) >= m.length
    decoded = itch.decode(data) if full and whole else None
    present, values, last = 0, [], None
    for i, t in enumerate(TAPS):
        f = t.field(m)
        if f is None or f.end > len(data):
            values.append(0)
            continue
        raw = int.from_bytes(data[f.offset : f.end], "big")
        if decoded is not None:  # the host decoder reads the same value
            v = decoded[f.name]
            if isinstance(v, str):
                seen: Value = int.from_bytes(v.ljust(f.size).encode("ascii"), "big")
            else:
                seen = f.none if v is None else v
            assert isinstance(seen, int) and seen & ((1 << 8 * f.size) - 1) == raw, (f.name, v)
        present |= 1 << i
        values.append(raw)
        last = max(last or 0, f.end - 1)
    state = chr(data[0]) == "O" and bool(present & 1 << IDX["order_book_id"])
    return Rec(data[0], present, tuple(values), state), last


def read_slot(dut: Any, k: int) -> Rec:
    """Output slot k's record (m_* ports, two slots)."""
    vals = []
    for t in TAPS:
        w = 8 * t.size
        vals.append(int(getattr(dut, PORT[t.name]).value) >> (w * k) & ((1 << w) - 1))
    return Rec(
        int(dut.m_type.value) >> (8 * k) & 0xFF,
        int(dut.m_present.value) >> (len(TAPS) * k) & ((1 << len(TAPS)) - 1),
        tuple(vals),
        bool(int(dut.m_state.value) >> k & 1),
    )
