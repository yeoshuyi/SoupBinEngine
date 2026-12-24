"""cocotb tests for port_stats: frames, bytes and bad frames counted each way, 1 cycle after."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from tb.runner import run

FIELDS = ("rx_frames", "rx_bytes", "rx_fcs_errors", "tx_frames", "tx_bytes", "tx_fcs_errors")


def frame(rng: random.Random) -> list[tuple[int, bool, bool]]:
    """A frame as (tkeep, tlast, tuser) beats: whole beats, then a last of 1-8 lanes."""
    full, tail = divmod(rng.randrange(1, 200), 8)
    beats = [(0xFF, False, False)] * full
    lanes = tail or 8
    return [*beats, ((1 << lanes) - 1, True, rng.random() < 0.3)]


def lanes(keep: int) -> int:
    return bin(keep).count("1")


async def start(dut: Any) -> None:
    Clock(dut.clk, 6, unit="ns").start()
    for name in ("rx_tvalid", "rx_tkeep", "rx_tlast", "rx_tuser"):
        getattr(dut, name).value = 0
    for name in ("tx_tvalid", "tx_tready", "tx_tkeep", "tx_tlast", "tx_tuser", "tx_aborted"):
        getattr(dut, name).value = 0
    dut.frame_rst.value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 3)
    dut.rst.value = 0


def counts(dut: Any) -> dict[str, int]:
    return {name: int(getattr(dut, name).value) for name in FIELDS}


@cocotb.test()
async def counts_both_ways_in_one_cycle(dut: Any) -> None:
    await start(dut)
    rng = random.Random(117)
    want: dict[str, int] = dict.fromkeys(FIELDS, 0)
    rx = [b for _ in range(60) for b in frame(rng)]
    tx = [b for _ in range(60) for b in frame(rng)]
    while rx or tx:
        await FallingEdge(dut.clk)
        rx_beat = rx.pop(0) if rx and rng.random() < 0.7 else None
        dut.rx_tvalid.value = rx_beat is not None
        if rx_beat:
            dut.rx_tkeep.value, dut.rx_tlast.value, dut.rx_tuser.value = rx_beat
        # tx: the beat is offered, and passes only when tready is up too
        tx_beat = tx[0] if tx and rng.random() < 0.7 else None
        ready = rng.random() < 0.6
        dut.tx_tvalid.value = tx_beat is not None
        dut.tx_tready.value = ready
        # a stalled beat's side band must not count
        dut.tx_tkeep.value, dut.tx_tlast.value, dut.tx_tuser.value = tx_beat or (0xFF, True, True)
        before = counts(dut)
        assert before == want, "counts lag their beats by exactly one cycle"
        for side, beat in (("rx", rx_beat), ("tx", tx_beat if ready else None)):
            if beat is None:
                continue
            keep, last, user = beat
            want[f"{side}_bytes"] += lanes(keep)
            want[f"{side}_frames"] += last
            want[f"{side}_fcs_errors"] += last and user
        if tx_beat and ready:
            tx.pop(0)
        await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rx_tvalid.value = dut.tx_tvalid.value = 0
    assert counts(dut) == want
    assert want["rx_fcs_errors"] > 0 and want["tx_fcs_errors"] > 0, "bad frames were sent"


@cocotb.test()
async def reset_clears(dut: Any) -> None:
    await start(dut)
    await FallingEdge(dut.clk)
    dut.rx_tvalid.value, dut.rx_tkeep.value, dut.rx_tlast.value, dut.rx_tuser.value = 1, 0x7, 1, 1
    dut.tx_tvalid.value = dut.tx_tready.value = 1
    dut.tx_tkeep.value, dut.tx_tlast.value, dut.tx_tuser.value = 0xFF, 1, 1
    await FallingEdge(dut.clk)
    dut.rx_tvalid.value = dut.tx_tvalid.value = 0
    assert counts(dut) == dict(zip(FIELDS, (1, 3, 1, 1, 8, 1), strict=True))
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    assert counts(dut) == dict.fromkeys(FIELDS, 0)


@cocotb.test()
async def a_cut_frame_counts_only_the_bytes_before_the_cut(dut: Any) -> None:
    await start(dut)
    # two beats sent, the MAC aborts (no beat that cycle), drops a beat, then the dummy last one
    beats = [
        (1, 0xFF, 0, 0, 0),
        (1, 0xFF, 0, 0, 0),
        (0, 0, 0, 0, 1),
        (1, 0xFF, 0, 0, 0),
        (1, 0x01, 1, 1, 0),
    ]
    dut.tx_tready.value = 1
    for valid, keep, last, user, aborted in beats:
        await FallingEdge(dut.clk)
        dut.tx_tvalid.value, dut.tx_tkeep.value = valid, keep
        dut.tx_tlast.value, dut.tx_tuser.value, dut.tx_aborted.value = last, user, aborted
    await FallingEdge(dut.clk)
    dut.tx_tvalid.value = 0
    assert counts(dut)["tx_bytes"] == 16
    assert counts(dut)["tx_frames"] == counts(dut)["tx_fcs_errors"] == 1
    # the next frame counts in full again
    await FallingEdge(dut.clk)
    dut.tx_tvalid.value, dut.tx_tkeep.value, dut.tx_tlast.value, dut.tx_tuser.value = 1, 0x3, 1, 0
    await FallingEdge(dut.clk)
    dut.tx_tvalid.value = 0
    assert counts(dut)["tx_bytes"] == 18


@cocotb.test()
async def a_line_reset_abandons_a_cut_frame(dut: Any) -> None:
    await start(dut)
    dut.tx_tready.value = 1
    await FallingEdge(dut.clk)
    dut.tx_aborted.value = 1  # the MAC cuts a frame, then the line resets before its last beat
    await FallingEdge(dut.clk)
    dut.tx_aborted.value = 0
    dut.frame_rst.value = 1
    await FallingEdge(dut.clk)
    dut.frame_rst.value = 0
    dut.tx_tvalid.value, dut.tx_tkeep.value, dut.tx_tlast.value, dut.tx_tuser.value = 1, 0xF, 1, 0
    await FallingEdge(dut.clk)
    dut.tx_tvalid.value = 0
    assert counts(dut)["tx_bytes"] == 4, "the next frame counts in full"


def test_port_stats() -> None:
    run("port_stats", __file__, {})
