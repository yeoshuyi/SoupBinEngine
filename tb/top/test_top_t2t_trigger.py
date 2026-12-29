"""From the feed port's raw receive words to port 0's raw transmit words on top_t2t.

Both recovered clocks run together. Nightly also runs with clk about 0.5 % slow.
Each frame starts four blocks into a group of 64 blocks (66 words), clear of RX gearbox
pauses. The TX gearbox runs freely. The probe pins the in-phase depths from the deciding
block at five cycles for speculative fire and six for confirmed fire. Only the time to
cross into clk varies with phase.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from statistics import median
from typing import Any

import cocotb
import pytest
from cocotb.task import bridge
from cocotb.triggers import Event, FallingEdge, ReadOnly, RisingEdge, with_timeout
from cocotb.utils import get_sim_time

from sw.hal.t2t import Reason
from tb.lib import golden, golden_scenarios
from tb.lib.baser import MASK64, Block, Scrambler, bits_of, idle_block, words_of
from tb.lib.eth import LaneStream, fcs_ok, with_fcs
from tb.lib.fabric_probe import CLK_PS, Probe
from tb.lib.feed_log import H_PORTS
from tb.lib.nic_bench import start_nic_core
from tb.lib.trig_feed import deciding_byte, lane4_delay
from tb.runner import build_dir_for, run
from tb.top.test_latency_harness import LIMITS, RESULTS_ENV, decode_tx
from tb.top.test_top_flow import Model, check_flow

RX_PERIODS = [CLK_PS, CLK_PS - 2, CLK_PS + 2]
if os.environ.get("T2T_EXTRA_OFFSET") == "1":
    RX_PERIODS.append(CLK_PS - 31)  # TX clock about 0.5 % slow relative to RX

BLOCKS = 64
WORDS = BLOCKS * 66 // 64
START_BLOCK = 4
START_WORD = 66 * START_BLOCK // 64  # first bit of the start block
DATA_WORD = (66 * (START_BLOCK + 1) + 65) // 64  # last bit of the first data block
TYPE_OFFSET = 14 + 20 + 8 + 20 + 2  # Ethernet, IPv4, UDP, MoldUDP64 and message length


def scenario(mode: str) -> tuple[golden.TableImage, list[golden.FeedFrame]]:
    """Interleave a bad FCS and a price miss with five commits, then try without credit."""
    spec = next(s for s in golden_scenarios.specs() if s["name"] == "commit_each_tapped_type")
    spec["spacing"] = 0
    spec["image"]["rules"][0].update(mode=mode, price_max=100)
    spec["stream"][1:1] = [{"add": {}, "bad": True}, {"add": {"price": 101}}]
    spec["stream"].append({"add": {}})
    case = golden_scenarios.build(spec)
    frames = []
    for i, event in enumerate(case.stream):
        assert isinstance(event, golden.FeedFrame)
        frames.append(replace(event, at=i * WORDS))
    return case.image, frames


def encode(blocks: list[Block], scramble: Scrambler) -> list[int]:
    return words_of(bits_of((h, scramble(p)) for h, p in blocks))


@cocotb.test()
@cocotb.parametrize(lane=[0, 4], mode=["speculative", "confirmed"], rx_ps=RX_PERIODS)
async def feed_to_order(dut: Any, lane: int, mode: str, rx_ps: int) -> None:
    port = int(dut.FEED_PORT.value)
    image, frames = scenario(mode)
    want = golden.run(image, frames)
    miss = Reason.POISON_RULE if mode == "speculative" else Reason.RULE_MISS
    assert [r.reason for r in want.records] == [
        Reason.COMMITTED, Reason.POISON_FCS, miss, *([Reason.COMMITTED] * 4), Reason.NO_CREDIT,
    ]  # fmt: skip
    # MockNic listens on port 0. Route the same feed to the selected cage on the card.
    image = replace(image, feed=replace(image.feed, port=port))
    ready, done = Event(), Event()
    tx: list[int] = []
    tx_origin = 0
    origin_cycle = 0
    rx_clk = dut.u_nic.g_port[port].port_i.mac_i.rx_i.rx_clk

    async def capture_tx() -> None:
        nonlocal tx_origin, origin_cycle
        while not done.is_set():
            await RisingEdge(dut.clk)
            await ReadOnly()
            if not tx:
                tx_origin = int(get_sim_time("ps"))
                origin_cycle = int(dut.u_t2t.now.value)
            tx.append(int(dut.serdes_tx_data.value) & MASK64)
            assert int(dut.block_lock.value) == 3

    async def drive() -> None:
        idle = [idle_block()] * BLOCKS
        feed, other = Scrambler(), Scrambler()
        index = 0
        while True:
            capture = ready.is_set() and index < len(frames)
            blocks = idle
            if capture:
                frame = frames[index]
                stream = LaneStream()
                stream.add(with_fcs(frame.data, good=not frame.bad), lane, gap=8 * START_BLOCK)
                blocks = stream.blocks()
                assert len(blocks) < BLOCKS // 2
                blocks += idle[len(blocks) :]
            words = zip(encode(blocks, feed), encode(idle, other), strict=True)
            for j, (word, quiet) in enumerate(words):
                await FallingEdge(rx_clk)
                dut.serdes_rx_data.value = word << (64 * port) | quiet << (64 * (1 - port))
                if capture and index == 0 and j == 0:
                    cocotb.start_soon(capture_tx())
            if capture:
                index += 1
                if index == len(frames):
                    done.set()

    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut, rx_ps=rx_ps, rx_driver=drive())
    t2t = await bridge(golden.apply)(image, bus)
    probe = Probe(dut, rx_ps)
    ready.set()
    await with_timeout(done.wait(), 10, "us")
    records = await bridge(t2t.read_log)()
    sent = [(i, d) for i, d in enumerate(want.decisions) if d.order is not None]
    rows: list[dict[str, object]] = []
    for (i, _), pulse in zip(sent, probe.orders, strict=True):
        got = records[i]
        last = deciding_byte(got.msg_type, TYPE_OFFSET, got.confirmed)
        timing = probe.check(probe.frames[i], pulse, got, last)
        rows.append(
            dict(
                port=port,
                lane=lane,
                mode=mode,
                rx_ps=rx_ps,
                type=chr(got.msg_type),
                reason=got.reason.name,
                **timing,
            )
        )
    # A speculative run must hold at least one trigger to the budget, or the check is empty.
    assert (mode != "speculative") or probe.budget_checked > 0
    for feed, frame, got, expected in zip(frames, probe.frames, records, want.records, strict=True):
        assert frame.verdict >= 0 and frame.bad == feed.bad
        assert frame.lane == lane
        assert frame.blocks[0] == probe.frames[0].blocks[0] + expected.sof * rx_ps
        if rx_ps == CLK_PS:
            assert frame.sof == origin_cycle + DATA_WORD + expected.sof
        last = deciding_byte(expected.msg_type, TYPE_OFFSET, expected.confirmed)
        delay = lane4_delay(TYPE_OFFSET, last) if lane == 4 else 0
        assert got == replace(
            expected,
            sof=frame.sof,
            fire=expected.fire + delay,
            order_end=expected.order_end + delay,
        )

    starts, orders = decode_tx(tx)
    commits = []
    for start, order, (i, decision), pulse in zip(starts, orders, sent, probe.orders, strict=True):
        # One gearbox register separates the measured edge from the wire, plus a possible pause.
        assert tx_origin + start * CLK_PS - pulse.start_ps in (CLK_PS, 2 * CLK_PS)
        assert start // WORDS == i, f"unexpected order in frame {start // WORDS}"
        assert order.preamble_ok and not order.error
        assert fcs_ok(order.data) == pulse.committed == (not decision.fcs_bad)
        assert order.data[:-4] == decision.order
        if not decision.fcs_bad:
            commits.append(order.data[:-4])
    flow = image.flow(0)
    check_flow(commits, Model(flow.seq, flow.ip_id, flow.token))

    if rx_ps == CLK_PS and port == 0 and lane == 0 and mode == "speculative":
        cycles = starts[0] - START_WORD
        ns = cycles * CLK_PS / 1000
        dut._log.info("top_t2t wire: %d cycles (%.3f ns)", cycles, ns)
        assert probe.frames[0].blocks[0] == tx_origin + DATA_WORD * CLK_PS
        rows[0].update(wire=ns, wire_cycles=cycles)
        assert 0 < cycles <= LIMITS["ll1", True]["wire"]

    out = Path(os.environ[RESULTS_ENV])
    with out.open("a") as stream:
        for row in rows:
            print(json.dumps(row), file=stream)


@pytest.mark.parametrize("feed_port", [0, 1])
def test_top_t2t_trigger(feed_port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    params = {"SYNC_STAGES": 1, "FEED_PORT": feed_port, "FLOWS": 2}
    out = build_dir_for("top_t2t", params) / "latency.json"
    samples = out.with_suffix(".jsonl")
    samples.unlink(missing_ok=True)
    monkeypatch.setenv(RESULTS_ENV, str(samples))
    run("top_t2t", __file__, params)
    rows = [json.loads(line) for line in samples.read_text().splitlines()]
    samples.unlink()
    assert {r["rx_ps"] for r in rows} == set(RX_PERIODS)
    summary = {}
    for mode in ("speculative", "confirmed"):
        spans = [r["fabric"] for r in rows if r["mode"] == mode]
        summary[mode] = {"min": min(spans), "p50": median(spans), "max": max(spans)}
    out.write_text(
        json.dumps(dict(kind="top_t2t", clk_ps=CLK_PS, rows=rows, fabric_ns=summary), indent=2)
    )
