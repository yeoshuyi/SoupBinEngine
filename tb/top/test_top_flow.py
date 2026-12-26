"""The order port's flow hand-off through the RTL: nic_core built with flows, a cable between its
cages, the host driver over AXI-Lite.

The host sets up three TCP flows on port 0:
- flow 0, handed to the card: the host sends its frames with the stamped fields zero (some with
  the Order Token, some heartbeats, some poisoned);
- flow 1, handed to the card: the hot path sends its frames, pre-stamped from the flow's state
  (some poisoned); they pre-empt host frames on the wire, which arrive cut;
- flow 2, kept by the host: its frames, tagged all the same, must pass untouched (or be cut).
Midway the host takes flow 0 back, carries on from the state it reads, sends a few frames itself
and hands the flow over again. Everything arrives on port 1. On flows 0 and 1, the frames that
arrive whole must carry SEQ without a gap, IP IDs one apart and rising tokens, with good checksums;
the card's final state must follow from them. The card's retransmit ring, read back over the bus,
must hold the newest of those it committed (all but the host's own untagged ones) as they arrived.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer
from scapy.layers.inet import IP, TCP
from scapy.layers.l2 import Ether

from sw.hal.csr import BusError
from sw.hal.flows import (
    RETX_MAX,
    RETX_SLOT_BYTES,
    RETX_SLOTS,
    CtrFormat,
    Field,
    Flow,
    FlowTag,
    RetxFrame,
    ctr_cfg,
)
from sw.hal.nic import RETX_BASE, WINDOW_BYTES, Nic
from tb.lib.nic_bench import start_nic_core
from tb.runner import run

FLOWS = 4
DIGITS, CTR_OFF, TYPE_OFF = 14, 4, 3
CFG = ctr_cfg(CtrFormat.DEC, DIGITS, CTR_OFF, TYPE_OFF, ord("O"))


def bcd(value: int) -> int:
    return int(str(value), 16)


def unbcd(value: int) -> int:
    return int(f"{value:x}")


def make_flow(n: int, rng: random.Random) -> Flow:
    return Flow(
        local_ip=0x0A000001 + n,
        remote_ip=0x0A090001 + n,
        local_port=40000 + n,
        remote_port=9000 + n,
        seq=rng.getrandbits(32),
        ack=rng.getrandbits(32),
        ip_id=rng.getrandbits(16),
        ctr=bcd(rng.randrange(10**6, 10**9)),
        cfg=CFG,
    )


def ip_str(value: int) -> str:
    return ".".join(str(b) for b in value.to_bytes(4, "big"))


def soup(rng: random.Random, kind: bytes, token: bytes, long: bool = False) -> bytes:
    """A SoupBinTCP 'U' message carrying an OUCH message of type `kind` (padded out when long, so
    the frame is on the wire long enough to be cut)."""
    body = kind + token + rng.randbytes(rng.randrange(600, 1300) if long else rng.randrange(10, 60))
    return (len(body) + 1).to_bytes(2, "big") + b"U" + body


def frame(f: Flow, payload: bytes, seq: int, ack: int, ip_id: int) -> bytes:
    return bytes(
        Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02")
        / IP(src=ip_str(f.local_ip), dst=ip_str(f.remote_ip), id=ip_id)
        / TCP(sport=f.local_port, dport=f.remote_port, seq=seq, ack=ack, flags="PA", window=4096)
        / payload
    )


def token(value: int) -> bytes:
    return str(value).rjust(DIGITS, "0").encode()


@dataclass
class Model:
    """A flow's state as the frames that reach the wire whole advance it."""

    seq: int
    ip_id: int
    ctr: int  # the token's value

    def advance(self, payload: int, with_token: bool) -> None:
        self.seq = (self.seq + payload) & 0xFFFFFFFF
        self.ip_id = (self.ip_id + 1) & 0xFFFF
        self.ctr += with_token


@dataclass
class Hot:
    """The hot path's side of flow 1: frames pre-stamped from the flow's state."""

    flow: Flow
    model: Model
    sent: int = 0
    poisoned: int = 0
    stop: bool = False
    done: bool = False
    rng: random.Random = field(default_factory=lambda: random.Random(5))


async def hot_path(dut: Any, hot: Hot) -> None:
    rng = hot.rng
    while not hot.stop:
        await ClockCycles(dut.clk, rng.randrange(100, 900))
        if hot.stop:
            break
        m = hot.model
        payload = soup(rng, b"O", token(m.ctr))
        data = frame(hot.flow, payload, m.seq, hot.flow.ack, m.ip_id)
        poison = rng.random() < 0.15
        beats = [data[k : k + 8] for k in range(0, len(data), 8)]
        for k, beat in enumerate(beats):
            await FallingEdge(dut.clk)
            dut.hot_tx_tdata.value = int.from_bytes(beat.ljust(8, b"\0"), "little")
            dut.hot_tx_tkeep.value = (1 << len(beat)) - 1
            dut.hot_tx_tlast.value = int(k == len(beats) - 1)
            dut.hot_tx_tuser.value = int(poison and k == len(beats) - 1)
            dut.hot_tx_tvalid.value = 1
            dut.hot_tx_flow.value = 1
            dut.hot_tx_ctr.value = 1
            while True:  # tready as it stands before the edge decides the transfer
                await Timer(1, unit="ps")
                ready = int(dut.hot_tx_tready.value) & 1
                await RisingEdge(dut.clk)
                if ready:
                    break
                await FallingEdge(dut.clk)
        await FallingEdge(dut.clk)
        dut.hot_tx_tvalid.value = 0
        dut.hot_tx_tlast.value = 0
        dut.hot_tx_tuser.value = 0
        hot.sent += 1
        if poison:
            hot.poisoned += 1
        else:
            m.advance(len(payload), True)
    hot.done = True


def check_flow(frames: list[bytes], start: Model) -> Model:
    """The frames of one flow that arrived whole: gap-free SEQ, IP IDs one apart, tokens rising by
    one on the frames that carry them, good checksums. Returns the state they lead to."""
    m = Model(start.seq, start.ip_id, start.ctr)
    for data in frames:
        pkt = Ether(data)
        ip, tcp = pkt[IP], pkt[TCP]
        payload = bytes(tcp.payload)
        assert tcp.seq == m.seq, f"SEQ {tcp.seq:#x}, expected {m.seq:#x}"
        assert ip.id == m.ip_id, f"IP ID {ip.id:#x}, expected {m.ip_id:#x}"
        with_token = payload[TYPE_OFF : TYPE_OFF + 1] == b"O"
        if with_token:
            got = int(payload[CTR_OFF : CTR_OFF + DIGITS])
            assert got == m.ctr, f"token {got}, expected {m.ctr}"
        ip_sum, tcp_sum = ip.chksum, tcp.chksum
        del ip.chksum, tcp.chksum
        again = Ether(bytes(pkt))
        assert (again[IP].chksum, again[TCP].chksum) == (ip_sum, tcp_sum), "checksums"
        m.advance(len(payload), with_token)
    return m


def check_retx(nic: Nic, committed: list[RetxFrame]) -> None:
    """The ring holds the committed frames that fit a slot, the newest of them readable; its
    window repeats and refuses writes."""
    kept = [f for f in committed if len(f.data) <= RETX_MAX]
    head, frames = nic.retx_frames()
    assert (head, nic.regs.read("retx_oversize")) == (len(kept), len(committed) - len(kept))
    assert frames == kept[-min(head, RETX_SLOTS - 1) :]
    assert {f.hot for f in frames} == {False, True} and len(kept) < len(committed)
    again = RETX_BASE + WINDOW_BYTES - RETX_SLOTS * RETX_SLOT_BYTES
    assert nic.bus.read32(again) == nic.bus.read32(RETX_BASE)
    try:
        nic.bus.write32(RETX_BASE, 0)
    except BusError:
        return
    raise AssertionError("the ring's window took a write")


@cocotb.test()
async def flows_stay_gap_free_through_hand_offs_and_preemption(dut: Any) -> None:
    for name in ("hot_tx_flow", "hot_tx_ctr", "hot_tx_tdata", "hot_tx_tkeep"):
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)
    rng = random.Random(34)
    flows = [make_flow(n, rng) for n in range(3)]
    hot = Hot(flows[1], Model(flows[1].seq, flows[1].ip_id, unbcd(flows[1].ctr)))

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait = resume(_wait)

    async def _start_hot() -> None:
        cocotb.start_soon(hot_path(dut, hot))

    start_hot = resume(_start_hot)

    async def _stop_hot() -> None:
        hot.stop = True
        while not hot.done:
            await ClockCycles(dut.clk, 10)

    stop_hot = resume(_stop_hot)

    @bridge
    def host() -> tuple[dict[int, list[bytes]], int, dict[str, int], list[Flow]]:
        nic = Nic(bus)
        table = nic.flows()
        assert table.count == FLOWS
        for n, f in enumerate(flows):
            table.set_up(n, f)
        table.give(0)
        table.give(1)
        start_hot()
        sent = {"host0": 0, "poisoned0": 0, "host2": 0, "own0": 0, "bad": 0}
        expect2: list[bytes] = []
        got: dict[int, list[bytes]] = {0: [], 1: [], 2: []}
        arrived: list[RetxFrame] = []  # flows 0 and 1, as they arrived whole
        untagged: set[bytes] = set()  # the host's own frames of flow 0

        def drain() -> None:
            for rx in nic.receive(1):
                if rx.bad:
                    sent["bad"] += 1
                else:
                    pkt = Ether(rx.data)
                    assert TCP in pkt, f"not TCP: {rx.data.hex()}"
                    flow = pkt[TCP].sport - 40000
                    got[flow].append(rx.data)
                    if flow < 2:
                        arrived.append(RetxFrame(flow, flow == 1, rx.data))

        def send(frames: list[bytes], tags: list[FlowTag | None], poison: bool = False) -> None:
            while frames:
                n = nic.send(0, frames, poison, tags)
                frames, tags = frames[n:], tags[n:]
                drain()
                if frames:
                    wait(200)

        def card_frames(count: int) -> None:
            for _ in range(count):
                if rng.random() < 0.25:  # a frame of the host's own flow 2
                    f = flows[2]
                    data = frame(f, soup(rng, b"H", bytes(DIGITS)), rng.getrandbits(32), 1, 2)
                    send([data], [FlowTag(2, ctr=True)])
                    expect2.append(data)
                    sent["host2"] += 1
                    continue
                with_token = rng.random() < 0.7
                payload = soup(rng, b"O" if with_token else b"H", bytes(DIGITS), rng.random() < 0.5)
                poison = rng.random() < 0.1
                send([frame(flows[0], payload, 0, 0, 0)], [FlowTag(0, with_token)], poison)
                sent["host0"] += 1
                sent["poisoned0"] += poison
                if rng.random() < 0.3:
                    wait(rng.randrange(50, 400))
                    drain()

        card_frames(40)
        wait(2000)
        # The hand-off: carry on from what the card says. The host's own frames aren't cut while
        # it has the flow (it would have to send them again).
        nic.set_preempt(False)
        back = table.take_back(0)
        for _ in range(4):
            payload = soup(rng, b"O", token(unbcd(back.ctr)))
            data = frame(flows[0], payload, back.seq, back.ack, back.ip_id)
            untagged.add(data)
            send([data], [None])
            back = Flow(
                back.local_ip, back.remote_ip, back.local_port, back.remote_port,
                (back.seq + len(payload)) & 0xFFFFFFFF, back.ack, (back.ip_id + 1) & 0xFFFF,
                bcd(unbcd(back.ctr) + 1), back.cfg,
            )  # fmt: skip
            sent["own0"] += 1
        wait(1500)  # its own frames reach the wire before the card's state is written back
        for fld, value in ((Field.SEQ, back.seq), (Field.IP_ID, back.ip_id), (Field.CTR, back.ctr)):
            table.write(0, fld, value)
        table.give(0)
        nic.set_preempt(True)
        card_frames(40)
        wait(3000)
        stop_hot()
        card_frames(12)  # host frames among the ring's newest, after the hot frames
        wait(3000)
        for _ in range(20):
            drain()
            wait(200)
        assert nic.counters(1).rx_drops == 0
        check_retx(nic, [f for f in arrived if f.data not in untagged])
        # The host's own flow passes untouched: what arrives whole is what was sent, in order (a
        # hot frame may have cut some).
        rest = iter(expect2)
        assert all(any(data == want for want in rest) for data in got[2]), "flow 2 untouched"
        final = [table.take_back(n) for n in (0, 1)]
        sent["preemptions"] = nic.counters(0).preemptions
        return got, len(expect2), sent, final

    got, _, sent, final = await host()
    m0 = check_flow(got[0], Model(flows[0].seq, flows[0].ip_id, unbcd(flows[0].ctr)))
    m1 = check_flow(got[1], Model(flows[1].seq, flows[1].ip_id, unbcd(flows[1].ctr)))
    for m, f in ((m0, final[0]), (m1, final[1])):
        assert (m.seq, m.ip_id, m.ctr) == (f.seq, f.ip_id, unbcd(f.ctr)), "the card's state"
    assert (m1.seq, m1.ip_id, m1.ctr) == (hot.model.seq, hot.model.ip_id, hot.model.ctr)
    assert len(got[1]) == hot.sent - hot.poisoned, "every unpoisoned hot frame arrived"
    assert sent["preemptions"] > 0, "hot frames cut host frames"
    cut0 = sent["host0"] + sent["own0"] - sent["poisoned0"] - len(got[0])
    assert 3 <= cut0 <= sent["preemptions"], ("flow 0 frames cut", cut0, sent)
    dut._log.info("sent %s; flow 0 frames whole %d, hot %d", sent, len(got[0]), len(got[1]))


def test_top_flow() -> None:
    run("nic_core", __file__, {"FLOWS": FLOWS}, tag="flow")
