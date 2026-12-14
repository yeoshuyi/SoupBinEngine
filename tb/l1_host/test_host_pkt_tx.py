"""cocotb tests for host_pkt_tx: frames the host writes reach the line whole, gapless, in order."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, Timer

from tb.runner import run

SLOTS, SLOT_WORDS = 8, 32


@cocotb.test()
async def host_frames_go_out_gapless(dut: Any) -> None:
    rng = random.Random(11)
    Clock(dut.clk, 6, unit="ns").start()
    Clock(dut.host_clk, 10, unit="ns").start()
    dut.rst.value = dut.host_rst.value = 1
    dut.frame_rst.value = 0
    dut.host_wr_en.value = dut.host_hdr_wr_en.value = 0
    dut.host_head.value = 0
    dut.m_axis_tready.value = 1
    await ClockCycles(dut.host_clk, 3)
    dut.rst.value = dut.host_rst.value = 0
    frames: list[tuple[bytes, bool]] = []
    tags: list[int] = []  # each frame's {stamp, ctr, flow}, from header bits 25..20
    for _ in range(80):
        tags.append(rng.getrandbits(6))
        length = rng.choice(
            [0, 60, 64, 65, rng.randrange(1, SLOT_WORDS * 8 + 1), SLOT_WORDS * 8 + 1]
        )
        frames.append((bytes(rng.getrandbits(8) for _ in range(length)), rng.random() < 0.2))

    async def host() -> None:
        head = written = 0
        while written < len(frames):
            await FallingEdge(dut.host_clk)
            tail = int(dut.host_tail.value)
            batch = 0
            while written < len(frames) and (head - tail) % (2 * SLOTS) < SLOTS and batch < 3:
                data, poison = frames[written]
                slot = head % SLOTS
                padded = data.ljust(((len(data) + 7) // 8) * 8, b"\0")
                for k in range(min(len(padded) // 8, SLOT_WORDS)):
                    dut.host_wr_en.value = 1
                    dut.host_wr_addr.value = slot * SLOT_WORDS + k
                    dut.host_wr_data.value = int.from_bytes(padded[8 * k : 8 * k + 8], "little")
                    await FallingEdge(dut.host_clk)
                dut.host_wr_en.value = 0
                dut.host_hdr_wr_en.value = 1
                dut.host_hdr_wr_addr.value = slot
                dut.host_hdr_wr_data.value = len(data) | int(poison) << 17 | tags[written] << 20
                await FallingEdge(dut.host_clk)
                dut.host_hdr_wr_en.value = 0
                head = (head + 1) % (2 * SLOTS)
                written += 1
                batch += 1
            dut.host_head.value = head  # several frames at once
            await ClockCycles(dut.host_clk, rng.choice([0, 5, 50]))

    cocotb.start_soon(host())
    good = [f for f in frames if 0 < len(f[0]) <= SLOT_WORDS * 8]
    good_tags = [t for f, t in zip(frames, tags, strict=True) if 0 < len(f[0]) <= SLOT_WORDS * 8]
    got: list[tuple[bytes, bool]] = []
    got_tags: list[int] = []
    current = b""
    in_frame = False
    for _ in range(40000):
        await FallingEdge(dut.clk)
        dut.m_axis_tready.value = int(rng.random() < 0.8)
        await Timer(1, unit="ns")
        valid = int(dut.m_axis_tvalid.value)
        assert valid or not in_frame, "tvalid dropped inside a frame"
        if valid and int(dut.m_axis_tready.value):
            keep = int(dut.m_axis_tkeep.value)
            raw = int(dut.m_axis_tdata.value).to_bytes(8, "little")
            tag = int(dut.m_stamp.value) << 5 | int(dut.m_ctr.value) << 4 | int(dut.m_flow.value)
            if not current:
                got_tags.append(tag)
            assert tag == got_tags[-1], "the tag holds for the whole frame"
            current += bytes(b for i, b in enumerate(raw) if keep >> i & 1)
            in_frame = not int(dut.m_axis_tlast.value)
            if not in_frame:
                got.append((current, bool(int(dut.m_axis_tuser.value))))
                current = b""
            elif int(dut.m_axis_tuser.value):
                raise AssertionError("tuser only on the last beat")
        if len(got) == len(good):
            break
    await ClockCycles(dut.host_clk, 20)
    assert got == good
    assert got_tags == good_tags
    assert int(dut.host_bad_frames.value) == len(frames) - len(good)
    assert int(dut.host_tail.value) == len(frames) % (2 * SLOTS), "every slot freed"


def test_host_pkt_tx() -> None:
    run("host_pkt_tx", __file__, {"SLOTS": SLOTS, "SLOT_WORDS": SLOT_WORDS})
