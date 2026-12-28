"""Smoke test of the trading block's top, FEED_PORT 0 and 1, through the host bus alone, with a
cable between the cages.

The block answers in the NIC's register window with its identity, map version, sizes and feed
port. A host fire then puts one order on the order port's wire: it arrives on port 1, and scapy
reads it as the flow's next segment, stamped, with good checksums.

The host fire's latency is measured at the block's window and at port 0's MAC: the start block
leaves 3 cycles after the fire write (the later of its AW and W handshakes), and the commit comes
0 or 1 cycles after the model's order_end, which is counted from the fire decision, 2 cycles after
the write. Each cycle the transmit gearbox pauses adds one.

The emitter's last beat, the last chance to poison the frame, is checked against the card model's
poison_at. The emitter has no register between go and beat 0, and line_mux takes a beat each cycle
unless the MAC holds it back, so the last beat is taken ceil(len/8) - 1 cycles after go, plus those
stalls. With no gearbox pause hot_tx_end comes 2 cycles after it at every length: the frame is past
poisoning before the port reports it.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

import cocotb
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles, ReadOnly, RisingEdge, with_timeout
from scapy.layers.inet import IP, TCP
from scapy.layers.l2 import Ether

from sw.hal.mock_t2t import (
    FCS,
    FIRE_DELAY,
    PREAMBLE,
    TX_START,
    beat,
    busy_end,
    hot_tx_end,
    poison_at,
)
from sw.hal.nic import Nic
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import (
    HEADER_BYTES,
    ROW_WORDS,
    TAPS,
    CamEntry,
    Reason,
    Rule,
    T2t,
    Table,
    header_words,
    pack_bytes,
)
from sw.hal.test_mock_t2t import EXCHANGE_MAC, add
from sw.pktio.profile import Profile, apply_port_roles
from sw.pktio.udp import Datagram, build, multicast_mac
from sw.proto.moldudp64 import Packet
from tb.lib.feed_log import H_PORTS
from tb.lib.nic_bench import start_nic_core
from tb.runner import run
from tb.top.test_top_flow import CTR_OFF, DIGITS, frame, make_flow, soup, token, unbcd

BOOK, SLOT = 7, 3
WINDOW = 0x120000  # the block's window in the card's address map
OKAY, SLVERR = 0, 2
ANSWER_US = 5  # far beyond one crossing and back
FIRE_DECIDED = 2  # cycles from the fire write to the block's decision
START_BLOCK_AFTER = 3  # cycles from the fire write to the start block, on a quiet line
MAX_FRAME = 240


@cocotb.test()
async def the_block_answers_and_a_host_fire_reaches_the_wire(dut: Any) -> None:
    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)
    feed_port, flows = int(dut.FEED_PORT.value), int(dut.FLOWS.value)
    flow = make_flow(0, random.Random(34))
    payload = soup(random.Random(1), b"O", bytes(DIGITS))
    template = frame(flow, payload, 0, 0, 0)  # the stamped fields zero

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait = resume(_wait)

    @bridge
    def host() -> list[bytes]:
        nic = Nic(bus)
        t2t = T2t(bus)
        assert t2t.regs.read("version") == BLOCK.register("version").reset
        assert (t2t.cam_entries, t2t.slots, t2t.flows, t2t.log_records) == (64, 64, flows, 128)
        assert t2t.feed_port == feed_port

        nic.flows().set_up(0, flow)
        nic.flows().give(0)
        t2t.write_row(Table.HEADERS, 0, header_words(template[:HEADER_BYTES], len(template)))
        tail = pack_bytes(template[HEADER_BYTES:], ROW_WORDS[Table.TEMPLATES])
        t2t.write_row(Table.TEMPLATES, SLOT, tail)
        t2t.write_row(Table.CAM, 0, CamEntry(BOOK, 0, SLOT).words())
        t2t.swap()
        t2t.regs.update("limits", bucket_burst=1, max_outstanding=1)
        t2t.regs.update("ctrl", arm_all=1)
        t2t.set_credit(0, 1)
        t2t.fire(0)

        got: list[bytes] = []
        for _ in range(20):
            got += [rx.data for rx in nic.receive(1) if not rx.bad]
            if got:
                break
            wait(50)
        assert [r.reason for r in t2t.read_log()] == [Reason.COMMITTED]
        # the frame left on the order port, and nothing else left either port
        assert [nic.regs.read("tx_frames", p) for p in (0, 1)] == [1, 0]
        return got

    got = await host()
    assert len(got) == 1
    pkt = Ether(got[0])
    ip, tcp = pkt[IP], pkt[TCP]
    assert (tcp.sport, tcp.dport) == (flow.local_port, flow.remote_port)
    assert (tcp.seq, tcp.ack, ip.id) == (flow.seq, flow.ack, flow.ip_id)
    sums = ip.chksum, tcp.chksum
    del ip.chksum, tcp.chksum
    again = Ether(bytes(pkt))
    assert (again[IP].chksum, again[TCP].chksum) == sums, "checksums"
    want = payload[:CTR_OFF] + token(unbcd(flow.ctr)) + payload[CTR_OFF + DIGITS :]
    assert bytes(tcp.payload) == want


async def pulse_rst_after_take(dut: Any, write: bool, offset: int) -> None:
    """A one-cycle rst, `offset` cycles after the cycle in which the block takes the access."""
    block = dut.u_t2t
    channel = "aw" if write else "ar"
    valid = getattr(block, f"s_axil_{channel}valid")
    ready = getattr(block, f"s_axil_{channel}ready")
    while True:
        await RisingEdge(dut.clk)
        await ReadOnly()
        if int(valid.value) and int(ready.value):
            break
    for _ in range(1 + offset):
        await RisingEdge(dut.clk)
    dut.rst.value = 1
    await RisingEdge(dut.clk)
    dut.rst.value = 0


@cocotb.test()
@cocotb.parametrize(write=[False, True])
async def a_line_reset_leaves_the_window_answering(dut: Any, write: bool) -> None:
    """rst alone, with no host reset: every access still completes."""
    for name in H_PORTS:
        getattr(dut, name).value = 0
    master = (await start_nic_core(dut)).master
    ident = BLOCK.register("id")

    async def read_id() -> None:
        resp = await with_timeout(master.read(WINDOW + ident.offset, 4), ANSWER_US, "us")
        assert int(resp.resp) == OKAY
        assert int.from_bytes(resp.data, "little") == ident.field("value").reset

    # while idle
    await RisingEdge(dut.clk)
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    dut.rst.value = 0
    await read_id()

    for offset in range(5):
        pulse = cocotb.start_soon(pulse_rst_after_take(dut, write, offset))
        if write:
            access = master.write(WINDOW + BLOCK.register("ctrl").offset, bytes(4))
        else:
            access = master.read(WINDOW + ident.offset, 4)
        resp = await with_timeout(access, ANSWER_US, "us")
        await pulse
        # the block's answer shows two cycles after it takes an access, and a reset in either of
        # those two cycles cuts it
        assert int(resp.resp) == (SLVERR if offset < 2 else OKAY), f"offset {offset}"
        await read_id()


def port0(dut: Any) -> Any:
    return dut.u_nic.g_port[0].port_i


class Watch:
    """The fire writes the block takes, the start blocks and ends of port 0's card frames, and the
    cycles the transmit gearbox pauses, all on one cycle count."""

    def __init__(self, dut: Any) -> None:
        self.cycle = 0
        self.writes: list[int] = []
        self.starts: list[int] = []
        self.ends: list[int] = []
        self.goes: list[int] = []  # the emitter's go cycles
        self.lasts: list[int] = []  # the cycles its last beats are taken
        self.busy_ends: list[int] = []  # the last cycle of each BUSY
        self.busy = False
        self.stalls: set[int] = set()  # cycles the hot input holds a beat back
        self.pauses: set[int] = set()
        cocotb.start_soon(self._run(dut))

    async def _run(self, dut: Any) -> None:
        block, port = dut.u_t2t, port0(dut)
        mac = port.mac_i.tx_i.frame_i
        fire = BLOCK.register("fire").offset
        aw: int | None = None  # the cycle and address of a write's AW
        address, w_at = 0, None
        while True:
            await RisingEdge(dut.clk)
            await ReadOnly()
            self.cycle += 1
            if int(block.s_axil_awvalid.value) and int(block.s_axil_awready.value):
                aw, address = self.cycle, int(block.s_axil_awaddr.value)
            if int(block.s_axil_wvalid.value) and int(block.s_axil_wready.value):
                w_at = self.cycle
            if aw is not None and w_at is not None:
                if address == fire:
                    self.writes.append(max(aw, w_at))
                aw = w_at = None
            if not int(mac.en.value):
                self.pauses.add(self.cycle)
            if int(block.u_emit.go.value):
                self.goes.append(self.cycle)
            if int(block.hot_tx_tvalid.value):
                if not int(block.hot_tx_tready.value):
                    self.stalls.add(self.cycle)
                elif int(block.hot_tx_tlast.value):
                    self.lasts.append(self.cycle)
            busy = bool(int(block.u_inflight.busy.value))
            if self.busy and not busy:
                self.busy_ends.append(self.cycle - 1)
            self.busy = busy
            if int(port.hot_tx_started.value):
                self.starts.append(self.cycle)
            if int(port.hot_tx_end.value):
                self.ends.append(self.cycle)

    def paused(self, fire: int) -> list[int]:
        """The gearbox's pauses from where that fire's start block is due to its end."""
        first, end = self.writes[fire] + START_BLOCK_AFTER, self.ends[fire]
        return [c for c in range(first, end) if c in self.pauses]

    def trigger_paused(self, order: int) -> list[int]:
        """The pauses from a trigger's order's fire, whose beat 0 is out in that cycle, to its
        end."""
        return [c for c in range(self.goes[order], self.ends[order]) if c in self.pauses]


def order_payload(filler: int) -> bytes:
    """A SoupBinTCP 'U' message with an OUCH order: 18 bytes and the filler."""
    body = b"O" + bytes(DIGITS + filler)
    return (len(body) + 1).to_bytes(2, "big") + b"U" + body


def load_order(t2t: T2t, template: bytes, entry: int = 0, slot: int = SLOT) -> None:
    """Entry `entry` of flow 0 sends `template` from `slot`, in the shadow bank."""
    t2t.write_row(Table.HEADERS, 0, header_words(template[:HEADER_BYTES], len(template)))
    tail = pack_bytes(template[HEADER_BYTES:], ROW_WORDS[Table.TEMPLATES])
    t2t.write_row(Table.TEMPLATES, slot, tail)
    t2t.write_row(Table.CAM, entry, CamEntry(BOOK + entry, 0, slot).words())
    t2t.write_row(Table.RULES, entry, Rule().words())  # for a feed message's trigger


def arm(t2t: T2t, entries: int) -> None:
    """No limit in the way of firing the entries again and again."""
    for period in ("bucket_period", "poison_period"):
        t2t.regs.write(period, 0)
    t2t.regs.update("limits", bucket_burst=8, poison_burst=8, max_outstanding=0)
    t2t.regs.update("ctrl", arm_all=1)
    for entry in range(entries):
        t2t.set_credit(entry, 200)


@cocotb.test()
async def a_host_fire_takes_the_stated_cycles(dut: Any) -> None:
    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)
    watch = Watch(dut)
    rng = random.Random(54)
    flow = make_flow(0, rng)
    # every length modulo 8, and the longest frame
    short = len(frame(flow, order_payload(0), 0, 0, 0))
    lengths = [*range(short, short + 8), MAX_FRAME]

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait: Callable[[int], None] = resume(_wait)

    @bridge
    def host() -> list[tuple[int, int]]:
        nic = Nic(bus)
        t2t = T2t(bus)
        nic.flows().set_up(0, flow)
        nic.flows().give(0)
        arm(t2t, 1)
        fired: list[tuple[int, int]] = []  # each fire's length and the record's order_end
        for length in lengths:
            load_order(t2t, frame(flow, order_payload(length - short), 0, 0, 0))
            t2t.swap()
            for _ in range(10):  # until one of them has no gearbox pause
                t2t.fire(0)
                wait(rng.randrange(60, 90))
                [record] = t2t.read_log()
                assert record.reason == Reason.COMMITTED
                fired.append((length, record.order_end))
                nic.receive(1)
                if not watch.paused(len(fired) - 1):
                    break
        return fired

    fired = await host()
    assert len(watch.writes) == len(watch.starts) == len(watch.ends) == len(fired)
    assert len(watch.goes) == len(watch.lasts) == len(fired)
    unpaused = set()
    for i, (length, logged) in enumerate(fired):
        write, start, end = watch.writes[i], watch.starts[i], watch.ends[i]
        order_end = TX_START + beat(PREAMBLE + length + FCS - 1)
        assert logged == order_end
        paused = watch.paused(i)
        go, last = watch.goes[i], watch.lasts[i]
        stalls = sum(go <= c < last for c in watch.stalls)
        assert last - go == poison_at(0, length) + stalls, f"{length} bytes, {stalls} stalls"
        late_start = start - (write + START_BLOCK_AFTER)
        assert late_start == sum(c < start for c in paused), f"start block {start - write} after"
        decided = write + FIRE_DECIDED
        after = end - decided - order_end - len(paused)
        assert after == (1 if 1 <= length % 8 <= 4 else 0), f"{length} bytes: end {after} after"
        # the card model's hot_tx_end and BUSY, to the cycle, but for the gearbox's pauses
        assert end - decided - len(paused) == hot_tx_end(0, length, host=True), length
        free = watch.busy_ends[i] - decided - len(paused)
        assert free == busy_end(0, length, host=True), f"{length} bytes: BUSY to {free}"
        if not paused:
            unpaused.add(length % 8)
            assert end - last == 2, f"{length} bytes: end {end - last} after the last beat"
    assert unpaused == set(range(8)), "every length class seen without a gearbox pause"


@cocotb.test()
async def a_triggers_order_ends_as_the_model_times_it(dut: Any) -> None:
    """A feed frame from the other cage: the order's hot_tx_end and BUSY, counted from the fire,
    are the model's but for the transmit gearbox's pauses, at every length modulo 8."""
    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)
    watch = Watch(dut)
    feed_port = int(dut.FEED_PORT.value)
    profile = Profile(feed_port=feed_port)
    rng = random.Random(189)
    flow = make_flow(0, rng)
    short = len(frame(flow, order_payload(0), 0, 0, 0))
    lengths = [*range(short, short + 8), MAX_FRAME]
    obid_end = 14 + 20 + 8 + 20 + 2 + TAPS[ord("A")].order_book_id + 4
    fire_at = beat(obid_end - 1) + FIRE_DELAY  # a receive gearbox pause before it adds one

    async def _wait(cycles: int) -> None:
        await ClockCycles(dut.host_clk, cycles)

    wait: Callable[[int], None] = resume(_wait)

    @bridge
    def host() -> list[tuple[int, int, int]]:
        nic = Nic(bus)
        t2t = T2t(bus)
        apply_port_roles(nic, profile)
        nic.flows().set_up(0, flow)
        nic.flows().give(0)
        arm(t2t, 1)
        # the frame's verdict comes late in the shortest orders' time on the line
        t2t.regs.update("ctrl", deadline_margin=0)
        out: list[tuple[int, int, int]] = []  # each order's length, fire and go index
        sequence = 1
        for length in lengths:
            load_order(t2t, frame(flow, order_payload(length - short), 0, 0, 0))
            t2t.swap()
            for _ in range(10):  # until one of them has no pause, on either side
                payload = Packet("SESSION001", sequence, (add(obid=BOOK),)).encode()
                sequence += 1
                datagram = Datagram(
                    EXCHANGE_MAC, multicast_mac(profile.feed_group), profile.exchange_ip,
                    profile.feed_group, 50000, profile.feed_udp_port, payload,
                )  # fmt: skip
                nic.send(1 - feed_port, [build(datagram)])
                wait(rng.randrange(120, 160))
                [record] = t2t.read_log()
                assert record.reason in (Reason.COMMITTED, Reason.POISON_FCS), record
                nic.receive(1)
                nic.receive(feed_port)
                if record.reason == Reason.COMMITTED:
                    out.append((length, record.fire, len(watch.goes) - 1))
                    if record.fire == fire_at and not watch.trigger_paused(len(watch.goes) - 1):
                        break
        return out

    fired = await host()
    assert len(watch.goes) == len(watch.ends) == len(watch.busy_ends)
    unpaused = set()
    for length, fire, i in fired:
        assert fire in (fire_at, fire_at + 1), f"{length} bytes: fired at {fire}"
        go, paused = watch.goes[i], watch.trigger_paused(i)
        end = watch.ends[i] - go - len(paused)
        assert end == hot_tx_end(0, length, host=False), f"{length} bytes: hot_tx_end at {end}"
        free = watch.busy_ends[i] - go - len(paused)
        assert free == busy_end(0, length, host=False), f"{length} bytes: BUSY to {free}"
        if not paused and fire == fire_at:
            unpaused.add(length % 8)
    assert unpaused == set(range(8)), "every length class seen without a gearbox pause"


def test_top_t2t_feed_port_0() -> None:
    run("top_t2t", __file__, {"FEED_PORT": 0})


def test_top_t2t_feed_port_1() -> None:
    run("top_t2t", __file__, {"FEED_PORT": 1})
