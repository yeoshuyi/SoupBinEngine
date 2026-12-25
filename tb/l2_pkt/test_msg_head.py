"""cocotb tests for msg_head: each record's first byte, offset and length in the beat that
carries it, as msg_framer announces the records.

The bench plays the framer: frames of length-prefixed records (2-byte lengths, at most two
completing in one beat, as the framer allows) at random places, with gaps between beats. Each
record is announced in the beat where its length completes. The heads must come in that beat, or
in the next one for a record whose length ends in lane 7, first two in stream order; a third in
one beat is lost, and a record of length 0 gives no head. Frames cut short end inside a record:
one whose first byte is past the end (in a lane tkeep leaves out) gives no head.
"""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from tb.runner import run

Head = tuple[int, int, int]  # (frame offset, length, first byte)


def records(rng: random.Random, size: int) -> list[tuple[int, int]]:
    """(length field's offset, record length) of records laid end to end from a random start;
    no more than two lengths complete in one beat."""
    out: list[tuple[int, int]] = []
    at = rng.randrange(16, 40)
    while True:
        length = rng.choice([0, 1, 2, 3, 5, 7, 12, rng.randrange(1, 60)])
        if at + 2 + length > size:
            return out
        ends = [(p + 1) // 8 for p, _ in out[-2:]] + [(at + 1) // 8]
        if len(ends) == 3 and len(set(ends)) == 1:  # a third length in the beat: the framer's
            prev_at, prev_len = out.pop()  # limit, so make the last record longer
            out.append((prev_at, prev_len + 8))
            at += 8
            continue
        out.append((at, length))
        at += 2 + length


@cocotb.test()
async def heads_in_their_beat_in_stream_order(dut: Any) -> None:
    rng = random.Random(139)
    Clock(dut.clk, 6206, unit="ps").start()
    dut.rst.value = 1
    dut.s_axis_tvalid.value = dut.s_axis_tlast.value = dut.s_axis_tdata.value = 0
    dut.s_axis_tkeep.value = 0
    dut.rec_valid.value = dut.rec_start.value = dut.rec_len.value = 0
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    got: list[tuple[int, list[Head], bool, int]] = []
    want: list[tuple[int, list[Head], bool, int]] = []
    beats = 0
    cuts_past_end = 0  # records announced whose first byte the cut took
    for _ in range(400):
        size = rng.randrange(40, 200)
        frame = bytearray(rng.randbytes(size))
        recs = records(rng, size)
        for at, length in recs:
            frame[at : at + 2] = length.to_bytes(2, "big")
        if recs and rng.random() < 0.2:  # cut short, inside or just after a length
            at = rng.choice(recs)[0]
            size = at + rng.choice([2, 3])
            del frame[size:]
        nbeats = (size + 7) // 8
        cuts_past_end += any(at + 2 == size for at, _ in recs)
        announce: dict[int, list[tuple[int, int]]] = {}
        for at, length in recs:
            if at + 2 <= size:  # the framer announces lengths it has seen whole
                announce.setdefault((at + 1) // 8, []).append((at + 2, length))
        for k in range(nbeats):
            starts = [
                (s, n)
                for s, n in sorted(r for rs in announce.values() for r in rs)
                if n and s // 8 == k and s < size
            ]
            heads = [(s, n, frame[s]) for s, n in starts]
            want.append((beats, heads[:2], len(heads) > 2, 8 * k))
            while rng.random() < 0.25:
                dut.s_axis_tvalid.value = dut.rec_valid.value = 0
                await FallingEdge(dut.clk)
            beat = bytes(frame[8 * k : 8 * k + 8])
            dut.s_axis_tdata.value = int.from_bytes(beat.ljust(8, b"\xee"), "little")
            dut.s_axis_tkeep.value = (1 << len(beat)) - 1
            dut.s_axis_tvalid.value = 1
            dut.s_axis_tlast.value = int(k == nbeats - 1)
            rs = announce.get(k, [])
            dut.rec_valid.value = (1 << len(rs)) - 1
            dut.rec_start.value = sum(s << (16 * i) for i, (s, _) in enumerate(rs))
            dut.rec_len.value = sum(n << (16 * i) for i, (_, n) in enumerate(rs))
            await RisingEdge(dut.clk)  # the heads, before the edge
            v = int(dut.head_valid.value)
            pos, ln, by = (int(getattr(dut, f"head_{n}").value) for n in ("pos", "len", "byte"))
            got.append(
                (
                    beats,
                    [
                        (pos >> 16 * i & 0xFFFF, ln >> 16 * i & 0xFFFF, by >> 8 * i & 0xFF)
                        for i in range(2)
                        if v >> i & 1
                    ],
                    bool(int(dut.lost.value)),
                    int(dut.beat_at.value),
                )
            )
            beats += 1
            await FallingEdge(dut.clk)
        dut.s_axis_tvalid.value = dut.rec_valid.value = dut.s_axis_tlast.value = 0
        for _ in range(rng.choice([0, 1, 3])):
            await FallingEdge(dut.clk)
    await Timer(1, unit="ns")
    bad = next((i for i, (g, w) in enumerate(zip(got, want, strict=True)) if g != w), None)
    assert bad is None, (got[bad], want[bad])
    assert any(lost for _, _, lost, _ in want)
    assert sum(len(h) == 2 for _, h, _, _ in want) > 100
    assert any(s % 8 == 0 for _, h, _, _ in want for s, _, _ in h)  # waited a beat
    assert cuts_past_end > 20, cuts_past_end


def test_msg_head() -> None:
    run("msg_head", __file__)
