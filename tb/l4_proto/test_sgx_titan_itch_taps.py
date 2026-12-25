"""cocotb tests for sgx_titan_itch_taps: the hot-path fields of every ITCH message in MoldUDP64
packets, against the host's decoder (sw/proto) and the generated tap table.

Packets of random messages of every type, some shorter than their layout and some of unknown types,
start at every byte alignment and arrive with gaps between beats; frames are a cycle or more apart,
as at the MAC's output. Each message gives one record, in stream order, with the taps its type has
and holds: the values the decoder reads, an Order Book State message marked. A record comes 1 cycle
after the beat with the message's last tapped byte, and no sooner than 3 cycles after the beat with
its type byte. In a frame cut short, a message whose type byte is gone gives nothing, a field in
the last beat's unkept lanes reads them, and a message with a field past the last beat is dropped
three cycles after it.
"""

from __future__ import annotations

import random
import string
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge

from sw.proto import itch
from sw.proto.fields.sgx_titan_itch import PROTOCOL
from sw.proto.model import Field, Kind, Message, Value
from sw.proto.moldudp64 import Packet
from tb.l4_proto.test_mold_hdr_tap import HEADER, Bench, now
from tb.runner import run

TAPS = PROTOCOL.taps
IDX = {t.name: i for i, t in enumerate(TAPS)}
TYPED = [m for m in PROTOCOL.messages if m.type is not None]
UNKNOWN = sorted(set(range(256)) - {ord(m.type) for m in TYPED if m.type})
PORT = {  # tap name -> output port
    "order_book_id": "m_order_book_id",
    "side": "m_side",
    "quantity": "m_quantity",
    "price": "m_price",
    "timestamp_ns": "m_timestamp_ns",
    "second": "m_second",
    "printable": "m_printable",
}
MIN_LEN = 4  # shorter records can put three type bytes in one beat (msg_head drops the third)


@dataclass(frozen=True)
class Rec:
    type: int
    present: int
    values: tuple[int, ...]  # per tap, 0 where absent
    state: bool


@dataclass(frozen=True)
class Want:
    rec: Rec
    cycle: int | None  # None: cut short, dropped
    lane: int


def random_value(rng: random.Random, f: Field) -> Value:
    if f.none is not None and rng.random() < 0.1:
        return None
    if f.kind is Kind.UINT:
        return rng.randrange(1 << (8 * f.size))
    if f.kind is Kind.INT:
        half = 1 << (8 * f.size - 1)
        return rng.randrange(-half + 1, half)
    if f.kind is Kind.NUMERIC:
        return rng.randrange(10 ** min(f.size, 18))
    if f.name == "side":
        return rng.choice("BS")
    return "".join(rng.choice(string.ascii_uppercase) for _ in range(rng.randrange(f.size + 1)))


def message(rng: random.Random) -> bytes:
    roll = rng.random()
    if roll < 0.08:
        return bytes([rng.choice(UNKNOWN)]) + rng.randbytes(rng.randrange(MIN_LEN - 1, 40))
    m: Message = rng.choice(TYPED)
    data = m.encode({f.name: random_value(rng, f) for f in m.fields})
    if roll < 0.15:
        return data[: rng.randrange(min(MIN_LEN, len(data)), len(data) + 1)]
    return data + (rng.randbytes(rng.randrange(1, 6)) if roll < 0.2 else b"")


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


async def watch(dut: Any, got: list[tuple[int, Rec]], flags: list[str]) -> None:
    while True:
        await RisingEdge(dut.clk)  # these depend on the cycle's inputs: read before the edge
        if int(dut.lost.value):
            flags.append(f"lost@{now()}")
        if int(dut.error.value) and int(dut.s_axis_tvalid.value):  # meaningful with a beat
            flags.append(f"error@{now()}")
        if int(dut.dropped.value):
            flags.append(f"dropped@{now()}")
        await FallingEdge(dut.clk)
        v = int(dut.m_valid.value)
        if v & 2 and not v & 1:
            flags.append(f"slot 1 alone@{now()}")
        for k in range(2):
            if v >> k & 1:
                vals = []
                for t in TAPS:
                    w = 8 * t.size
                    vals.append(int(getattr(dut, PORT[t.name]).value) >> (w * k) & ((1 << w) - 1))
                rec = Rec(
                    int(dut.m_type.value) >> (8 * k) & 0xFF,
                    int(dut.m_present.value) >> (len(TAPS) * k) & ((1 << len(TAPS)) - 1),
                    tuple(vals),
                    bool(int(dut.m_state.value) >> k & 1),
                )
                if int(dut.m_missed.value) >> k & 1:
                    flags.append(f"missed@{now()}")
                got.append((now(), rec))


async def stream(dut: Any, seed: int, frames: int, gaps: float, cuts: float) -> None:
    rng = random.Random(seed)
    bench = Bench(dut, rng, gaps)
    await bench.start()
    got: list[tuple[int, Rec]] = []
    flags: list[str] = []
    cocotb.start_soon(watch(dut, got, flags))
    want: list[Want] = []
    drops = 0
    for n in range(frames):
        msgs = [message(rng) for _ in range(rng.choice([1, 2, 3, 5, 8]))]
        payload = Packet("SESS1", rng.randrange(1, 1000), tuple(msgs)).encode()
        pay_off = rng.randrange(14, 90)
        frame = rng.randbytes(pay_off) + payload + rng.randbytes(rng.choice([0, 4, 9]))
        cut = None
        if n + 1 < frames and rng.random() < cuts:
            cut = rng.randrange(pay_off + HEADER + 3, pay_off + len(payload))
            frame = frame[:cut]
        sent = await bench.frame(frame, pay_off, len(payload))
        at = pay_off + HEADER
        for data in msgs:
            start = at + 2
            at = start + len(data)
            if cut is not None and start >= cut:
                break
            end = len(frame) + -len(frame) % 8  # past the last beat
            seen = (frame + b"\xee" * len(data))[start : start + len(data)]  # past the end: 0xee
            rec, last = tapped(seen, whole=start + len(data) <= len(frame))
            lane = start % 8
            head = sent.beats[start // 8]
            if last is None:
                cycle: int | None = head + 3
            elif start + last >= end:
                cycle, drops = None, drops + 1
            else:
                cycle = max(sent.beats[(start + last) // 8] + 1, head + 3)
            want.append(Want(rec, cycle, lane))
        for _ in range(rng.choice([1, 1, 2, 4])):  # frames are a cycle or more apart
            await bench.tick()
    for _ in range(6):
        await bench.tick()
    kept = [(w.cycle, w.rec) for w in want if w.cycle is not None]
    bad = next((i for i, (g, w) in enumerate(zip(got, kept, strict=False)) if g != w), None)
    assert bad is None and len(got) == len(kept), (
        bad,
        got[bad : bad + 2] if bad is not None else len(got),
        kept[bad : bad + 2] if bad is not None else len(kept),
    )
    assert [f for f in flags if not f.startswith("dropped")] == [], flags[:5]
    assert sum(f.startswith("dropped") for f in flags) == drops, (flags, drops)
    covered = {(w.rec.type, w.lane) for w in want}
    missing = [
        (m.type, lane)
        for m in TYPED
        for lane in range(8)
        if m.type and (ord(m.type), lane) not in covered
    ]
    assert not missing, missing


@cocotb.test()
async def every_type_at_every_alignment_with_gaps(dut: Any) -> None:
    await stream(dut, 39, 700, gaps=0.2, cuts=0.0)


@cocotb.test()
async def no_gaps_inside_frames_and_frames_cut_short(dut: Any) -> None:
    await stream(dut, 40, 700, gaps=0.0, cuts=0.06)


def test_sgx_titan_itch_taps() -> None:
    run("sgx_titan_itch_taps", __file__)
