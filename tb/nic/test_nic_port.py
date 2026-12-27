"""cocotb tests for nic_port: host ring -> MAC -> line looped back -> classifier -> host ring.

Without flows, traffic from the host ring and the hot input loops back. With flows (an order port),
hot frames are stamped as host frames are, their SEQs and ends are reported, and the session ends of
card-owned flows are seen on the looped-back stream. The trigger taps show each received frame as
it arrives.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer
from scapy.layers.inet import IP, TCP
from scapy.layers.l2 import Ether

from sw.hal.flows import CtrFormat, Field, Op, ctr_cfg
from sw.hal.match import Entry, Fields, Key, pack_table, route
from tb.lib.eth import with_fcs
from tb.lib.frames import FEED_GROUP, FEED_PORT, beats, feed_frame, mixed
from tb.lib.serdes import serial_loopback
from tb.runner import run

SLOTS, SLOT_WORDS, ENTRIES, PORT = 8, 32, 4, 1
FLOWS = 4
END_LATENCY, SEQ_LATENCY, SESSION_LATENCY = 1, 1, 3
STAMP, CTR = 1 << 25, 1 << 24  # ring header bits; the flow number is at bits 23:20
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
        "hot_tx_stamp",
        "hot_tx_ctr",
        "hot_tx_flow",
        "flow_go",
        "flow_op",
        "flow_flow",
        "flow_field",
        "flow_value",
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


async def _host_send(dut: Any, frames: list[bytes], flags: int = 0) -> None:
    head = int(dut.tx_head.value)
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
            len(data) | flags,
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


async def _hot_send(dut: Any, frame: bytes, poison: bool = False) -> None:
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
        dut.hot_tx_tuser.value = int(poison and last)
        dut.hot_tx_tstart.value = int(not started)
        await RisingEdge(dut.clk)
        started = started or bool(int(dut.hot_tx_started.value))
        k += int(dut.hot_tx_tready.value)
    await FallingEdge(dut.clk)
    dut.hot_tx_tvalid.value = dut.hot_tx_tstart.value = dut.hot_tx_tuser.value = 0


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
    ends = cocotb.start_soon(_port_watch(dut, log := Log()))
    frames, hot_frames, got, hot_seen = await _traffic(dut, rng)
    ends.cancel()
    assert len(log.hot_ends) == len(hot_frames), "one end per hot frame, without flows too"
    assert [poisoned for _, poisoned in log.hot_ends] == [0] * len(hot_frames)
    assert log.flow_outputs == {(0, 0, 0, 0)}, "no flows: the flow outputs stay 0"
    assert log.seqs == [], "no flows: nothing is stamped"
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
    ends = cocotb.start_soon(_port_watch(dut, log := Log()))
    frames, hot_frames, got, _ = await _traffic(dut, rng)
    ends.cancel()
    cut = [g for g, bad, _, _ in got if bad]
    # A cut host frame ends with a bad beat, but it is not a hot frame: no end, no poison.
    assert [poisoned for _, poisoned in log.hot_ends] == [0] * len(hot_frames)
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


@dataclass
class Log:
    """What the port did, by clk cycle."""

    cycle: int = 0
    sent: list[tuple[int, bytes, int]] = field(default_factory=list)  # into the MAC
    starts: list[int] = field(default_factory=list)  # first beats into the MAC
    seqs: list[tuple[int, int]] = field(default_factory=list)  # (cycle, hot_tx_seq)
    hot_ends: list[tuple[int, int]] = field(default_factory=list)  # (cycle, poisoned)
    rx_ends: list[int] = field(default_factory=list)  # last beats out of the FCS strip
    session_ends: list[tuple[int, int, int]] = field(default_factory=list)  # (cycle, flow, ts)
    flow_outputs: set[tuple[int, int, int, int]] = field(default_factory=set)


# ---------------------------------------------------------------------- the trigger taps
# The early window's block holding the first Order Book ID byte of a feed frame.
ID_BLOCK = 9
# The header's tap latencies for a frame starting in lane 0, which is how eth_tx_ll sends: an
# aligned beat 1 cycle after its early block, the class 1 cycle after the beat with byte 37.
RX_TAP_LATENCY = 1
CLASS_BEAT = 37 // 8
CLASS_LATENCY = 1


@dataclass
class Taps:
    """One received frame as the taps show it."""

    early: bytearray = field(default_factory=lambda: bytearray(SLOT_WORDS * 8 + 16))
    block_at: dict[int, int] = field(default_factory=dict)  # early_blk -> clk cycle
    stream: bytes = b""
    beat_at: list[int] = field(default_factory=list)  # clk cycle of each aligned beat
    classes: list[tuple[int, int]] = field(default_factory=list)  # (cycle, hot)


async def _tap_watch(dut: Any, frames: list[Taps], verdicts: list[tuple[int, int]]) -> None:
    cycle = 0
    while True:
        await FallingEdge(dut.clk)
        cycle += 1
        if int(dut.trig_sof.value):
            frames.append(Taps())
        if int(dut.trig_early_valid.value):
            blk, shift = int(dut.trig_early_blk.value), int(dut.trig_early_shift.value)
            frames[-1].block_at[blk] = cycle
            for i, b in enumerate(int(dut.trig_early_bytes.value).to_bytes(8, "little")):
                if (at := 8 * blk + i - 4 * shift) >= 0:
                    frames[-1].early[at] = b
        if int(dut.trig_rx_tvalid.value):
            keep = int(dut.trig_rx_tkeep.value)
            raw = int(dut.trig_rx_tdata.value).to_bytes(8, "little")
            frames[-1].stream += bytes(b for i, b in enumerate(raw) if keep >> i & 1)
            frames[-1].beat_at.append(cycle)
        if int(dut.trig_class_valid.value):
            frames[-1].classes.append((cycle, int(dut.trig_class_hot.value)))
        if int(dut.trig_fcs_valid.value):
            verdicts.append((cycle, int(dut.trig_fcs_bad.value)))


@cocotb.test()
async def the_trigger_taps_show_each_frame_and_its_class_early(dut: Any) -> None:
    await _start(dut, preempt=False)
    rng = random.Random(17)
    sent = [feed_frame(rng, rng.randrange(60, 200)) for _ in range(6)]
    sent += [f for f in (mixed(rng) for _ in range(30)) if 60 <= len(f) <= SLOT_WORDS * 8]
    rng.shuffle(sent)
    frames: list[Taps] = []
    verdicts: list[tuple[int, int]] = []
    cocotb.start_soon(_tap_watch(dut, frames, verdicts))
    received: list[tuple[bytes, int, int, int]] = []
    receiver = cocotb.start_soon(_host_receive(dut, len(sent), received))
    await _host_send(dut, sent)
    await receiver
    assert [f.stream for f in frames] == [with_fcs(f) for f in sent]
    assert [bytes(t.early[: len(f)]) for t, f in zip(frames, sent, strict=True)] == sent
    assert [bad for _, bad in verdicts] == [0] * len(sent)
    hot = [route(TABLE, f, 0)[0] >> 1 & 1 for f in sent]
    assert [[h for _, h in t.classes] for t in frames] == [[h] for h in hot]
    assert set(hot) == {0, 1}
    for t in frames:
        assert t.beat_at == [t.block_at[k] + RX_TAP_LATENCY for k in range(len(t.beat_at))]
        assert t.classes[0][0] == t.beat_at[CLASS_BEAT] + CLASS_LATENCY
    late = [t.classes[0][0] - t.block_at[ID_BLOCK] for t in frames if ID_BLOCK in t.block_at]
    assert late and max(late) < 0, "decided before an Order Book ID can show"


async def _port_watch(dut: Any, log: Log) -> None:
    current = b""
    while True:
        await FallingEdge(dut.clk)
        log.cycle += 1
        if int(dut.tx_tvalid.value) and int(dut.tx_tready.value):
            keep = int(dut.tx_tkeep.value)
            raw = int(dut.tx_tdata.value).to_bytes(8, "little")
            if not current:
                log.starts.append(log.cycle)
            current += bytes(b for i, b in enumerate(raw) if keep >> i & 1)
            if int(dut.tx_tlast.value):
                log.sent.append((log.cycle, current, int(dut.tx_tuser.value)))
                current = b""
        if int(dut.hot_tx_seq_valid.value):
            log.seqs.append((log.cycle, int(dut.hot_tx_seq.value)))
        if int(dut.hot_tx_end.value):
            log.hot_ends.append((log.cycle, int(dut.hot_tx_poisoned.value)))
        else:
            assert not int(dut.hot_tx_poisoned.value)
        if int(dut.rx_tvalid.value) and int(dut.rx_tlast.value):
            log.rx_ends.append(log.cycle)
        valid = int(dut.flow_end_valid.value)
        if valid:
            end = (log.cycle, int(dut.flow_end_flow.value), int(dut.flow_end_ts.value))
            log.session_ends.append(end)
        log.flow_outputs.add(
            (
                int(dut.flow_owned.value),
                valid,
                int(dut.flow_end_flow.value) if valid else 0,
                int(dut.flow_end_ts.value) if valid else 0,
            )
        )


# ---------------------------------------------------------------------- the order port (FLOWS > 0)
TOKEN_DIGITS, TOKEN_AT = 14, 4
CFG = ctr_cfg(CtrFormat.DEC, TOKEN_DIGITS, TOKEN_AT)
CARD_IP, EXCHANGE_IP = "10.10.0.2", "10.10.0.1"
CARD_PORT, EXCHANGE_PORT = 40000, 30000
SEQ, ACK, IP_ID, TOKEN = 0x12345678, 0x9ABCDEF0, 0x4321, 1000


async def _flow_command(dut: Any, op: Op, flow: int, fld: int = 0, value: int = 0) -> int:
    await FallingEdge(dut.host_clk)
    dut.flow_op.value, dut.flow_flow.value = int(op), flow
    dut.flow_field.value, dut.flow_value.value = int(fld), value
    dut.flow_go.value = 1
    await FallingEdge(dut.host_clk)
    dut.flow_go.value = 0
    while int(dut.flow_busy.value):
        await FallingEdge(dut.host_clk)
    assert not int(dut.flow_refused.value)
    return int(dut.flow_rd_value.value)


async def _set_up(dut: Any, flow: int, local_port: int = CARD_PORT) -> None:
    def ip(s: str) -> int:
        return int.from_bytes(bytes(map(int, s.split("."))), "big")

    for fld, value in (
        (Field.LOCAL_IP, ip(CARD_IP)),
        (Field.REMOTE_IP, ip(EXCHANGE_IP)),
        (Field.PORTS, local_port << 16 | EXCHANGE_PORT),
        (Field.SEQ, SEQ),
        (Field.ACK, ACK),
        (Field.IP_ID, IP_ID),
        (Field.CTR, int(str(TOKEN), 16)),
        (Field.CTR_CFG, CFG),
        (Field.ENABLE, 1),
    ):
        await _flow_command(dut, Op.WRITE, flow, fld, value)


async def _own(dut: Any, flow: int, fpga: bool) -> None:
    await _flow_command(dut, Op.OWN, flow, value=int(fpga))
    while await _flow_command(dut, Op.READ, flow, Field.ENABLE) >> 2 & 1:
        pass


def _order(payload: bytes, seq: int = 0, ack: int = 0, ip_id: int = 0) -> bytes:
    """The card's frame to the exchange; as a template, its stamped fields are zero."""
    return bytes(
        Ether(src="02:00:00:00:00:0a", dst="02:00:00:00:00:0b")
        / IP(src=CARD_IP, dst=EXCHANGE_IP, id=ip_id)
        / TCP(sport=CARD_PORT, dport=EXCHANGE_PORT, seq=seq, ack=ack, flags="PA", window=4096)
        / payload
    )


def _reset_from_exchange(local_port: int) -> bytes:
    return bytes(
        Ether(src="02:00:00:00:00:0b", dst="02:00:00:00:00:0a")
        / IP(src=EXCHANGE_IP, dst=CARD_IP)
        / TCP(sport=EXCHANGE_PORT, dport=local_port, flags="R")
        / bytes(6)
    )


async def _start_order_port(dut: Any) -> Log:
    await _start(dut, preempt=False)
    log = Log()
    cocotb.start_soon(_port_watch(dut, log))
    return log


async def _hot(dut: Any, frame: bytes, flow: int, stamp: bool, poison: bool = False) -> None:
    await FallingEdge(dut.clk)
    dut.hot_tx_flow.value, dut.hot_tx_stamp.value, dut.hot_tx_ctr.value = flow, int(stamp), 1
    await _hot_send(dut, frame, poison)
    await Timer(1, unit="us")


async def _host(dut: Any, frame: bytes, flags: int = 0) -> None:
    await _host_send(dut, [frame], flags)
    await Timer(2, unit="us")


@cocotb.test()
async def a_hot_frame_asking_is_stamped_as_a_host_frame_is(dut: Any) -> None:
    await _start_order_port(dut)
    for flow in (0, 1):  # two flows in the same state
        await _set_up(dut, flow)
        await _own(dut, flow, True)
    template = _order(b"U" * TOKEN_AT + bytes(TOKEN_DIGITS))
    received: list[tuple[bytes, int, int, int]] = []
    receiver = cocotb.start_soon(_host_receive(dut, 2, received))
    await _host(dut, template, STAMP | CTR | 0 << 20)
    await _hot(dut, template, flow=1, stamp=True)
    await receiver
    by_host, by_hot = (data for data, *_ in received)
    assert by_hot == by_host
    assert all(not bad for _, bad, *_ in received)
    sent = Ether(by_hot)
    assert (sent[IP].id, sent[TCP].seq, sent[TCP].ack) == (IP_ID, SEQ, ACK)
    assert by_hot.endswith(str(TOKEN).rjust(TOKEN_DIGITS, "0").encode())
    ip_sum, tcp_sum = sent[IP].chksum, sent[TCP].chksum
    del sent[IP].chksum, sent[TCP].chksum
    again = Ether(bytes(sent))
    assert (again[IP].chksum, again[TCP].chksum) == (ip_sum, tcp_sum)
    payload = TOKEN_AT + TOKEN_DIGITS
    assert await _flow_command(dut, Op.READ, 1, Field.SEQ) == SEQ + payload, "it advanced"


@cocotb.test()
async def each_hot_frame_end_is_reported_once(dut: Any) -> None:
    log = await _start_order_port(dut)
    await _set_up(dut, 0)
    await _own(dut, 0, True)
    template = _order(b"U" * TOKEN_AT + bytes(TOKEN_DIGITS))
    ready = _order(b"H" * 40, SEQ, ACK, IP_ID)
    foreign = _order(b"F" * TOKEN_AT + bytes(TOKEN_DIGITS))
    await _host(dut, template, STAMP | CTR)
    await _hot(dut, ready, flow=0, stamp=False)  # passes untouched
    await _host(dut, foreign)  # a host frame: no end
    await _hot(dut, template, flow=0, stamp=True)
    await _hot(dut, ready, flow=2, stamp=False)  # a flow the card does not own
    await _hot(dut, ready, flow=0, stamp=False, poison=True)
    await _hot(dut, template, flow=0, stamp=True, poison=True)
    await _hot(dut, template, flow=2, stamp=True)  # asking, but not the card's flow
    assert len(log.sent) == 8
    hot = [log.sent[i] for i in (1, 3, 4, 5, 6, 7)]
    assert hot[0][1] == ready and hot[2][1] == ready
    assert [bad for *_, bad in hot] == [0, 0, 0, 1, 1, 0]
    assert log.hot_ends == [(cycle + END_LATENCY, bad) for cycle, _, bad in hot]
    # Only the hot frames stamped on the card's flow report a SEQ: the one on the wire.
    assert log.seqs == [
        (log.starts[i] + SEQ_LATENCY, Ether(log.sent[i][1])[TCP].seq) for i in (3, 6)
    ]


@cocotb.test()
async def a_cut_host_frame_reports_no_seq(dut: Any) -> None:
    await _start(dut, preempt=True)
    log = Log()
    cocotb.start_soon(_port_watch(dut, log))
    await _set_up(dut, 0)
    await _own(dut, 0, True)
    long = _order(b"U" * TOKEN_AT + bytes(TOKEN_DIGITS) + bytes(160))
    template = _order(b"U" * TOKEN_AT + bytes(TOKEN_DIGITS))
    host = cocotb.start_soon(_host_send(dut, [long], STAMP | CTR))
    while not log.starts:
        await FallingEdge(dut.clk)
    await _hot(dut, template, flow=0, stamp=True)
    await host
    await Timer(2, unit="us")
    assert [bad for *_, bad in log.sent] == [1, 0], "the host frame was cut"
    assert log.seqs == [(log.starts[1] + SEQ_LATENCY, SEQ)]


@cocotb.test()
async def session_ends_of_card_owned_flows_are_reported(dut: Any) -> None:
    log = await _start_order_port(dut)
    await _set_up(dut, 0, CARD_PORT)
    await _set_up(dut, 2, CARD_PORT + 2)
    assert int(dut.flow_owned.value) == 0
    await _own(dut, 2, True)
    assert int(dut.flow_owned.value) == 0b0100
    received: list[tuple[bytes, int, int, int]] = []
    receiver = cocotb.start_soon(_host_receive(dut, 2, received))
    await _host(dut, _reset_from_exchange(CARD_PORT))  # flow 0 is the host's
    assert log.session_ends == []
    await _host(dut, _reset_from_exchange(CARD_PORT + 2))
    await receiver
    ((cycle, flow, ts),) = log.session_ends
    assert flow == 2
    assert ts == received[1][3], "the frame's start time, as its ring header has it"
    assert cycle == log.rx_ends[1] + SESSION_LATENCY
    await _own(dut, 2, False)
    assert int(dut.flow_owned.value) == 0


PARAMETERS = {"PORT": PORT, "ENTRIES": ENTRIES, "SLOTS": SLOTS, "SLOT_WORDS": SLOT_WORDS}
ORDER_TESTS = "asking_is_stamped|end_is_reported|reports_no_seq|session_ends"


def test_nic_port() -> None:
    run("nic_port", __file__, PARAMETERS, test_filter=f"^(?!.*({ORDER_TESTS}))")


def test_nic_port_with_flows() -> None:
    run("nic_port", __file__, {**PARAMETERS, "FLOWS": FLOWS}, test_filter=ORDER_TESTS)
