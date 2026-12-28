"""cocotb tests for msg_framer: synthetic payloads of length-prefixed records at every alignment.

A model walks the records and gives, for every beat, the lanes' message, offset and index, the
records announced, and the error. Payloads start at every offset modulo 8; messages are often
tiny (down to 0 bytes) so several lengths can complete in one beat. The last record sometimes
runs past the payload (an error). Beats have gaps. As in hdr_parse_l2l4, the payload offset
arrives the cycle after the beat that completes the UDP header and stays valid through the
next frame's first beat.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from tb.runner import run

FW = 16


@dataclass
class Expect:
    lanes: dict[int, tuple[int, int]] = field(default_factory=dict)  # offset -> (index, msg offset)
    records: dict[int, list[tuple[int, int, int]]] = field(default_factory=dict)  # beat -> recs
    error_beat: int | None = None


def model(frame: bytes, pay_off: int, pay_len: int, skip: int, len_w: int) -> Expect:
    e = Expect()
    pay_end = pay_off + pay_len
    p, idx = pay_off + skip, 0
    while p + len_w <= min(pay_end, len(frame)):
        beat = (p + len_w - 1) // 8
        length = int.from_bytes(frame[p : p + len_w], "big")
        start, end = p + len_w, p + len_w + length
        if end > pay_end:
            e.error_beat = beat
            break
        e.records.setdefault(beat, []).append((start, length, idx))
        for o in range(start, end):
            e.lanes[o] = (idx, o - start)
        p, idx = end, idx + 1
    return e


def payload(rng: random.Random, skip: int, len_w: int) -> bytes:
    body = bytearray(rng.randbytes(skip))
    for _ in range(rng.randrange(0, 12)):
        size = rng.choice([0, 1, 2, 3, 5, 5, rng.randrange(1, 70)])
        if len_w == 1:
            size = min(size, 255)
        body += size.to_bytes(len_w, "big") + rng.randbytes(size)
    roll = rng.random()
    if roll < 0.1:  # the last record claims more bytes than the payload has
        body += (rng.randrange(5, 40)).to_bytes(len_w, "big") + rng.randbytes(3)
    elif roll < 0.2:  # a length cut by the payload's end
        body += bytes(rng.randrange(1, len_w + 1) - 1)
    return bytes(body)


@cocotb.test()
async def records_at_every_alignment(dut: Any) -> None:
    skip, len_w = int(dut.HDR_SKIP.value), int(dut.LEN_W.value)
    rng = random.Random(skip * 10 + len_w)
    Clock(dut.clk, 6206, unit="ps").start()
    dut.rst.value = 1
    dut.s_axis_tvalid.value = 0
    dut.pay_valid.value = 0
    dut.pay_off.value = dut.pay_len.value = 0
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    seen = {
        "two_in_a_beat": 0,
        "three_or_more": 0,
        "errors": 0,
        "records": 0,
        "straddled": 0,
        "cut_mid_message": 0,
    }
    # Every pair of short messages, then enough empty messages to fill a beat
    # and a nonempty record whose length and first byte must not be lost.
    cases = []
    for align in range(8):
        for a in range(8):
            for b in range(8):
                sizes = [a, b] + [0] * ((8 + len_w - 1) // len_w) + [45]
                body = bytes(skip) + b"".join(
                    size.to_bytes(len_w, "big") + rng.randbytes(size) for size in sizes
                )
                cases.append((40 + align, body, False))
    for _ in range(500):
        pay_off = rng.randrange(14, 90)
        body = payload(rng, skip, len_w)
        cases.append((pay_off, body, True))
    for pay_off, body, may_cut in cases:
        frame = (
            rng.randbytes(pay_off) + body + rng.randbytes(rng.choice([0, 0, 6])) + rng.randbytes(4)
        )
        if may_cut and rng.random() < 0.25:  # cut short by the receiver, mid-payload
            frame = frame[: rng.randrange(pay_off + skip, pay_off + len(body) + 1)]
        want = model(frame, pay_off, len(body), skip, len_w)
        ready_beat = (pay_off - 1) // 8  # the beat completing the header before the payload
        delay = 1  # cycles after it until pay_valid, as hdr_parse_l2l4 gives it
        nbeats = (len(frame) + 7) // 8
        cycles_since_ready = None
        for k in range(nbeats):
            while rng.random() < 0.2:  # a gap
                dut.s_axis_tvalid.value = 0
                await RisingEdge(dut.clk)
                await FallingEdge(dut.clk)
                if cycles_since_ready is not None:
                    cycles_since_ready += 1
                    if cycles_since_ready >= delay:
                        dut.pay_valid.value, dut.pay_off.value = 1, pay_off
                        dut.pay_len.value = len(body)
            data = frame[8 * k : 8 * k + 8]
            dut.s_axis_tdata.value = int.from_bytes(data.ljust(8, b"\xee"), "little")
            dut.s_axis_tkeep.value = (1 << len(data)) - 1
            dut.s_axis_tlast.value = int(k == nbeats - 1)
            dut.s_axis_tvalid.value = 1
            await Timer(1, unit="ns")
            for j in range(len(data)):
                o = 8 * k + j
                marked = bool(int(dut.lane_msg.value) >> j & 1)
                assert marked == (o in want.lanes), (
                    k,
                    j,
                    o,
                    pay_off,
                    len(body),
                    skip,
                    len_w,
                    sorted(want.records.items()),
                    want.error_beat,
                )
                if marked:
                    off = int(dut.lane_off.value) >> (FW * j) & 0xFFFF
                    idx = int(dut.lane_idx.value) >> (8 * j) & 0xFF
                    assert (idx, off) == want.lanes[o], (k, j, o)
            recs = (
                want.records.get(k, []) if want.error_beat is None or k <= want.error_beat else []
            )
            assert int(dut.accepted.value) == sum(1 << ((s - 1) % 8) for s, _, _ in recs)
            valid = int(dut.rec_valid.value)
            assert valid == (1 << len(recs)) - 1, (k, recs, valid)
            for slot, (start, length, idx) in enumerate(recs):
                got = (
                    int(dut.rec_start.value) >> (FW * slot) & 0xFFFF,
                    int(dut.rec_len.value) >> (FW * slot) & 0xFFFF,
                    int(dut.rec_idx.value) >> (8 * slot) & 0xFF,
                )
                assert got == (start, length, idx), (k, slot)
            error = want.error_beat is not None and k >= want.error_beat
            assert bool(int(dut.error.value)) == error, (k, want.error_beat)
            seen["two_in_a_beat"] += len(recs) == 2
            seen["three_or_more"] += len(recs) >= 3
            seen["records"] += len(recs)
            seen["straddled"] += any((s - len_w) // 8 < k for s, _, _ in recs)
            await RisingEdge(dut.clk)
            await FallingEdge(dut.clk)
            if k == 0:  # the old frame's payload offset is gone a cycle after the first beat
                dut.pay_valid.value = 0
            if k == ready_beat:
                cycles_since_ready = 0
            if cycles_since_ready is not None:
                cycles_since_ready += 1
                if cycles_since_ready >= delay:
                    dut.pay_valid.value, dut.pay_off.value = 1, pay_off
                    dut.pay_len.value = len(body)
        seen["errors"] += want.error_beat is not None
        seen["cut_mid_message"] += (len(frame) - 1) in want.lanes
        dut.s_axis_tvalid.value = 0
    if len_w == 1:
        del seen["straddled"]  # a one-byte length never straddles two beats
    if len_w == 4:
        del seen["three_or_more"]  # at most two four-byte lengths fit
    assert min(seen.values()) >= 20, seen


@pytest.mark.parametrize(("skip", "len_w"), [(20, 2), (16, 1), (20, 3), (24, 4)])
def test_msg_framer(skip: int, len_w: int) -> None:
    run("msg_framer", __file__, {"HDR_SKIP": skip, "LEN_W": len_w}, tag=f"s{skip}_w{len_w}")
