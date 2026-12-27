"""cocotb tests for eth_rx_ll: raw transceiver words in, frames and FCS verdicts out.

Two sources of line data:
- the clause 49 reference models (encoder, scrambler, serialiser) at every kind of bit offset;
- the unmodified BSP transmitter: `capture_bsp_tx` runs on bsp_eth_mac_pcs and records its raw
  words, which the eth_rx_ll tests then replay.

The FCS verdict's place against the frame is measured too (verdict_against_the_last_byte): it is
what the card model's VERDICT_DELAY stands for. eth_rx_fcs sits after the clock crossing, so from
the early block of a frame's last byte the stages are: the deframer's m_axis register (1), then
eth_rx_fcs's two, so fcs_valid is high 3 cycles after the terminate block (4 after a lane-4 frame
that ends in lanes 5..7, whose last beat goes a cycle later). The terminate block is the last
byte's block or the next one. From the early block of byte 0, t0, fcs_valid comes 3 or 4 cycles
(lane 0) or 4 cycles (lane 4) after beat (len - 1) // 8, len being the frame with its FCS, not
counting cycles the receive gearbox leaves empty. The model counts from 2 cycles before t0 (the
FIFO write and the synchroniser), so the registered verdict is first high 2 + 4 = 6 cycles after
the last byte's beat, for the slowest alignment. The trigger's poison is registered too, so that
no combinational path runs from the verdict into the transmit path; VERDICT_DELAY is therefore 7,
the first cycle that register can have used it.
"""

from __future__ import annotations

import json
import os
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge
from cocotbext.axi import AxiStreamBus, AxiStreamFrame, AxiStreamSource

from sw.hal.mock_t2t import VERDICT_DELAY
from tb.lib.baser import ERROR, Block, Scrambler, bits_of, encode, idle_block, words_of
from tb.lib.eth import LaneStream, fcs, with_fcs
from tb.runner import build_dir_for, run

CAPTURE_ENV = "ETH_RX_LL_CAPTURE"
RX_PS, CLK_PS = 6206, 6144  # recovered clock vs a 1 % faster shared clock
SOF_BEFORE_EARLY = 2  # cycles the model's count starts before the early view shows block 0
POISON_REGISTER = 1  # the trigger's registered poison level, after the verdict


def _line_words(stream: LaneStream, offset: int, lead_idles: int) -> list[int]:
    scramble = Scrambler()
    blocks = [idle_block()] * lead_idles + stream.blocks() + [idle_block()] * 100
    return words_of(bits_of((h, scramble(p)) for h, p in blocks), offset)


async def _receive(
    dut: Any,
    words: list[int],
    rx_reset: range = range(0),
    probe: Callable[[], None] | None = None,
) -> tuple[list[tuple[bytes, bool]], list[bool]]:
    """Play raw words into the receiver, holding rx_rst while the word index is in `rx_reset`;
    return (frame bytes, tuser) per frame and FCS verdicts."""
    Clock(dut.rx_clk, RX_PS, unit="ps").start()
    Clock(dut.clk, CLK_PS, unit="ps").start()
    dut.rx_rst.value = 1
    dut.rst.value = 1
    dut.serdes_rx_data.value = 0
    await ClockCycles(dut.rx_clk, 3)
    dut.rx_rst.value = 0
    dut.rst.value = 0
    frames: list[tuple[bytes, bool]] = []
    verdicts: list[bool] = []

    async def collect() -> None:
        current = b""
        while True:
            await FallingEdge(dut.clk)
            if probe is not None:
                probe()
            if int(dut.fcs_valid.value):
                verdicts.append(bool(int(dut.fcs_bad.value)))
            if int(dut.m_axis_tvalid.value):
                keep = int(dut.m_axis_tkeep.value)
                data = int(dut.m_axis_tdata.value).to_bytes(8, "little")
                current += bytes(b for i, b in enumerate(data) if keep >> i & 1)
                if int(dut.m_axis_tlast.value):
                    frames.append((current, bool(int(dut.m_axis_tuser.value))))
                    current = b""

    cocotb.start_soon(collect())
    for i, word in enumerate(words):
        await RisingEdge(dut.rx_clk)
        dut.serdes_rx_data.value = word
        dut.rx_rst.value = int(i in rx_reset)
    # The line data ends with idles, so everything has drained; past the end the input is frozen.
    assert int(dut.block_lock.value), "block lock lost or never reached"
    assert not int(dut.cdc_overflow.value)
    return frames, verdicts


@cocotb.test()
async def reference_line_at_bit_offsets(dut: Any) -> None:
    rng = random.Random(11)
    for offset in (0, 1, 31, 63):
        stream = LaneStream()
        good = []
        for _ in range(40):
            payload = bytes(rng.getrandbits(8) for _ in range(rng.randint(60, 400)))
            ok = rng.random() < 0.8
            good.append(ok)
            stream.add(with_fcs(payload, ok), rng.choice((0, 4)), rng.randint(5, 30))
        frames, verdicts = await _receive(dut, _line_words(stream, offset, 1200))
        assert [f for f, _ in frames] == [p.data for p in stream.frames], f"offset {offset}"
        assert not any(cut for _, cut in frames)
        assert verdicts == [not ok for ok in good]


@dataclass
class _Seen:
    """The cycles of one frame's early blocks, by block number."""

    shift: int = 0
    blocks: dict[int, int] = field(default_factory=dict)
    terminate: int = 0


@cocotb.test()
async def verdict_against_the_last_byte(dut: Any) -> None:
    """Every length modulo 8 on both start lanes: the cycle of fcs_valid against the early blocks
    of the frame's last byte, of its end and of byte 0."""
    lengths = [n for _ in range(3) for n in range(64, 72)]  # with the FCS
    sent = [(n, lane) for n in lengths for lane in (0, 4)]
    stream = LaneStream()
    rng = random.Random(55)
    for n, lane in sent:
        stream.add(with_fcs(bytes(rng.getrandbits(8) for _ in range(n - 4))), lane, gap=24)
    frames: list[_Seen] = []
    verdicts: list[int] = []
    cycle = 0

    def probe() -> None:
        nonlocal cycle
        cycle += 1
        if int(dut.early_valid.value):
            blk = int(dut.early_blk.value)
            if blk == 0:
                frames.append(_Seen(int(dut.early_shift.value)))
            frames[-1].blocks[blk] = cycle
            if int(dut.early_last.value):
                frames[-1].terminate = cycle
        if int(dut.fcs_valid.value):
            assert not int(dut.fcs_bad.value)
            verdicts.append(cycle)

    await _receive(dut, _line_words(stream, 0, 1200), probe=probe)
    assert len(frames) == len(verdicts) == len(sent)
    measured: dict[tuple[int, int], set[int]] = {}  # (lane, len % 8): offsets without a gap
    for (n, lane), seen, verdict in zip(sent, frames, verdicts, strict=True):
        assert seen.shift == lane // 4
        t0 = seen.blocks[0]
        last_block = (n - 1 + lane) // 8
        last = seen.blocks[last_block]
        # the check is a pipeline behind the deframer: the gearbox's gaps cannot move it
        tail = int(lane == 4 and (n + lane) % 8 > 4)
        assert verdict == seen.terminate + 3 + tail, (n, lane)
        # the terminate block holds the last byte, or follows the block that does
        assert max(seen.blocks) - last_block in (0, 1)
        if seen.terminate - t0 == max(seen.blocks):  # no gap between the frame's blocks
            assert verdict - last in (3, 4), (n, lane)
            measured.setdefault((lane, n % 8), set()).add(verdict - t0 - (n - 1) // 8)
    assert len(measured) == 16, f"a length class only ever had a gap: {sorted(measured)}"
    dut._log.info("fcs_valid - t0 - beat(len - 1), by (lane, len %% 8): %s", measured)
    for (lane, rest), offsets in measured.items():
        assert offsets == {4 if lane == 4 or rest == 0 else 3}, (lane, rest, offsets)
    slowest = max(max(o) for o in measured.values())
    assert SOF_BEFORE_EARLY + slowest + POISON_REGISTER == VERDICT_DELAY


@cocotb.test()
async def receive_reset_mid_frame_cuts_the_frame(dut: Any) -> None:
    """A transceiver RX reset drops block lock without an invalid block crossing; the frame it
    interrupts must end cut, not be joined to whatever crosses after relock."""
    stream = LaneStream()
    sent = [
        with_fcs(bytes((i * k + k) & 0xFF for i in range(n))) for k, n in ((3, 2000), (5, 1500))
    ]
    for data in sent:
        stream.add(data, 0, gap=12)
    last = with_fcs(bytes(range(200)))
    stream.add(last, 0, gap=8 * 600)  # long after relock, however many slips it takes
    lead = 1200
    first_word = (lead + stream.frames[0].start_char // 8) * 66 // 64
    reset = range(first_word + 60, first_word + 64)  # 60 blocks into the first frame
    frames, _ = await _receive(dut, _line_words(stream, 0, lead), reset)
    assert frames[0][1] and sent[0].startswith(frames[0][0]), "the first frame ends cut"
    assert frames[-1] == (last, False), "frames after relock come out"
    for data, cut in frames[1:-1]:
        assert not cut and data in sent, f"a {len(data)}-byte frame that was never sent"


def _own_blocks(data: bytes, lane: int) -> list[Block]:
    """One frame's blocks, idles on both sides."""
    stream = LaneStream()
    stream.add(data, lane, gap=16)
    return stream.blocks()


def _terminate_at(data: bytes, lane: int) -> int:
    """The index of the terminate block in `_own_blocks`: the character after the start character,
    the preamble and the frame."""
    stream = LaneStream()
    stream.add(data, lane, gap=16)
    return (stream.frames[0].start_char + 8 + len(data)) // 8


@cocotb.test()
async def one_verdict_per_start(dut: Any) -> None:
    """Every sof is answered by exactly one fcs_valid, in order, however the frame ends: whole,
    a runt down to no byte at all, cut by an error block, a bad sync header or idles where its
    terminate should be, cut by the next start, or cut when block lock is lost. A start the
    deframer drops has neither. t2t_inflight takes the first verdict after an order as its
    frame's."""
    rng = random.Random(189)

    def payload(n: int) -> bytes:
        return bytes(rng.getrandbits(8) for _ in range(n))

    blocks: list[Block] = []
    want: list[bool] = []  # fcs_bad of each frame that starts

    def whole(length: int, lane: int) -> None:
        blocks.extend(_own_blocks(with_fcs(payload(length)), lane))
        want.append(False)

    error = encode(int.from_bytes(bytes([ERROR] * 8), "little"), 0xFF)
    for lane in (0, 4):
        whole(100, lane)
        for n in range(9):  # runts, with no FCS that could be right
            blocks.extend(_own_blocks(bytes([0xA5] * n), lane))
            want.append(True)
        data = with_fcs(payload(120))
        end = _terminate_at(data, lane)
        for broken in (error, (0b00, 0), idle_block()):
            own = _own_blocks(data, lane)
            own[end if broken == idle_block() else end - 5] = broken
            blocks.extend(own)
            want.append(True)
            whole(60, lane)
        # no terminate: the next frame's start block cuts it, then ends as usual
        for next_lane in (0, 4):
            own = _own_blocks(data, lane)
            following = _own_blocks(with_fcs(payload(64)), next_lane)
            first = next(i for i, b in enumerate(following) if b != idle_block())
            blocks.extend(own[:end] + following[first:])
            want.extend((True, False))
    # a lane-4 frame ending in lanes 5..7 with a lane-0 start right behind: no sof, no verdict
    stream = LaneStream()
    stream.add(with_fcs(payload(61)), 4, gap=16)
    stream.add(with_fcs(payload(60)), 0, gap=0)
    blocks.extend(stream.blocks())
    want.append(False)
    # block lock lost 60 blocks into a long frame, by a receive reset; then a frame after relock
    lead = 1200
    reset_at = (lead + len(blocks) + 60) * 66 // 64
    blocks.extend(_own_blocks(with_fcs(payload(2000)), 0))
    want.append(True)
    blocks.extend([idle_block()] * 600)
    whole(200, 0)

    scramble = Scrambler()
    line = [idle_block()] * lead + blocks + [idle_block()] * 100
    words = words_of(bits_of((h, scramble(p)) for h, p in line), 0)

    starts, verdicts = 0, []

    def probe() -> None:
        nonlocal starts
        starts += int(dut.sof.value)
        if int(dut.fcs_valid.value):
            verdicts.append(bool(int(dut.fcs_bad.value)))
            assert len(verdicts) <= starts, "a verdict with no frame"

    await _receive(dut, words, range(reset_at, reset_at + 4), probe)
    assert starts == len(want)
    assert verdicts == want


@cocotb.test()
async def capture_bsp_tx(dut: Any) -> None:
    """Run on the BSP MAC/PCS: send frames and record the raw transmitted words."""
    Clock(dut.tx_clk, RX_PS, unit="ps").start()
    Clock(dut.rx_clk, RX_PS, unit="ps").start()
    dut.serdes_rx_data.value = 0
    dut.rx_rst.value = 1
    source = AxiStreamSource(AxiStreamBus.from_prefix(dut, "s_axis_tx"), dut.tx_clk, dut.tx_rst)
    dut.tx_rst.value = 1
    await ClockCycles(dut.tx_clk, 4)
    dut.tx_rst.value = 0
    rng = random.Random(12)
    payloads = [bytes(rng.getrandbits(8) for _ in range(rng.randint(60, 300))) for _ in range(60)]
    words: list[int] = []

    async def record() -> None:
        while True:
            await RisingEdge(dut.tx_clk)
            words.append(int(dut.serdes_tx_data.value))

    cocotb.start_soon(record())
    await ClockCycles(dut.tx_clk, 1500)  # idles long enough for the receiver to lock
    poisoned = set(rng.sample(range(len(payloads)), 6))
    for i, p in enumerate(payloads):
        await source.send(AxiStreamFrame(p, tuser=int(i in poisoned)))
    await source.wait()
    await ClockCycles(dut.tx_clk, 100)
    path = Path(os.environ[CAPTURE_ENV])
    path.write_text(
        json.dumps(
            {"words": words, "payloads": [p.hex() for p in payloads], "poisoned": sorted(poisoned)}
        )
    )


@cocotb.test()
async def bsp_tx_frames_arrive(dut: Any) -> None:
    capture = json.loads(Path(os.environ[CAPTURE_ENV]).read_text())
    payloads = [bytes.fromhex(p) for p in capture["payloads"]]
    frames, verdicts = await _receive(dut, capture["words"])
    assert [f[:-4] for f, _ in frames] == payloads
    assert [f[-4:] == fcs(p) for (f, _), p in zip(frames, payloads, strict=True)] == [
        i not in capture["poisoned"] for i in range(len(payloads))
    ]
    assert verdicts == [i in capture["poisoned"] for i in range(len(payloads))]


@pytest.mark.parametrize("sync_stages", [2, 1])
def test_eth_rx_ll(sync_stages: int, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = build_dir_for("eth_rx_ll", {"SYNC_STAGES": sync_stages}) / "bsp_tx_capture.json"
    capture.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(CAPTURE_ENV, str(capture))
    run(
        "bsp_eth_mac_pcs",
        __file__,
        {"DATA_W": 64},
        test_filter="capture_bsp_tx",
        tag=f"capture{sync_stages}",
    )
    run(
        "eth_rx_ll",
        __file__,
        {"SYNC_STAGES": sync_stages},
        test_filter="reference_line_at_bit_offsets|receive_reset_mid_frame_cuts_the_frame"
        "|verdict_against_the_last_byte|one_verdict_per_start|bsp_tx_frames_arrive",
    )
