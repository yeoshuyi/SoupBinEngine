"""cocotb tests for moldudp64_rx: MoldUDP64 packets from the Python encoder, at any alignment
with gaps, give the events the Python model gives, four cycles after the header's last byte; a
session moves only on its frame's good verdict; and without gaps the messages the events mark as
new are the ones the host's Sequencer delivers."""

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.triggers import FallingEdge, RisingEdge

from sw.book.sequencer import Sequencer
from sw.proto.moldudp64 import Packet
from tb.l4_proto.test_mold_hdr_tap import HEADER, Bench, now
from tb.lib.mold_rx import (
    EV_DUP,
    EV_END,
    EV_GAP,
    EV_LATE,
    EV_NEW,
    EV_OVERLAP,
    EV_UNKNOWN,
    Event,
    Tracker,
)
from tb.runner import run

SESSIONS = ["PART0", "PART1", "PART2", "PART3", "PART4"]


def name_of(session: str) -> bytes:
    return Packet(session, 1).encode()[:10]


async def write(dut: Any, model: Tracker, idx: int, session: str, exp: int, learn: bool) -> None:
    await FallingEdge(dut.clk)
    dut.h_wr.value, dut.h_idx.value = 1, idx
    dut.h_name.value = int.from_bytes(name_of(session), "big")
    dut.h_expected.value, dut.h_valid.value, dut.h_learn.value = exp, 1, learn
    await FallingEdge(dut.clk)
    dut.h_wr.value = 0
    model.write(idx, name_of(session), exp, True, learn)


async def start(dut: Any, rng: random.Random, gaps: float = 0.2) -> Bench:
    for name in ("end_valid", "end_ok", "h_wr", "h_idx", "h_name", "h_expected", "h_valid"):
        getattr(dut, name).value = 0
    dut.h_learn.value = dut.h_rd_idx.value = 0
    bench = Bench(dut, rng, gaps)
    await bench.start()
    return bench


async def watch(dut: Any, got: list[tuple[int, Event]]) -> None:
    while True:
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
        if int(dut.ev_valid.value):
            ev = int(dut.ev.value)
            gap = ev == EV_GAP
            got.append(
                (
                    now(),
                    Event(
                        ev,
                        0 if ev == EV_UNKNOWN else int(dut.ev_sess.value),
                        int(dut.ev_seq.value),
                        int(dut.ev_count.value),
                        int(dut.ev_skip.value),
                        int(dut.ev_gap_first.value) if gap else 0,
                        int(dut.ev_gap_count.value) if gap else 0,
                    ),
                )
            )


async def send(dut: Any, bench: Bench, rng: random.Random, payload: bytes, ok: bool,
               cut: int | None = None) -> list[int]:  # fmt: skip
    """One frame with `payload` as its UDP payload, then its verdict 0..3 cycles after the last
    beat; returns the cycle of each beat."""
    pay_off = rng.randrange(14, 90)
    frame = rng.randbytes(pay_off) + payload + rng.randbytes(rng.choice([0, 4]))
    if cut is not None:
        frame = frame[: pay_off + cut]
    sent = await bench.frame(frame, pay_off, len(payload))
    for _ in range(rng.randrange(0, 4)):
        await bench.tick()
    dut.end_valid.value, dut.end_ok.value = 1, ok
    await bench.tick()
    dut.end_valid.value = 0
    for _ in range(rng.randrange(0, 3)):
        await bench.tick()
    return sent.beats


def packet(rng: random.Random, model: Tracker, session: str) -> Packet:
    entry = next((e for e in model.entries if e.valid and e.name == name_of(session)), None)
    exp = entry.expected if entry else rng.randrange(1, 500)
    n = rng.choice([0, 1, 1, 2, 3, 6])
    roll = rng.random()
    if roll < 0.03:
        return Packet(session, exp, end_of_session=True)
    if roll < 0.5:
        seq = exp
    elif roll < 0.65:
        seq = exp + rng.randrange(1, 5)
    elif roll < 0.8 and entry is not None and entry.gap is not None:
        seq, n = rng.randrange(*entry.gap), rng.randrange(1, 3)
    else:
        seq, n = max(1, exp - rng.randrange(1, 6)), rng.randrange(1, 8)
    return Packet(session, seq, tuple(rng.randbytes(rng.randrange(0, 30)) for _ in range(n)))


@cocotb.test()
async def events_match_the_model_on_a_stream(dut: Any) -> None:
    rng = random.Random(38)
    size = int(dut.S.value)
    model = Tracker(size)
    bench = await start(dut, rng)
    for i in range(size):
        await write(dut, model, i, SESSIONS[i], rng.randrange(1, 50), rng.random() < 0.5)
    got: list[tuple[int, Event]] = []
    cocotb.start_soon(watch(dut, got))
    want: list[Event] = []
    seen: dict[str, int] = {}
    for _ in range(800):
        session = rng.choice(SESSIONS[: size + 1])
        p = packet(rng, model, session)
        payload = p.encode()
        ok = rng.random() < 0.9
        cut = None
        if rng.random() < 0.08:  # cut short inside the header, or after it
            cut = rng.randrange(1, len(payload) + 1)
        if rng.random() < 0.05:  # another protocol: a payload shorter than the header
            payload, cut = rng.randbytes(rng.randrange(0, HEADER)), None
        elif cut is None or cut >= HEADER:
            head = payload[:HEADER]
            want.append(
                model.header(
                    head[:10], int.from_bytes(head[10:18], "big"), int.from_bytes(head[18:], "big")
                )
            )
            seen[str(want[-1].ev)] = seen.get(str(want[-1].ev), 0) + 1
        seen["bad"] = seen.get("bad", 0) + (not ok)
        await send(dut, bench, rng, payload, ok, cut)
        model.verdict(ok)
    for _ in range(6):
        await bench.tick()
    events = [e for _, e in got]
    first = next((i for i, (a, b) in enumerate(zip(events, want, strict=False)) if a != b), None)
    assert events == want, (len(events), len(want), first)
    for ev in (EV_NEW, EV_GAP, EV_DUP, EV_OVERLAP, EV_LATE, EV_UNKNOWN):
        assert seen.get(str(ev), 0) >= 15, seen
    assert seen.get(str(EV_END), 0) >= 5, seen
    assert seen["bad"] >= 30, seen
    for i in range(size):  # and the entries stand where the model's do
        dut.h_rd_idx.value = i
        await bench.tick()
        assert int(dut.h_rd_expected.value) == model.entries[i].expected, i


@cocotb.test()
async def without_gaps_the_new_messages_are_the_sequencers(dut: Any) -> None:
    """Duplicates and overlaps but no gap: what the events mark new, message by message, is what
    sw/book/sequencer.py delivers."""
    rng = random.Random(7)
    model = Tracker(int(dut.S.value))
    bench = await start(dut, rng)
    await write(dut, model, 0, "PART0", 1, False)
    got: list[tuple[int, Event]] = []
    cocotb.start_soon(watch(dut, got))
    host = Sequencer()
    sent: list[Packet] = []
    delivered: list[tuple[int, bytes]] = []
    nxt = 1
    for _ in range(300):
        start_at = max(1, nxt - rng.randrange(0, 4)) if rng.random() < 0.4 else nxt
        n = rng.randrange(1, 6)
        msgs = tuple(f"m{s}".encode() for s in range(start_at, start_at + n))
        p = Packet("PART0", start_at, msgs)
        nxt = max(nxt, start_at + n)
        sent.append(p)
        delivered += host.receive(p)
        await send(dut, bench, rng, p.encode(), True)
    for _ in range(6):
        await bench.tick()
    marked: list[tuple[int, bytes]] = []
    for (_, e), p in zip(got, sent, strict=True):
        assert e.ev != EV_GAP
        if e.ev in (EV_NEW, EV_OVERLAP):
            marked += list(enumerate(p.messages, start=p.sequence))[e.skip :]
    assert marked == delivered and len(delivered) == nxt - 1


@cocotb.test()
async def the_event_comes_four_cycles_after_the_headers_last_byte(dut: Any) -> None:
    rng = random.Random(3)
    model = Tracker(int(dut.S.value))
    bench = await start(dut, rng, gaps=0.0)
    await write(dut, model, 0, "PART0", 5, False)
    got: list[tuple[int, Event]] = []
    cocotb.start_soon(watch(dut, got))
    for pay_off in range(42, 50):
        payload = Packet("PART0", 5, (b"x" * 30,)).encode()
        frame = rng.randbytes(pay_off) + payload
        beats = (await bench.frame(frame, pay_off, len(payload))).beats
        for _ in range(6):
            await bench.tick()
        last = beats[(pay_off + HEADER - 1) // 8]
        assert got[-1][0] == last + 4, (pay_off, got[-1][0], last)


@pytest.mark.parametrize("s", [4, 1])
def test_moldudp64_rx(s: int) -> None:
    run("moldudp64_rx", __file__, {"S": s}, tag=f"s{s}")
