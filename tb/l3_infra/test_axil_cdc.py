"""cocotb tests for axil_cdc: AXI-Lite transactions cross to a register file on another clock.

Both sides are driven by hand, a cycle at a time: inputs change just after a rising edge and every
output is read once the cycle has settled, so it is what the next edge samples. The slave answers
after a random time, with SLVERR on some addresses, and raises dst_hold at random; it checks that
it never holds two transactions and that none starts while dst_hold is high. The clock periods come
from the plusargs. Some tests stop dst_clk, which the bridge must answer with SLVERR.
"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, ReadOnly, RisingEdge
from cocotb.utils import get_sim_time

from tb.runner import run

AW = 20
OKAY, SLVERR, DECERR = 0, 2, 3
ADDRESSES = [0x00000, 0x00004, 0x00008, 0x7FFFC, 0x80000, 0xABCD0, 0xFFFF8, 0xFFFFC]
ERRORS = {0x00008: SLVERR, 0xABCD0: SLVERR, 0xFFFF8: DECERR}
ANSWER_CYCLES = 1  # the quickest slave here answers in the cycle after it takes the request
DEAD_CYCLES = 64  # the module's default
REFUSED = (0, SLVERR)  # the bridge's own read answer


def _sig(dut: Any, name: str) -> int:
    handle = dut
    for part in name.split("."):  # an inner signal, such as cdc_i.src_busy
        handle = getattr(handle, part)
    return int(handle.value)


def _merge(old: int, data: int, strb: int) -> int:
    for byte in range(4):
        if strb >> byte & 1:
            old = (old & ~(0xFF << 8 * byte)) | (data & (0xFF << 8 * byte))
    return old


@dataclass(frozen=True)
class Write:
    addr: int
    data: int
    strb: int


class Slave:
    """A register file on the dst side, one transaction at a time."""

    def __init__(self, dut: Any, rng: random.Random, quick: bool = False) -> None:
        self.dut = dut
        self.rng = rng
        self.quick = quick  # ready at once and answering after ANSWER_CYCLES
        self.hold = 0
        self.random_hold = False
        self.mute = False  # takes requests and does not answer them
        self.clock: Clock  # drives dst_clk
        self.words: dict[int, int] = {}
        self.writes: list[Write] = []
        self.write_resps: list[int] = []
        self.reads: list[int] = []
        self.answers: list[tuple[int, int]] = []  # (rdata, rresp) as given
        self.started: list[float] = []  # when each transaction's valid first showed
        self.answered: list[float] = []  # the edge that took each response

    async def serve(self) -> None:
        dut = self.dut
        channels = ("aw", "w", "ar")
        taken: dict[str, tuple[int, ...]] = {}
        offered: dict[str, tuple[int, ...]] = {}
        kind = ""  # "w" or "r" while a transaction is outstanding
        wait = 0
        responding = False
        hold_left = 0
        while True:
            await RisingEdge(dut.dst_clk)
            if self.random_hold:
                if hold_left == 0:
                    self.hold = int(self.rng.random() < 0.4)
                    hold_left = self.rng.choice([1, 1, 2, 5, 30])
                hold_left -= 1
            dut.dst_hold.value = self.hold
            ready = {c: int(self.quick or self.rng.random() < 0.5) for c in channels}
            for c in channels:
                getattr(dut, f"m_axil_{c}ready").value = ready[c]
            complete = (kind == "w" and {"aw", "w"} <= taken.keys()) or (
                kind == "r" and "ar" in taken
            )
            if complete and not responding and not self.mute:
                if wait:
                    wait -= 1
                else:
                    responding = True
                    self._answer(kind, taken)
            dut.m_axil_bvalid.value = int(responding and kind == "w")
            dut.m_axil_rvalid.value = int(responding and kind == "r")

            await ReadOnly()
            valid = {c: _sig(dut, f"m_axil_{c}valid") for c in channels}
            if not kind and any(valid.values()):
                assert not _sig(dut, "dst_hold"), "issued while dst_hold is high"
                assert valid["aw"] == valid["w"] != valid["ar"], "one kind, AW and W together"
                kind = "w" if valid["aw"] else "r"
                wait = ANSWER_CYCLES - 1 if self.quick else self.rng.choice([0, 0, 1, 3, 12])
                self.started.append(get_sim_time("ps"))
            for c in channels:
                if not valid[c]:
                    assert c not in offered, f"{c}valid dropped before ready"
                    continue
                assert c not in taken, "a second transaction while one is outstanding"
                assert (kind == "r") == (c == "ar"), "a read and a write in flight together"
                payload = self._payload(c)
                assert offered.get(c, payload) == payload, f"{c} payload changed"
                offered[c] = payload
                if ready[c]:
                    taken[c] = offered.pop(c)
            if responding:
                # The bridge takes it at the next edge.
                assert _sig(dut, "m_axil_bready" if kind == "w" else "m_axil_rready")
                await RisingEdge(dut.dst_clk)
                self.answered.append(get_sim_time("ps"))
                dut.m_axil_bvalid.value = 0
                dut.m_axil_rvalid.value = 0
                taken.clear()
                kind = ""
                responding = False

    def _payload(self, channel: str) -> tuple[int, ...]:
        names = {"aw": ("awaddr",), "w": ("wdata", "wstrb"), "ar": ("araddr",)}[channel]
        return tuple(_sig(self.dut, f"m_axil_{n}") for n in names)

    def _answer(self, kind: str, taken: dict[str, tuple[int, ...]]) -> None:
        if kind == "w":
            (addr,), (data, strb) = taken["aw"], taken["w"]
            resp = ERRORS.get(addr, OKAY)
            self.writes.append(Write(addr, data, strb))
            self.write_resps.append(resp)
            if resp == OKAY:
                self.words[addr] = _merge(self.words.get(addr, 0), data, strb)
            self.dut.m_axil_bresp.value = resp
        else:
            (addr,) = taken["ar"]
            resp = ERRORS.get(addr, OKAY)
            # An error's data is arbitrary: it must come back as given all the same.
            data = self.words.get(addr, 0) if resp == OKAY else self.rng.getrandbits(32)
            self.reads.append(addr)
            self.answers.append((data, resp))
            self.dut.m_axil_rdata.value = data
            self.dut.m_axil_rresp.value = resp


@dataclass
class Master:
    """The src side: AW, W and AR are offered independently, B and R are taken at random."""

    dut: Any
    rng: random.Random
    gaps: float = 0.0  # chance per cycle that a channel holds its next item back
    stall: float = 0.0  # chance per cycle that a response is not taken
    aw: deque[tuple[int, ...]] = field(default_factory=deque)
    w: deque[tuple[int, ...]] = field(default_factory=deque)
    ar: deque[tuple[int, ...]] = field(default_factory=deque)
    bresps: list[int] = field(default_factory=list)
    rdatas: list[tuple[int, int]] = field(default_factory=list)
    log: list[tuple[str, float]] = field(default_factory=list)  # handshakes and first valids

    def write(self, item: Write) -> None:
        self.aw.append((item.addr,))
        self.w.append((item.data, item.strb))

    def read(self, addr: int) -> None:
        self.ar.append((addr,))

    async def serve(self) -> None:
        dut = self.dut
        channels = {
            "aw": (self.aw, ("awaddr",)),
            "w": (self.w, ("wdata", "wstrb")),
            "ar": (self.ar, ("araddr",)),
        }
        offering = dict.fromkeys(channels, False)
        shown = {"b": False, "r": False}
        while True:
            await RisingEdge(dut.src_clk)
            for c, (queue, names) in channels.items():
                if not offering[c] and queue and self.rng.random() >= self.gaps:
                    offering[c] = True
                    for name, value in zip(names, queue[0], strict=True):
                        getattr(dut, f"s_axil_{name}").value = value
                getattr(dut, f"s_axil_{c}valid").value = int(offering[c])
            ready = {c: int(self.rng.random() >= self.stall) for c in shown}
            for c in shown:
                getattr(dut, f"s_axil_{c}ready").value = ready[c]
            await ReadOnly()
            now = get_sim_time("ps")
            for c, (queue, _) in channels.items():
                if offering[c] and _sig(dut, f"s_axil_{c}ready"):
                    queue.popleft()
                    offering[c] = False
                    self.log.append((c, now))
            for c in shown:
                if not _sig(dut, f"s_axil_{c}valid"):
                    assert not shown[c], f"{c}valid dropped before ready"
                    continue
                if not shown[c]:
                    self.log.append((c, now))
                shown[c] = not ready[c]
                if ready[c] and c == "b":
                    self.bresps.append(_sig(dut, "s_axil_bresp"))
                elif ready[c]:
                    self.rdatas.append((_sig(dut, "s_axil_rdata"), _sig(dut, "s_axil_rresp")))


async def _start(dut: Any, seed: int, quick: bool = False) -> tuple[Master, Slave]:
    Clock(dut.src_clk, int(cocotb.plusargs["src_ps"]), unit="ps").start()
    dst_clock = Clock(dut.dst_clk, int(cocotb.plusargs["dst_ps"]), unit="ps")
    dst_clock.start()
    for name in ("awaddr", "awvalid", "wdata", "wstrb", "wvalid", "bready"):
        getattr(dut, f"s_axil_{name}").value = 0
    for name in ("araddr", "arvalid", "rready"):
        getattr(dut, f"s_axil_{name}").value = 0
    for name in ("awready", "wready", "arready", "bvalid", "bresp", "rvalid", "rdata", "rresp"):
        getattr(dut, f"m_axil_{name}").value = 0
    dut.dst_hold.value = 0
    dut.src_rst.value = dut.dst_rst.value = 1
    await ClockCycles(dut.src_clk, 4)
    await ClockCycles(dut.dst_clk, 4)
    dut.src_rst.value = dut.dst_rst.value = 0
    rng = random.Random(seed)
    master = Master(dut, random.Random(rng.random()))
    slave = Slave(dut, random.Random(rng.random()), quick)
    slave.clock = dst_clock
    cocotb.start_soon(master.serve())
    cocotb.start_soon(slave.serve())
    cocotb.start_soon(_command_holds(dut))
    return master, slave


async def _drain(dut: Any, master: Master, writes: int, reads: int) -> None:
    while len(master.bresps) < writes or len(master.rdatas) < reads:
        await RisingEdge(dut.src_clk)
    await ClockCycles(dut.src_clk, 20)  # anything duplicated would show up now
    assert not _sig(dut, "cdc_i.src_lost"), "a command was raised while one was crossing"


async def _command_holds(dut: Any) -> None:
    """The crossing samples its command bus while busy: it must not move then."""
    held: int | None = None
    while True:
        await RisingEdge(dut.src_clk)
        await ReadOnly()
        if _sig(dut, "cdc_i.src_busy"):
            cmd = _sig(dut, "cdc_i.src_cmd")
            assert held is None or cmd == held, f"command moved while busy: {held:#x} -> {cmd:#x}"
            held = cmd
        else:
            held = None


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def random_traffic_arrives_once_and_in_order(dut: Any) -> None:
    master, slave = await _start(dut, 11)
    cocotb.start_soon(_stays_alive(dut))
    slave.random_hold = True
    rng = random.Random(12)
    writes: list[Write] = []
    reads: list[int] = []
    # Back to back first, then with gaps and slow responses.
    for gaps, stall in ((0.0, 0.0), (0.7, 0.5)):
        master.gaps, master.stall = gaps, stall
        for _ in range(300):
            addr = rng.choice([*ADDRESSES, rng.randrange(0, 1 << AW, 4)])
            if rng.random() < 0.5:
                writes.append(Write(addr, rng.getrandbits(32), rng.getrandbits(4)))
                master.write(writes[-1])
            else:
                reads.append(addr)
                master.read(addr)
        await _drain(dut, master, len(writes), len(reads))
    assert slave.writes == writes
    assert slave.reads == reads
    assert master.bresps == slave.write_resps
    assert master.rdatas == slave.answers
    assert {SLVERR, DECERR} <= set(master.bresps) & {resp for _, resp in master.rdatas}


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def waiting_reads_and_writes_alternate(dut: Any) -> None:
    master, _ = await _start(dut, 21)
    for i in range(8):
        master.write(Write(0x100 + 4 * i, i, 0xF))
        master.read(0x100 + 4 * i)
    await _drain(dut, master, 8, 8)
    kinds = [kind for kind, _ in master.log if kind in ("b", "r")]
    assert kinds == ["b", "r"] * 8
    assert master.rdatas == [(i, OKAY) for i in range(8)], "each read sees the write before it"


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def hold_keeps_a_transaction_back_but_not_an_issued_one(dut: Any) -> None:
    master, slave = await _start(dut, 31)
    slave.hold = 1
    master.write(Write(0x10, 0x11223344, 0xF))
    await ClockCycles(dut.src_clk, 100)
    assert not slave.started
    slave.hold = 0
    await RisingEdge(dut.dst_clk)
    await RisingEdge(dut.dst_clk)
    assert len(slave.started) == 1
    slave.hold = 1  # raised after the issue: it still completes
    await _drain(dut, master, 1, 0)
    assert slave.words == {0x10: 0x11223344}


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def a_write_beat_taken_while_a_read_crosses_leaves_it_alone(dut: Any) -> None:
    master, slave = await _start(dut, 51)
    master.read(0x40)
    await ClockCycles(dut.src_clk, 3)
    master.w.append((0xDEADBEEF, 0xA))  # W first, its address later
    await ClockCycles(dut.src_clk, 10)
    master.aw.append((0x44,))
    await _drain(dut, master, 1, 1)
    assert slave.reads == [0x40] and slave.writes == [Write(0x44, 0xDEADBEEF, 0xA)]


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def latency_stays_within_the_header(dut: Any) -> None:
    master, slave = await _start(dut, 41, quick=True)
    src_ps = int(cocotb.plusargs["src_ps"])
    dst_ps = int(cocotb.plusargs["dst_ps"])
    rng = random.Random(42)
    for i in range(100):
        master.log.clear()
        write = i % 2 == 0
        if write:
            master.write(Write(4, i, 0xF))
        else:
            master.read(4)
        await _drain(dut, master, i // 2 + 1, (i + 1) // 2)
        times = dict(master.log)
        handshake = times["aw" if write else "ar"]
        response = times["b" if write else "r"]
        issued, answered = slave.started[-1], slave.answered[-1]
        # Times are the edges that start a cycle: the command leaves at the second one after the
        # handshake's, and "3 to 4 edges" later the valid shows.
        sent = handshake + 2 * src_ps
        assert 2 * dst_ps < issued - sent <= 4 * dst_ps
        assert 3 * src_ps < response - answered <= 5 * src_ps
        assert response - handshake <= 7 * src_ps + (4 + ANSWER_CYCLES + 1) * dst_ps
        await ClockCycles(dut.src_clk, rng.randrange(1, 8))


async def _stays_alive(dut: Any) -> None:
    while True:
        await RisingEdge(dut.src_clk)
        await ReadOnly()
        assert _sig(dut, "dst_alive"), "a running dst_clk was taken for stopped"


async def _stop_and_detect(dut: Any, slave: Slave) -> None:
    slave.clock.stop()
    await ClockCycles(dut.src_clk, DEAD_CYCLES + 4)
    assert not _sig(dut, "dst_alive")


async def _recover(dut: Any, slave: Slave) -> None:
    """Restart dst_clk and leave time for an abandoned crossing to come back."""
    slave.clock.start()
    await ClockCycles(dut.dst_clk, 30)
    await ClockCycles(dut.src_clk, 10)
    assert _sig(dut, "dst_alive") and not _sig(dut, "cdc_i.src_busy")


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def a_stopped_clock_refuses_without_issuing(dut: Any) -> None:
    master, slave = await _start(dut, 61)
    src_ps = int(cocotb.plusargs["src_ps"])
    master.write(Write(0x20, 0x55AA55AA, 0xF))
    master.read(0x20)
    await _drain(dut, master, 1, 1)
    await _stop_and_detect(dut, slave)
    for i in range(4):
        master.log.clear()
        master.write(Write(0x20, i, 0xF))
        await _drain(dut, master, 2 + i, 1 + i)
        master.read(0x20)
        await _drain(dut, master, 2 + i, 2 + i)
        times = dict(master.log)
        assert times["b"] - times["aw"] == 2 * src_ps
        assert times["r"] - times["ar"] == 2 * src_ps
    assert master.bresps[1:] == [SLVERR] * 4
    assert master.rdatas[1:] == [REFUSED] * 4
    await _recover(dut, slave)
    master.read(0x20)
    await _drain(dut, master, 5, 6)
    assert master.rdatas[-1] == (0x55AA55AA, OKAY), "no refused write reached the slave"
    assert slave.writes == [Write(0x20, 0x55AA55AA, 0xF)] and slave.reads == [0x20, 0x20]


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def a_clock_dying_under_a_transaction_gets_slverr(dut: Any) -> None:
    master, slave = await _start(dut, 71)
    src_ps = int(cocotb.plusargs["src_ps"])
    slave.mute = True
    master.write(Write(0x30, 0x1111, 0xF))
    while not slave.started:
        await RisingEdge(dut.src_clk)
    slave.clock.stop()
    stopped = get_sim_time("ps")
    await _drain(dut, master, 1, 0)
    assert master.bresps == [SLVERR]
    assert dict(master.log)["b"] - stopped <= (DEAD_CYCLES + 4) * src_ps
    # The clock is back but the slave has not answered: still refusing, and the write across keeps
    # its own fields although a later one has been taken.
    slave.clock.start()
    await ClockCycles(dut.src_clk, 20)
    master.write(Write(0x34, 0x2222, 0xF))
    master.read(0x30)
    await _drain(dut, master, 2, 1)
    assert master.bresps == [SLVERR, SLVERR] and master.rdatas == [REFUSED]
    slave.mute = False
    await ClockCycles(dut.dst_clk, 30)
    await ClockCycles(dut.src_clk, 10)
    assert len(master.bresps) == 2, "the late answer was passed on"
    master.read(0x30)
    await _drain(dut, master, 2, 2)
    assert master.rdatas[-1] == (0x1111, OKAY)
    assert slave.writes == [Write(0x30, 0x1111, 0xF)]


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def a_stop_at_any_point_leaks_nothing_into_later_transactions(dut: Any) -> None:
    master, slave = await _start(dut, 81, quick=True)
    writes = reads = 0
    for i in range(24):
        old, new, addr = 0x1000 + i, 0x2000 + i, 0x100 + 4 * i
        master.write(Write(addr, old, 0xF))
        writes += 1
        await _drain(dut, master, writes, reads)
        assert master.bresps[-1] == OKAY
        read = i % 2 == 0
        if read:
            master.read(addr)
            reads += 1
        else:
            master.write(Write(addr, new, 0xF))
            writes += 1
        await ClockCycles(dut.src_clk, 1 + i // 2)  # from before the handshake to after the answer
        slave.clock.stop()
        await _drain(dut, master, writes, reads)
        if read:
            assert master.rdatas[-1] in (REFUSED, (old, OKAY))
        refused_write = not read and master.bresps[-1] == SLVERR
        await _recover(dut, slave)
        master.read(addr)
        reads += 1
        await _drain(dut, master, writes, reads)
        data, resp = master.rdatas[-1]
        assert resp == OKAY
        allowed = {old} if read else {new}
        if refused_write:
            allowed.add(old)  # never sent
        assert data in allowed
    assert SLVERR in master.bresps and REFUSED in master.rdatas


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def a_much_slower_dst_clock_is_still_alive(dut: Any) -> None:
    master, slave = await _start(dut, 91)
    slave.clock.stop()
    slave.clock = Clock(dut.dst_clk, 24 * int(cocotb.plusargs["src_ps"]), unit="ps")
    slave.clock.start()
    await ClockCycles(dut.dst_clk, 4)
    watch = cocotb.start_soon(_stays_alive(dut))
    master.write(Write(0x50, 5, 0xF))
    master.read(0x50)
    await _drain(dut, master, 1, 1)
    await ClockCycles(dut.dst_clk, 20)
    watch.cancel()
    assert master.bresps == [OKAY] and master.rdatas == [(5, OKAY)]


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def nothing_is_accepted_during_source_reset(dut: Any) -> None:
    master, slave = await _start(dut, 95)
    dut.src_rst.value = dut.dst_rst.value = 1
    await ClockCycles(dut.src_clk, 2)
    master.write(Write(0x60, 6, 0xF))
    master.read(0x60)
    await ClockCycles(dut.src_clk, 50)
    for name in ("awready", "wready", "arready"):
        assert not _sig(dut, f"s_axil_{name}")
    assert not master.log and not slave.started
    dut.src_rst.value = dut.dst_rst.value = 0
    await _drain(dut, master, 1, 1)
    assert master.bresps == [OKAY] and master.rdatas == [(6, OKAY)]


def test_axil_cdc_slow_source() -> None:
    run("axil_cdc", __file__, {"AW": AW}, tag="slow_src", plusargs=["+src_ps=6400", "+dst_ps=4000"])


def test_axil_cdc_fast_source() -> None:
    run("axil_cdc", __file__, {"AW": AW}, tag="fast_src", plusargs=["+src_ps=4000", "+dst_ps=6206"])
