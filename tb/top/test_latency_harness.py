"""Tick-to-trade latency through the real MAC/PCS RTL, with the decision stages modelled.

A feed of Ethernet frames arrives as raw words on the recovered RX clock. Frames whose bytes 77..80
(the four bytes ending at frame byte 80, where an Add Order's Order Book ID ends) match a target
trigger a 171-byte order on the TX side. The decision stages between the two are modelled in Python
cycle-accurately, as registers, exactly where the RTL will have them:

- low-latency MAC/PCS (eth_mac_pcs_ll): the last byte is compared from the early view in the cycle
  it leaves the clock crossing; a match register, then registered go driving tstart.
  The transmit mux delivers beat 0 to the MAC one cycle later.
- BSP MAC/PCS (bsp_eth_mac_pcs), the reference: beat 10 of the RX AXI4-Stream crosses a 2-flop
  FIFO; then the Order Book ID register, the table read, fire, the TX multiplexer and the stamper,
  each one register, before the TX MAC sees tvalid.

Three spans per trigger, in ns and in 6.206 ns cycles:
- wire: transceiver word with the ingress start block -> transceiver word with the order start block
- trigger: word completing the block with frame byte 80 -> word with the order start block
- fabric: first frame data out of the RX gearbox (LL) or RX MAC beat 0 (BSP) -> order start block
  registered for transmit (LL) or TX MAC tvalid (BSP)
Also, for the LL path, how long an ingress frame can be and still have its FCS verdict before the
order's last beat (the speculative deadline).
"""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer
from cocotb.utils import get_sim_time

from tb.lib.baser import (
    START,
    Descrambler,
    Scrambler,
    bits_from_words,
    bits_of,
    blocks_of,
    decode,
    idle_block,
    words_of,
)
from tb.lib.eth import LaneStream, RxFrame, parse_chars, with_fcs
from tb.runner import build_dir_for, run

RX_PS = 6206
CYCLE_NS = 6.206
TARGET = bytes.fromhex("0000a5c3")
TRIGGER_END = 80  # the last byte compared
ORDER_LEN = 171
LEAD_IDLES = 1500
RESULTS_ENV = "LATENCY_RESULTS"

# Upper bounds in cycles, measured; any added register fails the test. "in_spec" covers read clocks
# 1 % fast to 320 ppm slow; at 0.5 % slow (beyond the +-200 ppm a link allows) the clock crossing
# occasionally holds a block for one more cycle.
LIMITS = {
    ("ll1", True): {"wire": 20.0, "trigger": 7.0, "fabric": 16.0},
    ("ll1", False): {"wire": 21.0, "trigger": 8.0, "fabric": 17.0},
    ("ll", True): {"wire": 21.0, "trigger": 8.6, "fabric": 17.0},
    ("ll", False): {"wire": 22.0, "trigger": 9.2, "fabric": 18.0},
    ("bsp", True): {"wire": 38.0, "trigger": 25.0, "fabric": 19.1},
    ("bsp", False): {"wire": 38.0, "trigger": 25.0, "fabric": 19.1},
}
# Ingress frames up to this length (FCS included) get their FCS verdict before a 171-byte order's
# last beat, so speculation is safe for them.
ELIGIBLE_INGRESS_BYTES = 237


@dataclass
class Feed:
    words: list[int]
    payloads: list[bytes]
    triggers: list[bool]
    sof_word: list[int]  # per frame: word holding the first bit of its start block
    trig_word: list[int]  # per frame: word completing the block that holds byte 80
    fab_word: list[int]  # per frame: word completing its first data block


def _feed(seed: int, count: int, lengths: tuple[int, int], offset: int) -> Feed:
    rng = random.Random(seed)
    stream = LaneStream()
    payloads: list[bytes] = []
    triggers: list[bool] = []
    for _ in range(count):
        n = rng.randint(*lengths)
        body = bytearray(rng.getrandbits(8) for _ in range(n))
        is_trigger = rng.random() < 0.7
        body[TRIGGER_END - 3 : TRIGGER_END + 1] = TARGET if is_trigger else bytes(4)
        payloads.append(bytes(body))
        triggers.append(is_trigger)
        stream.add(with_fcs(bytes(body)), rng.choice((0, 4)), rng.randint(40, 120))
    blocks = [idle_block()] * LEAD_IDLES + stream.blocks() + [idle_block()] * 300
    scramble = Scrambler()
    words = words_of(bits_of((h, scramble(p)) for h, p in blocks), offset)

    def word_of_bit(bit: int) -> int:
        return (bit - offset) // 64

    sof: list[int] = []
    trig: list[int] = []
    fab: list[int] = []
    for placed in stream.frames:
        start_block = LEAD_IDLES + placed.start_char // 8
        byte80_block = LEAD_IDLES + (placed.start_char + 8 + TRIGGER_END) // 8
        sof.append(word_of_bit(66 * start_block))
        trig.append(word_of_bit(66 * byte80_block + 65))
        fab.append(word_of_bit(66 * (start_block + 1) + 65))
    return Feed(words, payloads, triggers, sof, trig, fab)


@dataclass
class Order:
    trigger_frame: int
    fabric_end_ns: float = 0.0  # LL: start block registered; BSP: TX tvalid sampled
    last_beat_cycle: int = -1


@dataclass
class Run:
    rx_edge_ns: list[float] = field(default_factory=list)  # time rx word w is sampled
    tx_edge_ns: list[float] = field(default_factory=list)  # time tx word j is registered
    tx_words: list[int] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    fabric_start_ns: dict[int, float] = field(default_factory=dict)  # BSP: RX beat 0 per frame
    verdict_cycle: dict[int, int] = field(default_factory=dict)  # frame -> cycle of FCS verdict


def _now() -> float:
    return float(get_sim_time("ps")) / 1000.0


async def _play_rx(dut: Any, words: list[int], r: Run) -> None:
    for w in words:
        await RisingEdge(dut.rx_clk)
        dut.serdes_rx_data.value = w
        r.rx_edge_ns.append(_now() + RX_PS / 1000.0)  # sampled at the next rx edge


async def _record_tx(dut: Any, clk: Any, r: Run) -> None:
    while True:
        await RisingEdge(clk)
        await Timer(1, unit="ps")
        r.tx_words.append(int(dut.serdes_tx_data.value))
        r.tx_edge_ns.append(_now() - 0.001)


def decode_tx(words: list[int]) -> tuple[list[int], list[RxFrame]]:
    """Recover TX frames and the indices of the words holding their start blocks' first bits."""
    bits = bits_from_words(words)
    offset = next(o for o in range(66) if all(h in (1, 2) for h, _ in blocks_of(bits[o:])[:-1]))
    descramble = Descrambler()
    chars = []
    starts = []
    for i, (h, p) in enumerate(blocks_of(bits[offset:])):
        block = decode(h, descramble(p))
        if i == 0:  # the first block brings the descrambler into step
            continue
        if (START, 1) in block:
            starts.append((offset + 66 * i) // 64)
        chars.extend(block)
    return starts, parse_chars(chars)


class TxDriver:
    """Steps one cycle at a time (no waiting on clock edges), so the caller keeps sampling."""

    def __init__(self, dut: Any, beats: list[bytes], early_start: bool, half_period_ns: float):
        self.dut = dut
        self.beats = beats
        self.early_start = early_start
        self.half = half_period_ns
        self.queue: list[Order] = []
        self.order: Order | None = None
        self.k = -1  # -1: waiting for the start to be taken
        for s in ("s_axis_tx_tvalid", "s_axis_tx_tlast", "s_axis_tx_tuser"):
            getattr(dut, s).value = 0
        if early_start:
            dut.s_axis_tx_tstart.value = 0

    async def step(self, cycle: int) -> None:
        """Drive this cycle's inputs (called just after the falling edge)."""
        d = self.dut
        if self.order is None and self.queue:
            self.order = self.queue.pop(0)
            self.k = -1 if self.early_start else 0
        if self.order is None:
            d.s_axis_tx_tvalid.value = 0
            return
        if self.k < 0:
            d.s_axis_tx_tstart.value = 1
            await Timer(1, unit="ps")
            if int(d.tx_started.value):
                self.order.fabric_end_ns = _now() + self.half  # the start block registers next edge
                d.s_axis_tx_tstart.value = 0
                self.k = 0
            return
        beat = self.beats[self.k]
        last = self.k == len(self.beats) - 1
        d.s_axis_tx_tvalid.value = 1
        d.s_axis_tx_tdata.value = int.from_bytes(beat.ljust(8, b"\0"), "little")
        d.s_axis_tx_tkeep.value = (1 << len(beat)) - 1
        d.s_axis_tx_tlast.value = int(last)
        if not self.early_start and self.k == 0 and self.order.fabric_end_ns == 0.0:
            self.order.fabric_end_ns = _now() + self.half  # the TX MAC samples tvalid next edge
        if int(d.s_axis_tx_tready.value):
            self.k += 1
            if last:
                self.order.last_beat_cycle = cycle
                self.order = None


def _template() -> list[bytes]:
    order = bytes(random.Random(99).getrandbits(8) for _ in range(ORDER_LEN))
    return [order[i : i + 8] for i in range(0, len(order), 8)]


@cocotb.test()
async def ll_harness(dut: Any) -> None:
    clk_ps = int(cocotb.plusargs["clk_ps"])
    feed = _feed(int(cocotb.plusargs["seed"]), int(cocotb.plusargs["count"]), (120, 400), 17)
    Clock(dut.rx_clk, RX_PS, unit="ps").start()
    Clock(dut.clk, clk_ps, unit="ps").start()
    tx = TxDriver(dut, _template(), early_start=True, half_period_ns=clk_ps / 2000.0)
    dut.rst.value = 1
    dut.rx_rst.value = 1
    dut.serdes_rx_data.value = 0
    await ClockCycles(dut.clk, 3)
    dut.rst.value = 0
    dut.rx_rst.value = 0
    r = Run()
    cocotb.start_soon(_record_tx(dut, dut.clk, r))
    play = cocotb.start_soon(_play_rx(dut, feed.words, r))
    frame, verdicts, cycle = -1, 0, 0
    seen: dict[int, int] = {}
    fired: set[int] = set()
    match_at: list[tuple[int, int]] = []  # (frame, cycle the match register loads)
    while not play.done():
        await FallingEdge(dut.clk)
        cycle += 1
        if int(dut.fcs_valid.value):
            r.verdict_cycle[verdicts] = cycle
            verdicts += 1
        if int(dut.sof.value):
            frame += 1
            seen = {}
        if int(dut.early_valid.value):
            blk, shift = int(dut.early_blk.value), int(dut.early_shift.value)
            data = int(dut.early_bytes.value)
            for i in range(8):
                seen[8 * blk + i - 4 * shift] = (data >> (8 * i)) & 0xFF
            window = range(TRIGGER_END - 3, TRIGGER_END + 1)
            if frame not in fired and all(p in seen for p in window):
                fired.add(frame)
                if bytes(seen[p] for p in window) == TARGET:
                    match_at.append((frame, cycle))  # compared this cycle, registered at its end
        # One cycle to match, one to register go with the chosen order.
        while match_at and match_at[0][1] + 2 <= cycle:
            r.orders.append(Order(match_at.pop(0)[0]))
            tx.queue.append(r.orders[-1])
        await tx.step(cycle)
    await ClockCycles(dut.clk, 50)
    _report(dut, feed, r, str(cocotb.plusargs["kind"]), clk_ps)


@cocotb.test()
async def bsp_harness(dut: Any) -> None:
    clk_ps = int(cocotb.plusargs["clk_ps"])
    feed = _feed(int(cocotb.plusargs["seed"]), int(cocotb.plusargs["count"]), (120, 400), 17)
    Clock(dut.rx_clk, RX_PS, unit="ps").start()
    Clock(dut.tx_clk, clk_ps, unit="ps").start()
    tx = TxDriver(dut, _template(), early_start=False, half_period_ns=clk_ps / 2000.0)
    dut.tx_rst.value = 1
    dut.rx_rst.value = 1
    dut.serdes_rx_data.value = 0
    await ClockCycles(dut.tx_clk, 3)
    dut.tx_rst.value = 0
    dut.rx_rst.value = 0
    r = Run()
    cocotb.start_soon(_record_tx(dut, dut.tx_clk, r))
    play = cocotb.start_soon(_play_rx(dut, feed.words, r))
    pending: list[tuple[int, float]] = []  # (frame, time beat 10 is written into the FIFO)

    async def watch_rx() -> None:
        frame, beat, in_frame = -1, 0, False
        while True:
            await RisingEdge(dut.rx_clk)
            await Timer(1, unit="ps")
            if int(dut.m_axis_rx_tvalid.value):
                if not in_frame:
                    frame, beat, in_frame = frame + 1, 0, True
                    r.fabric_start_ns[frame] = _now() - 0.001
                if beat == 10 and feed.triggers[frame]:
                    pending.append((frame, _now() - 0.001 + RX_PS / 1000.0))  # written next edge
                beat += 1
                if int(dut.m_axis_rx_tlast.value):
                    in_frame = False

    cocotb.start_soon(watch_rx())
    edges: list[float] = []
    cycle = 0
    while not play.done():
        await RisingEdge(dut.tx_clk)
        edges.append(_now())
        await FallingEdge(dut.tx_clk)
        cycle += 1
        # Two synchroniser edges after the write, the FIFO output registered by the Order Book ID
        # register, then table, fire, mux and stamper registers: tvalid after the 6th edge.
        while pending and sum(1 for t in edges if t > pending[0][1]) >= 6:
            r.orders.append(Order(pending.pop(0)[0]))
            tx.queue.append(r.orders[-1])
        await tx.step(cycle)
    await ClockCycles(dut.tx_clk, 50)
    _report(dut, feed, r, "bsp", clk_ps)


def write_latency(kind: str, clk_ps: int, rows: list[dict[str, float]]) -> None:
    out = Path(os.environ[RESULTS_ENV])
    out.write_text(json.dumps({"kind": kind, "clk_ps": clk_ps, "rows": rows}))


def _report(dut: Any, feed: Feed, r: Run, kind: str, clk_ps: int) -> None:
    starts, _ = decode_tx(r.tx_words)
    assert len(starts) == len(r.orders), f"{len(starts)} orders on the wire, {len(r.orders)} fired"
    triggered = [i for i, t in enumerate(feed.triggers) if t]
    assert [o.trigger_frame for o in r.orders] == triggered, "every matching frame fires once"
    rows = []
    for o, j in zip(r.orders, starts, strict=True):
        f = o.trigger_frame
        out_ns = r.tx_edge_ns[j]
        row = {
            "wire": out_ns - r.rx_edge_ns[feed.sof_word[f]],
            "trigger": out_ns - r.rx_edge_ns[feed.trig_word[f]],
        }
        if kind != "bsp":
            row["fabric"] = o.fabric_end_ns - r.rx_edge_ns[feed.fab_word[f]]
            verdict = r.verdict_cycle.get(f, 10**9)
            row["deadline_slack"] = o.last_beat_cycle - verdict
            row["ingress_len"] = len(feed.payloads[f]) + 4
        else:
            row["fabric"] = o.fabric_end_ns - r.fabric_start_ns[f]
        rows.append(row)
    write_latency(kind, clk_ps, rows)
    in_spec = clk_ps <= RX_PS + 2
    for key, limit in LIMITS[(kind, in_spec)].items():
        vals = [row[key] / CYCLE_NS for row in rows]
        dut._log.info("%s %s: %.2f..%.2f cycles", kind, key, min(vals), max(vals))
        assert max(vals) <= limit, f"{kind} {key} latency {max(vals):.2f} > {limit} cycles"
    if kind != "bsp":
        # Slack falls by one cycle per 8 ingress bytes; the worst frame sets the limit.
        worst = min(row["deadline_slack"] + row["ingress_len"] / 8 for row in rows)
        assert 8 * worst >= ELIGIBLE_INGRESS_BYTES, f"eligible ingress shrank to {8 * worst:.0f} B"


CLOCKS = [6144, 6206 - 2, 6206 + 2, 6238]  # 1 % fast, 320 ppm fast, 320 ppm slow, 0.5 % slow


@pytest.mark.parametrize("clk_ps", CLOCKS)
@pytest.mark.parametrize("kind", ["ll1", "ll", "bsp"])
def test_latency_harness(kind: str, clk_ps: int, monkeypatch: pytest.MonkeyPatch) -> None:
    top = "bsp_eth_mac_pcs" if kind == "bsp" else "eth_mac_pcs_ll"
    params: dict[str, object] = {"DATA_W": 64} if kind == "bsp" else {}
    if kind == "ll1":
        params["SYNC_STAGES"] = 1
    out = build_dir_for(top, params, f"lat{clk_ps}") / "latency.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(RESULTS_ENV, str(out))
    run(
        top,
        __file__,
        params,
        tag=f"lat{clk_ps}",
        plusargs=[f"+kind={kind}", f"+clk_ps={clk_ps}", "+seed=1", "+count=40"],
        test_filter="bsp_harness" if kind == "bsp" else "ll_harness",
    )
