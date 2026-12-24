"""cocotb tests for nic_port: host ring -> MAC -> line looped back -> classifier -> host ring."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer

from sw.hal.match import Entry, Fields, Key, pack_table, route
from tb.lib.frames import FEED_GROUP, FEED_PORT, beats, feed_frame, mixed
from tb.lib.serdes import serial_loopback
from tb.runner import run

SLOTS, SLOT_WORDS, ENTRIES, PORT = 8, 32, 4, 1
FEED_IP = int.from_bytes(bytes(map(int, FEED_GROUP.split("."))), "big")
TABLE = [
    Entry(
        Key(Fields(dst_ip=FEED_IP, dst_port=FEED_PORT), Fields(dst_ip=0xFFFFFFFF, dst_port=0xFFFF)),
        0b10,
        mirror=True,
    ),
    Entry(Key(enable=False)),
    Entry(Key(enable=False)),
    Entry(Key(enable=False)),
]


async def _start(dut: Any, preempt: bool) -> None:
    Clock(dut.clk, 6206, unit="ps").start()
    Clock(dut.rx_clk, 6206, unit="ps").start()
    Clock(dut.host_clk, 10, unit="ns").start()
    for name in (
        "hot_tx_tvalid",
        "hot_tx_tstart",
        "hot_tx_tlast",
        "hot_tx_tuser",
        "tx_wr_en",
        "tx_hdr_wr_en",
        "rx_rd_en",
        "rx_hdr_rd_en",
        "serdes_rx_data",
        "tx_head",
        "rx_tail",
    ):
        getattr(dut, name).value = 0
    dut.entries.value = pack_table(TABLE)
    dut.preempt_en.value = int(preempt)
    dut.rst.value = dut.ring_rst.value = dut.rx_rst.value = dut.host_rst.value = 1
    cocotb.start_soon(serial_loopback(dut.clk, dut.serdes_tx_data, dut.serdes_rx_data, 29))
    cocotb.start_soon(_time(dut))
    await ClockCycles(dut.host_clk, 20)  # long enough for the index crossings to settle
    dut.rst.value = dut.ring_rst.value = dut.rx_rst.value = dut.host_rst.value = 0
    for _ in range(3000):
        await RisingEdge(dut.clk)
        if int(dut.block_lock.value):
            return
    raise AssertionError("no block lock")


async def _time(dut: Any) -> None:
    n = 0
    while True:
        await FallingEdge(dut.clk)
        n += 1
        dut.now.value = n


async def _host_send(dut: Any, frames: list[bytes]) -> None:
    head = 0
    for data in frames:
        while (head - int(dut.tx_tail.value)) % (2 * SLOTS) >= SLOTS:
            await ClockCycles(dut.host_clk, 4)
        slot = head % SLOTS
        padded = data.ljust(-(-len(data) // 8) * 8, b"\0")
        for k in range(len(padded) // 8):
            await FallingEdge(dut.host_clk)
            dut.tx_wr_en.value, dut.tx_wr_addr.value = 1, slot * SLOT_WORDS + k
            dut.tx_wr_data.value = int.from_bytes(padded[8 * k : 8 * k + 8], "little")
        await FallingEdge(dut.host_clk)
        dut.tx_wr_en.value = 0
        dut.tx_hdr_wr_en.value, dut.tx_hdr_wr_addr.value, dut.tx_hdr_wr_data.value = (
            1,
            slot,
            len(data),
        )
        await FallingEdge(dut.host_clk)
        dut.tx_hdr_wr_en.value = 0
        head = (head + 1) % (2 * SLOTS)
        dut.tx_head.value = head


async def _host_read(dut: Any, port: str, addr: int) -> int:
    getattr(dut, f"{port}_en").value = 1
    getattr(dut, f"{port}_addr").value = addr
    await RisingEdge(dut.host_clk)
    await FallingEdge(dut.host_clk)
    getattr(dut, f"{port}_en").value = 0
    return int(getattr(dut, f"{port}_data").value)


async def _host_receive(dut: Any, count: int, got: list[tuple[bytes, int, int, int]]) -> None:
    tail = 0
    while len(got) < count:
        await FallingEdge(dut.host_clk)
        if int(dut.rx_head.value) == tail:
            continue
        slot = tail % SLOTS
        h = await _host_read(dut, "rx_hdr_rd", slot)
        length = h & 0xFFFF
        data = b""
        for k in range(-(-length // 8)):
            data += (await _host_read(dut, "rx_rd", slot * SLOT_WORDS + k)).to_bytes(8, "little")
        got.append((data[:length], h >> 16 & 1, h >> 18 & 3, h >> 64))
        tail = (tail + 1) % (2 * SLOTS)
        dut.rx_tail.value = tail


COUNTERS = ("rx_frames", "rx_bytes", "rx_fcs_errors", "tx_frames", "tx_bytes", "tx_fcs_errors")


async def _counted(dut: Any) -> dict[str, int]:
    """The counters once the line is quiet and the snapshot has crossed."""
    await Timer(1, unit="us")
    return {name: int(getattr(dut, name).value) for name in COUNTERS}


async def _hot_watch(dut: Any, got: list[bytes]) -> None:
    current = b""
    while True:
        await FallingEdge(dut.clk)
        if int(dut.hot_rx_tvalid.value):
            keep = int(dut.hot_rx_tkeep.value)
            raw = int(dut.hot_rx_tdata.value).to_bytes(8, "little")
            current += bytes(b for i, b in enumerate(raw) if keep >> i & 1)
            if int(dut.hot_rx_tlast.value):
                got.append(current)
                current = b""


async def _hot_send(dut: Any, frame: bytes) -> None:
    """One frame on the hot input with an early start, first beat with it, gapless."""
    items = beats(frame)
    k = 0
    started = False
    while k < len(items):
        await FallingEdge(dut.clk)
        data, keep, last = items[k]
        dut.hot_tx_tvalid.value = 1
        dut.hot_tx_tdata.value, dut.hot_tx_tkeep.value, dut.hot_tx_tlast.value = (
            data,
            keep,
            int(last),
        )
        dut.hot_tx_tstart.value = int(not started)
        await RisingEdge(dut.clk)
        started = started or bool(int(dut.hot_tx_started.value))
        k += int(dut.hot_tx_tready.value)
    await FallingEdge(dut.clk)
    dut.hot_tx_tvalid.value = dut.hot_tx_tstart.value = 0


async def _traffic(
    dut: Any, rng: random.Random
) -> tuple[list[bytes], list[bytes], list[tuple[bytes, int, int, int]], list[bytes]]:
    """Host frames through the transmit ring, a few hot frames on the hot input; returns what was
    sent from each, what reached the host ring and what reached the hot output."""
    frames = [rng.choice([feed_frame(rng, rng.randrange(20, 200)), mixed(rng)]) for _ in range(40)]
    frames = [f for f in frames if 60 <= len(f) <= SLOT_WORDS * 8]  # runts never leave a MAC
    hot_frames = [feed_frame(rng, 60) for _ in range(3)]
    got: list[tuple[bytes, int, int, int]] = []
    hot_seen: list[bytes] = []
    cocotb.start_soon(_hot_watch(dut, hot_seen))
    receiver = cocotb.start_soon(_host_receive(dut, len(frames) + len(hot_frames), got))
    sender = cocotb.start_soon(_host_send(dut, frames))
    for frame in hot_frames:
        await ClockCycles(dut.clk, rng.randrange(100, 400))
        await _hot_send(dut, frame)
    await sender
    await receiver
    await Timer(1, unit="us")
    return frames, hot_frames, got, hot_seen


@cocotb.test()
async def host_frames_loop_back_through_the_rings(dut: Any) -> None:
    await _start(dut, preempt=False)
    rng = random.Random(15)
    frames, hot_frames, got, hot_seen = await _traffic(dut, rng)
    host_order = [g[0] for g in got]
    assert sorted(host_order) == sorted(frames + hot_frames), "every frame reached the host ring"
    assert [f for f in host_order if f not in hot_frames] == frames, "host frames in order"
    assert all(bad == 0 and port == PORT for _, bad, port, _ in got)
    stamps = [ts for *_, ts in got]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps), "start times rise"
    feed = [f for f in host_order if route(TABLE, f, 0)[0] & 0b10]
    assert hot_seen == feed, "market data also reaches the hot output, in order"
    assert not int(dut.demux_overflow.value) and not int(dut.cdc_overflow.value)
    sent = frames + hot_frames
    assert await _counted(dut) == {
        "rx_frames": len(sent),
        "rx_bytes": sum(map(len, sent)),
        "rx_fcs_errors": 0,
        "tx_frames": len(sent),
        "tx_bytes": sum(map(len, sent)),
        "tx_fcs_errors": 0,
    }, "the counters see every frame each way, without the FCS"


@cocotb.test()
async def hot_frames_cut_host_frames_on_the_wire(dut: Any) -> None:
    await _start(dut, preempt=True)
    rng = random.Random(16)
    frames, hot_frames, got, _ = await _traffic(dut, rng)
    cut = [g for g, bad, _, _ in got if bad]
    assert int(dut.preemptions.value) > 0, "the hot frames met host frames on the wire"
    assert len(cut) == int(dut.preemptions.value), "each cut frame reaches the host flagged bad"
    for g in cut:
        assert any(f.startswith(g) for f in frames), "a cut frame is a prefix of a host frame"
    whole = [g for g, bad, _, _ in got if not bad]
    assert all(h in whole for h in hot_frames), "hot frames are never cut"
    counts = await _counted(dut)
    assert counts["tx_fcs_errors"] == counts["rx_fcs_errors"] == len(cut), "cut frames are bad"
    assert counts["tx_frames"] == counts["rx_frames"] == len(got)
    assert counts["rx_bytes"] == sum(len(g) for g, *_ in got)
    # the receive side strips a cut frame's last 4 bytes as its FCS
    assert counts["tx_bytes"] - counts["rx_bytes"] == 4 * len(cut)


def test_nic_port() -> None:
    run(
        "nic_port",
        __file__,
        {"PORT": PORT, "ENTRIES": ENTRIES, "SLOTS": SLOTS, "SLOT_WORDS": SLOT_WORDS},
    )
