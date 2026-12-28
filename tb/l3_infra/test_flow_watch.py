"""cocotb tests for flow_watch against the card model (MockFlowTable.inbound and
MockT2t.on_order_rx): segments from the exchange to owned, unowned and unknown flows with every
flag mix; payloads of many SoupBinTCP packets, tiny heartbeats among them, with End of Session
anywhere or nowhere; TCP options (and a data offset below 5); frames padded past or cut short of
the IPv4 length, and runts; feed and other frames between them, with and without gaps. The
session ends flow_watch reports, with their flow and start cycle, are the model's disarm events,
each 3 cycles after the frame's last beat."""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.flow.packet import ACK, FIN, PSH, RST, Segment, build_segment
from sw.hal.mock_flows import MockFlowTable
from sw.hal.mock_t2t import MockT2t
from sw.hal.t2t import CamEntry, Reason, Table
from tb.lib.feed_log import PERIOD_PS, cycle
from tb.lib.frames import feed_frame, mixed
from tb.runner import run

N = 4
CARD_MAC, EXCHANGE_MAC = bytes.fromhex("02000000000a"), bytes.fromhex("02000000000b")
CARD_IP, EXCHANGE_IP = "10.10.0.2", "10.10.0.1"
OWNED = [True, True, False, True]  # flow 2 is the host's


def ip(s: str) -> int:
    return int.from_bytes(bytes(int(x) for x in s.split(".")), "big")


def flow_table() -> MockFlowTable:
    table = MockFlowTable(N)
    for i, f in enumerate(table.flows):
        f.enable, f.fpga = True, OWNED[i]
        f.local_ip, f.remote_ip = ip(CARD_IP), ip(EXCHANGE_IP)
        f.ports = (40000 + i) << 16 | (30000 + i)
    return table


def soupbin(rng: random.Random) -> bytes:
    """A run of SoupBinTCP packets, End of Session among them sometimes."""
    out = b""
    for _ in range(rng.choice([0, 1, 2, 5, 20])):
        kind = rng.random()
        if kind < 0.4:
            body = b"H"  # a heartbeat: three bytes
        elif kind < 0.5:
            body = b"Z"
        elif kind < 0.6:
            body = b""  # a length of 0: the next "type" byte is the next packet's length
        else:
            body = bytes([rng.choice(b"S+UA")]) + rng.randbytes(rng.randrange(0, 40))
        out += len(body).to_bytes(2, "big") + body
    return out


def segment(rng: random.Random) -> bytes:
    flow = rng.randrange(N + 1)  # N: a port pair no flow has
    flags = rng.choice([ACK, PSH | ACK, PSH | ACK, PSH | ACK, RST, RST | ACK, FIN | ACK])
    payload = soupbin(rng) if rng.random() < 0.9 else rng.randbytes(rng.randrange(0, 30))
    s = Segment(EXCHANGE_MAC, CARD_MAC, EXCHANGE_IP, CARD_IP, 30000 + flow, 40000 + flow,
                rng.getrandbits(32), rng.getrandbits(32), flags, payload)  # fmt: skip
    frame = bytearray(build_segment(s))
    roll = rng.random()
    if roll < 0.3:  # TCP options
        options = rng.choice([bytes.fromhex("0101080a") + rng.randbytes(8), b"\x01" * 4,
                              rng.randbytes(40)])  # fmt: skip
        frame[54:54] = options
        frame[46] = (20 + len(options)) // 4 << 4
        frame[16:18] = (int.from_bytes(frame[16:18], "big") + len(options)).to_bytes(2, "big")
    elif roll < 0.35:
        frame[46] = rng.randrange(0, 5) << 4  # nonsense: taken as 5 words
    roll = rng.random()
    if roll < 0.15:
        # padding past the IPv4 length, sometimes shaped as an End of Session that must not count
        frame += rng.choice([b"", b"\x00\x01Z"]) + rng.randbytes(rng.randrange(1, 20))
    elif roll < 0.3:
        frame = frame[: rng.randrange(40, len(frame) + 1)]  # cut short, runts among them
    return bytes(frame)


class Card:
    """The card model's view: its flow table, and every flow armed for each frame."""

    def __init__(self) -> None:
        self.table = flow_table()
        self.model = MockT2t(N, lambda f: self.table.owned(f) is not None,
                             lambda *_: (False, 0), lambda: 0, lambda: [True, True])  # fmt: skip
        for e in range(N):
            self.model.banks[self.model.active][Table.CAM][e] = CamEntry(100 + e, e, e).words()
        self.ends: list[tuple[int, int]] = []
        disarm = self.model._disarm

        def record(reason: Reason, at: int, *args: Any, **kwargs: Any) -> None:
            if reason is Reason.DISARM_SESSION:
                self.ends.append((kwargs["flow"], at))
            disarm(reason, at, *args, **kwargs)

        self.model._disarm = record  # type: ignore[method-assign]

    def arrive(self, frame: bytes, at: int) -> None:
        self.model.credits[:N] = [5] * N
        self.model.on_order_rx(frame, self.table.inbound(frame), at)


def key_word(table: MockFlowTable) -> int:
    """The keys port: flow i's key in bits [96i +: 96]."""
    return sum(int.from_bytes(f.key(), "big") << (96 * i) for i, f in enumerate(table.flows))


async def send(dut: Any, rng: random.Random, frame: bytes, gaps: float) -> tuple[int, int]:
    """Streams a frame; returns the cycles of its first and last beats."""
    first = last = 0
    for i in range(0, len(frame), 8):
        while i and rng.random() < gaps:
            dut.s_axis_tvalid.value = 0
            await RisingEdge(dut.clk)
            await FallingEdge(dut.clk)
        chunk = frame[i : i + 8]
        # lanes past the frame's end hold "Z": a walk that read them would see an End of Session
        dut.s_axis_tdata.value = int.from_bytes(chunk.ljust(8, b"Z"), "little")
        dut.s_axis_tkeep.value = (1 << len(chunk)) - 1
        dut.s_axis_tlast.value = int(i + 8 >= len(frame))
        dut.s_axis_tvalid.value = 1
        dut.s_axis_ts.value = cycle() if i == 0 else rng.getrandbits(64)  # read with beat 0 only
        if i == 0:
            first = cycle()
        last = cycle()
        await RisingEdge(dut.clk)
        await FallingEdge(dut.clk)
    dut.s_axis_tvalid.value = dut.s_axis_tlast.value = 0
    return first, last


async def watch(dut: Any, got: list[tuple[int, int, int]]) -> None:
    while True:
        await FallingEdge(dut.clk)
        if int(dut.end_valid.value):
            got.append((int(dut.end_flow.value), int(dut.end_ts.value), cycle()))


@cocotb.test()
async def session_ends_are_the_card_models(dut: Any) -> None:
    rng = random.Random(4502)
    Clock(dut.clk, PERIOD_PS, unit="ps").start()
    card = Card()
    dut.keys.value = key_word(card.table)
    dut.owned.value = sum(1 << i for i, o in enumerate(OWNED) if o)
    dut.s_axis_tvalid.value = dut.s_axis_tlast.value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    got: list[tuple[int, int, int]] = []
    cocotb.start_soon(watch(dut, got))
    lasts: dict[int, int] = {}
    for n in range(3000):
        roll = rng.random()
        if roll < 0.15:
            frame = feed_frame(rng)
        elif roll < 0.2:
            frame = mixed(rng)
        else:
            frame = segment(rng)
        if not frame:
            continue
        first, last = await send(dut, rng, frame, gaps=0.1 if n % 3 == 0 else 0.0)
        card.arrive(frame, first)
        lasts[first] = last
        for _ in range(rng.choice([0, 0, 1, 3])):  # back to back sometimes
            await RisingEdge(dut.clk)
            await FallingEdge(dut.clk)

    # From byte 54, land at lane 0 or 1, then take three zero lengths. The fourth
    # start needs the next beat for its type, and on lane 7 also for its length.
    for prefix in (bytes(2), b"\x00\x01H"):
        for size in (0, 1, 5, 6, 7, 8, 9, 10, 257):
            # End on the fourth start or skip a packet full of false Zs first.
            payload = prefix + bytes(6)
            if size:
                payload += size.to_bytes(2, "big") + b"H" + b"Z" * (size - 1)
            s = Segment(EXCHANGE_MAC, CARD_MAC, EXCHANGE_IP, CARD_IP, 30000, 40000,
                        1, 1, ACK, payload + b"\x00\x01Z")  # fmt: skip
            whole = build_segment(s)
            padded = bytearray(whole)
            padded[16:18] = (len(whole) - 14 - 1).to_bytes(2, "big")
            for frame in (whole, whole[:-1], bytes(padded)):
                first, last = await send(dut, rng, frame, gaps=0.0)
                card.arrive(frame, first)
                lasts[first] = last
    await ClockCycles(dut.clk, 5)
    assert [(f, ts) for f, ts, _ in got] == card.ends
    assert all(at == lasts[ts] + 3 for _, ts, at in got), "3 cycles after the last beat"
    flows = {f for f, _ in card.ends}
    assert len(card.ends) > 300 and flows == {i for i, o in enumerate(OWNED) if o}, flows


def test_flow_watch() -> None:
    run("flow_watch", __file__, {"N": N}, test_filter="session_ends")
