"""From the feed port's raw receive words to port 0's raw transmit words on top_t2t.

Both recovered clocks run in phase with clk. Each frame starts four blocks into a group of
64 blocks (66 words), so no RX gearbox pause falls inside a frame. This leaves only the lane-4
byte shift to account for in the model's log offsets. The TX gearbox runs freely.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import cocotb
import pytest
from cocotb.task import bridge
from cocotb.triggers import Event, FallingEdge, ReadOnly, RisingEdge, with_timeout

from sw.hal.t2t import Reason
from tb.l5_t2t.test_t2t_top_trigger import deciding_byte, lane4_delay
from tb.lib import golden, golden_scenarios
from tb.lib.baser import MASK64, Block, Scrambler, bits_of, idle_block, words_of
from tb.lib.eth import LaneStream, fcs_ok, with_fcs
from tb.lib.feed_log import H_PORTS
from tb.lib.nic_bench import start_nic_core
from tb.runner import build_dir_for, run
from tb.top.test_latency_harness import LIMITS, RESULTS_ENV, RX_PS, decode_tx, write_latency
from tb.top.test_top_flow import Model, check_flow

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
@cocotb.parametrize(lane=[0, 4], mode=["speculative", "confirmed"])
async def feed_to_order(dut: Any, lane: int, mode: str) -> None:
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
    origin = 0

    async def drive() -> None:
        nonlocal origin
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
                await FallingEdge(dut.clk)
                dut.serdes_rx_data.value = word << (64 * port) | quiet << (64 * (1 - port))
                if capture:
                    await RisingEdge(dut.clk)
                    await ReadOnly()
                    tx.append(int(dut.serdes_tx_data.value) & MASK64)
                    # With one sync stage, early block 0 arrives two cycles after this edge.
                    if index == 0 and j == DATA_WORD:
                        origin = int(dut.u_t2t.now.value)
                    assert int(dut.block_lock.value) == 3
            if capture:
                index += 1
                if index == len(frames):
                    done.set()

    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut, rx_driver=drive())
    t2t = await bridge(golden.apply)(image, bus)
    ready.set()
    await with_timeout(done.wait(), 10, "us")
    records = await bridge(t2t.read_log)()
    for got, expected in zip(records, want.records, strict=True):
        last = deciding_byte(expected.msg_type, TYPE_OFFSET, expected.confirmed)
        delay = lane4_delay(TYPE_OFFSET, last) if lane == 4 else 0
        assert got == replace(
            expected,
            sof=origin + expected.sof,
            fire=expected.fire + delay,
            order_end=expected.order_end + delay,
        )

    starts, orders = decode_tx(tx)
    sent = [(i, d) for i, d in enumerate(want.decisions) if d.order is not None]
    commits = []
    for start, order, (i, decision) in zip(starts, orders, sent, strict=True):
        assert start // WORDS == i, f"unexpected order in frame {start // WORDS}"
        assert order.preamble_ok and not order.error
        assert fcs_ok(order.data) != decision.fcs_bad
        assert order.data[:-4] == decision.order
        if not decision.fcs_bad:
            commits.append(order.data[:-4])
    flow = image.flow(0)
    check_flow(commits, Model(flow.seq, flow.ip_id, flow.token))

    if port == 0 and lane == 0 and mode == "speculative":
        cycles = starts[0] - START_WORD
        ns = cycles * RX_PS / 1000
        dut._log.info("top_t2t wire: %d cycles (%.3f ns)", cycles, ns)
        write_latency("top_t2t", RX_PS, [{"wire": ns, "wire_cycles": cycles}])
        assert 0 < cycles <= LIMITS["ll1", True]["wire"]


@pytest.mark.parametrize("feed_port", [0, 1])
def test_top_t2t_trigger(feed_port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    params = {"SYNC_STAGES": 1, "FEED_PORT": feed_port, "FLOWS": 2}
    out = build_dir_for("top_t2t", params) / "latency.json"
    monkeypatch.setenv(RESULTS_ENV, str(out))
    run("top_t2t", __file__, params)
