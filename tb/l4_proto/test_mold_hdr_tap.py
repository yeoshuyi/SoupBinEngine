"""cocotb tests for mold_hdr_tap: the MoldUDP64 header's session, sequence number and message
count, read at every alignment with gaps between beats, two cycles after the header's last
byte; payloads shorter than the header and frames cut inside it give no header."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge
from cocotb.utils import get_sim_time

from tb.runner import run

HEADER = 20
PERIOD_PS = 6206


def now() -> int:
    """The cycle, counted at the falling edges where the bench drives and reads."""
    return int(get_sim_time("ps")) // PERIOD_PS


@dataclass
class Sent:
    beats: list[int]  # the cycle of each beat
    end: int  # the cycle after the last beat


class Bench:
    """Drives frames as the header parser and MAC give them, counting cycles."""

    def __init__(self, dut: Any, rng: random.Random, gaps: float = 0.2) -> None:
        self.dut, self.rng, self.gaps = dut, rng, gaps

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, PERIOD_PS, unit="ps").start()
        dut.rst.value = 1
        dut.s_axis_tvalid.value = dut.s_axis_tlast.value = 0
        dut.s_axis_tdata.value = dut.s_axis_tkeep.value = 0
        dut.pay_valid.value = dut.pay_off.value = dut.pay_len.value = 0
        await ClockCycles(dut.clk, 2)
        await FallingEdge(dut.clk)
        dut.rst.value = 0

    async def tick(self) -> None:
        await RisingEdge(self.dut.clk)
        await FallingEdge(self.dut.clk)

    async def frame(self, frame: bytes, pay_off: int, pay_len: int) -> Sent:
        dut = self.dut
        nbeats = (len(frame) + 7) // 8
        ready = (pay_off - 1) // 8  # the beat completing the header before the payload
        since: int | None = None
        sent = Sent([], 0)

        def pay() -> None:
            if since is not None and since >= 1:
                dut.pay_valid.value, dut.pay_off.value, dut.pay_len.value = 1, pay_off, pay_len

        for k in range(nbeats):
            while self.rng.random() < self.gaps:
                dut.s_axis_tvalid.value = 0
                await self.tick()
                if since is not None:
                    since += 1
                    pay()
            data = frame[8 * k : 8 * k + 8]
            dut.s_axis_tdata.value = int.from_bytes(data.ljust(8, b"\xee"), "little")
            dut.s_axis_tkeep.value = (1 << len(data)) - 1
            dut.s_axis_tlast.value = int(k == nbeats - 1)
            dut.s_axis_tvalid.value = 1
            sent.beats.append(now())
            await self.tick()
            if k == 0:  # the previous frame's payload offset is gone a cycle after the first beat
                dut.pay_valid.value = 0
            if k == ready:
                since = 0
            if since is not None:
                since += 1
                pay()
        dut.s_axis_tvalid.value = dut.s_axis_tlast.value = 0
        sent.end = now()
        return sent


def mold_frame(rng: random.Random) -> tuple[bytes, int, int, bytes | None]:
    """(frame, pay_off, pay_len, the header it carries or None)."""
    pay_off = rng.randrange(14, 90)
    body = rng.randbytes(rng.choice([HEADER, HEADER + 2, rng.randrange(HEADER, 120)]))
    if rng.random() < 0.1:
        body = rng.randbytes(rng.randrange(0, HEADER))  # shorter than the header
    frame = rng.randbytes(pay_off) + body + rng.randbytes(rng.choice([0, 4, 9]))
    header: bytes | None = body[:HEADER] if len(body) >= HEADER else None
    if rng.random() < 0.15:  # cut short by the receiver
        frame = frame[: rng.randrange(pay_off + 1, len(frame) + 1)]
        if len(frame) < pay_off + HEADER:
            header = None
    return frame, pay_off, len(body), header


async def watch(dut: Any, got: list[tuple[int, bytes]]) -> None:
    while True:
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
        if int(dut.hdr_valid.value):
            raw = (
                int(dut.session.value).to_bytes(10, "big")
                + int(dut.seq_num.value).to_bytes(8, "big")
                + int(dut.count.value).to_bytes(2, "big")
            )
            got.append((now(), raw))


@cocotb.test()
async def headers_at_every_alignment(dut: Any) -> None:
    rng = random.Random(38)
    bench = Bench(dut, rng)
    await bench.start()
    got: list[tuple[int, bytes]] = []
    cocotb.start_soon(watch(dut, got))
    want: list[bytes] = []
    aligned: set[int] = set()
    seen = {"short": 0, "cut": 0}
    for _ in range(400):
        frame, pay_off, pay_len, header = mold_frame(rng)
        if header is not None:
            want.append(header)
            aligned.add(pay_off % 8)
        seen["short"] += pay_len < HEADER
        seen["cut"] += pay_len >= HEADER and header is None
        await bench.frame(frame, pay_off, pay_len)
        for _ in range(rng.choice([0, 1, 3])):
            await bench.tick()
    for _ in range(4):
        await bench.tick()
    heads = [h for _, h in got]
    first = next((i for i, (a, b) in enumerate(zip(heads, want, strict=False)) if a != b), None)
    assert heads == want, (len(heads), len(want), first)
    assert aligned == set(range(8)) and seen["short"] >= 10 and seen["cut"] >= 10, seen


@cocotb.test()
async def the_header_comes_two_cycles_after_its_last_byte(dut: Any) -> None:
    rng = random.Random(1)
    bench = Bench(dut, rng, gaps=0.0)
    await bench.start()
    got: list[tuple[int, bytes]] = []
    cocotb.start_soon(watch(dut, got))
    for pay_off in range(42, 50):
        body = rng.randbytes(40)
        sent = await bench.frame(rng.randbytes(pay_off) + body, pay_off, len(body))
        for _ in range(4):
            await bench.tick()
        last_beat = sent.beats[(pay_off + HEADER - 1) // 8]
        assert got[-1] == (last_beat + 2, body[:HEADER]), (pay_off, got[-1][0], last_beat)


@cocotb.test()
async def busy_holds_from_the_payload_until_the_header(dut: Any) -> None:
    """A verdict waits on busy: high from pay_valid until hdr_valid, or dropped by the last beat
    of a frame cut inside its header."""
    rng = random.Random(2)
    bench = Bench(dut, rng, gaps=0.0)
    await bench.start()
    body = rng.randbytes(40)
    frame = rng.randbytes(42) + body
    trace: list[tuple[int, int, int]] = []  # (cycle, busy, hdr_valid)
    cocotb.start_soon(sample(dut, trace))
    sent = await bench.frame(frame[: 42 + 19], 42, len(body))  # one header byte short
    for _ in range(3):
        await bench.tick()
    cut = [(b, h) for c, b, h in trace if c > sent.beats[0]]
    assert any(b for b, _ in cut) and not any(h for _, h in cut)
    assert not any(b for c, b, _ in trace if c > sent.beats[-1])  # dropped by the last beat
    sent = await bench.frame(frame, 42, len(body))  # whole: busy until the header comes
    for _ in range(3):
        await bench.tick()
    whole = [(c, b, h) for c, b, h in trace if c > sent.beats[0]]
    rise = next(c for c, b, _ in whole if b)
    header = next(c for c, _, h in whole if h)
    assert [c for c, b, _ in whole if b] == list(range(rise, header))  # then falls as it comes


async def sample(dut: Any, out: list[tuple[int, int, int]]) -> None:
    while True:
        await FallingEdge(dut.clk)
        out.append((now(), int(dut.busy.value), int(dut.hdr_valid.value)))


def test_mold_hdr_tap() -> None:
    run("mold_hdr_tap", __file__)
