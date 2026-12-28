"""cocotb tests for t2t_emit on t2t_tables and t2t_hdr_regs: every frame equals the one the card
model (MockT2t) sends when it fires the same flow and template slot, under random back-pressure,
from both banks, with swaps and table port traffic around and during the frames. The port takes
beat 0 as it likes, and the next beats only after the MAC has started the frame."""

from __future__ import annotations

import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from sw.hal.mock_t2t import SWAP_ARM, MockT2t
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import HEADER_BYTES, MAX_FRAME, ROW_WORDS, CamEntry, Table, word
from tb.runner import run

LENGTHS = (HEADER_BYTES + 1, MAX_FRAME)  # the shortest and longest order frame


def offset(name: str) -> int:
    return BLOCK.register(name).address(0)


class Bench:
    """The DUT's tables beside the model's: every row written goes to both."""

    def __init__(self, dut: Any, seed: int) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.flows = int(dut.F.value)
        self.slots = int(dut.SLOTS.value)
        self.now = 0
        self.sent: list[tuple[int, bytes]] = []
        self.model = MockT2t(
            self.flows,
            owned=lambda flow: True,
            send=self._send,
            now=lambda: self.now,
            link=lambda: [True, True],
        )
        for name, value in (("bucket_period", 0), ("poison_period", 0), ("ctrl", 2)):
            self.model.write32(offset(name), value)

    def _send(self, flow: int, frame: bytes, poison: bool) -> tuple[bool, int]:
        self.sent.append((flow, frame))
        return poison, 0

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6.2, unit="ns").start()
        for name in ("tbl_addr_word", "tbl_addr_row", "tbl_addr_table", "tbl_addr_from_active"):
            getattr(dut, name).value = 0
        for name in ("tbl_addr_wr", "tbl_wdata", "tbl_wdata_wr", "bank_wr"):
            getattr(dut, name).value = 0
        for name in (
            "go", "go_flow", "go_slot", "go_len", "poison", "hot_tx_tready", "hot_tx_started",
        ):  # fmt: skip
            getattr(dut, name).value = 0
        dut.rst.value = 1
        await ClockCycles(dut.clk, 3)
        await FallingEdge(dut.clk)
        dut.rst.value = 0
        await self.tables_idle()

    async def tables_idle(self, limit: int = 200) -> None:
        for _ in range(limit):
            await ReadOnly()
            done = not int(self.dut.tbl_busy.value)
            await FallingEdge(self.dut.clk)
            if done:
                return
        raise AssertionError("the table port stayed busy")

    async def strobe(self, name: str) -> None:
        getattr(self.dut, name).value = 1
        await FallingEdge(self.dut.clk)
        getattr(self.dut, name).value = 0

    async def address(self, table: Table, row: int, at: int = 0, from_active: int = 0) -> None:
        dut = self.dut
        dut.tbl_addr_table.value, dut.tbl_addr_row.value = int(table), row
        dut.tbl_addr_word.value, dut.tbl_addr_from_active.value = at, from_active
        fields = dict(table=table, row=row, word=at, autoinc=1, from_active=from_active)
        self.model.write32(offset("tbl_addr"), word("tbl_addr", **fields))
        await self.strobe("tbl_addr_wr")

    async def write_row(self, table: Table, row: int, words: list[int]) -> None:
        assert len(words) == ROW_WORDS[table]
        await self.address(table, row)
        await self.tables_idle()
        for value in words:
            self.dut.tbl_wdata.value = value
            self.model.write32(offset("tbl_wdata"), value)
            await self.strobe("tbl_wdata_wr")
            await self.tables_idle()

    async def load(self, slots: list[int], lengths: list[int]) -> None:
        """A new image in the shadow bank: header rows of these lengths and templates in slots."""
        for flow, length in enumerate(lengths):
            head = [self.rng.getrandbits(32) for _ in range(12)]
            await self.write_row(Table.HEADERS, flow, [*head, length])
        for slot in slots:
            template = [self.rng.getrandbits(32) for _ in range(ROW_WORDS[Table.TEMPLATES])]
            await self.write_row(Table.TEMPLATES, slot, template)

    def ask_swap(self) -> None:
        self.dut.bank_wr.value = 1

    async def swap(self) -> None:
        self.ask_swap()
        self.model.write32(offset("bank"), word("bank", swap=1))
        await FallingEdge(self.dut.clk)
        self.dut.bank_wr.value = 0
        await self.tables_idle()
        assert int(self.dut.active.value) == self.model.active

    def model_frame(self, flow: int, slot: int) -> bytes:
        """The frame the model's own fire path sends for this flow and slot."""
        self.model.banks[self.model.active][Table.CAM][0] = CamEntry(1, flow, slot).words()
        self.model.credits[0] = 255  # the last frame's commit takes one only now
        self.now += 1000  # the frame before it has left
        self.sent.clear()
        self.model.fire(0)
        [(sent_flow, frame)] = self.sent
        assert sent_flow == flow
        return frame

    def length(self, flow: int) -> int:
        return int(self.dut.hdr_len.value) >> 32 * flow & 0xFFFFFFFF

    async def frame(
        self,
        flow: int,
        slot: int,
        ready: float = 1.0,
        during: dict[int, Any] | None = None,
        start_after: int = 0,
        poison: Callable[[int], bool] = lambda cycle: False,
    ) -> bytes:
        """Fire and take the frame, tready high with probability `ready`; `during` maps a beat to
        a coroutine function to run once that beat has been taken. hot_tx_started pulses
        `start_after` cycles after go's cycle. `poison` is the level in each cycle from go's on.
        Checks every cycle's signals, from go's on."""
        dut, rng = self.dut, self.rng
        length = self.length(flow)
        beats = (length + 7) // 8
        dut.go.value, dut.go_flow.value, dut.go_slot.value = 1, flow, slot
        dut.go_len.value = length
        reads: list[int] = []  # the template words read, as {slot, beat} addresses
        data = b""
        taken = cycles = 0
        tasks = []
        stalled: tuple[int, int] | None = None  # the beat shown while tready was low
        while taken < beats or cycles <= start_after:
            stall = rng.random() >= ready or (taken == 0 and ready < 1 and rng.random() < 0.3)
            # the MAC takes no beat past line_mux's register before it has started the frame
            stall = stall or (taken > 0 and cycles < start_after) or taken == beats
            dut.hot_tx_tready.value = int(not stall)
            dut.hot_tx_started.value = int(cycles == start_after)
            level = poison(cycles)
            dut.poison.value = int(level)
            await ReadOnly()
            assert cycles < 2000, "the frame did not end"
            # tstart from go's cycle until the MAC has started
            assert int(dut.hot_tx_tstart.value) == (cycles <= start_after), f"cycle {cycles}"
            cycles += 1
            if int(dut.tpl_rd_en.value):
                reads.append(int(dut.tpl_rd_addr.value))
            if taken == beats:
                assert not int(dut.hot_tx_tvalid.value)
                await FallingEdge(dut.clk)
                continue
            # beat 0 in go's cycle, and no gap from there on
            assert int(dut.hot_tx_tvalid.value), f"no beat {taken}"
            assert int(dut.busy.value) and not int(dut.idle.value)
            assert int(dut.hot_tx_flow.value) == flow
            assert int(dut.hot_tx_ctr.value) == 1 and int(dut.hot_tx_stamp.value) == 1
            last = taken == beats - 1
            # the level in this cycle, on the last beat only
            assert int(dut.hot_tx_tuser.value) == (level and last), f"cycle {cycles - 1}"
            assert int(dut.hot_tx_tlast.value) == last, f"tlast on beat {taken} of {beats}"
            keep = length - 8 * taken if last else 8
            assert int(dut.hot_tx_tkeep.value) == (1 << keep) - 1
            shown = (int(dut.hot_tx_tdata.value), int(dut.hot_tx_tkeep.value))
            assert stalled is None or shown == stalled, f"beat {taken} changed while stalled"
            stalled = shown if stall else None
            if not stall:
                data += int(dut.hot_tx_tdata.value).to_bytes(8, "little")[:keep]
                if during and taken in during:
                    tasks.append(cocotb.start_soon(self._later(during[taken])))
                taken += 1
            await FallingEdge(dut.clk)
            dut.go.value = 0
        if ready == 1.0 and start_after == 0:
            assert cycles == beats
        # The template is read once a beat, inside the slot and the frame's length.
        assert reads == [slot << 5 | k for k in range(beats - 6)], f"reads {reads}"
        dut.hot_tx_tready.value = dut.hot_tx_started.value = 0
        await ReadOnly()
        assert not int(dut.hot_tx_tvalid.value) and not int(dut.hot_tx_tstart.value)
        assert not int(dut.busy.value) and int(dut.idle.value)
        await FallingEdge(dut.clk)
        for task in tasks:
            await task
        return data

    async def _later(self, action: Any) -> None:
        await FallingEdge(self.dut.clk)
        await action()

    async def check(self, flow: int, slot: int, ready: float = 1.0, start_after: int = 0) -> None:
        want = self.model_frame(flow, slot)
        got = await self.frame(flow, slot, ready, start_after=start_after)
        assert got == want, f"flow {flow} slot {slot} len {len(want)}: {got.hex()} {want.hex()}"


def some_slots(bench: Bench) -> list[int]:
    return sorted({0, 1, bench.slots - 1, bench.rng.randrange(bench.slots)})


def some_lengths(bench: Bench) -> list[int]:
    """One length per flow, the two ends of the range among them."""
    lengths = [bench.rng.randint(*LENGTHS) for _ in range(bench.flows)]
    for at, length in zip(bench.rng.sample(range(bench.flows), 2), LENGTHS, strict=True):
        lengths[at] = length
    return lengths


@cocotb.test()
async def every_length_streams_back_to_back(dut: Any) -> None:
    bench = Bench(dut, 1)
    await bench.start()
    slot = bench.slots - 1
    await bench.load([slot], [LENGTHS[0]] * bench.flows)
    await bench.swap()
    for length in range(LENGTHS[0], LENGTHS[1] + 1):
        flow = length % bench.flows
        # a row's length alone, in both banks: the image around it stays
        for _ in range(2):
            await bench.address(Table.HEADERS, flow, 12)
            await bench.tables_idle()
            dut.tbl_wdata.value = length
            bench.model.write32(offset("tbl_wdata"), length)
            await bench.strobe("tbl_wdata_wr")
            await bench.tables_idle()
            await bench.swap()
        await bench.check(flow, slot)


@cocotb.test()
async def random_frames_under_back_pressure_from_both_banks(dut: Any) -> None:
    bench = Bench(dut, 2)
    await bench.start()
    banks = set()
    slots = some_slots(bench)
    for _ in range(2):  # both banks hold an image before the random fires
        await bench.load(slots, some_lengths(bench))
        await bench.swap()
    for image in range(6):
        await bench.load(slots, some_lengths(bench))
        await bench.swap()
        banks.add(int(dut.active.value))
        for _ in range(60):
            ready = bench.rng.choice((1.0, 0.9, 0.5, 0.15))
            await bench.check(bench.rng.randrange(bench.flows), bench.rng.choice(slots), ready)
        dut._log.info("image %d done", image)
    assert banks == {0, 1}


@cocotb.test()
async def a_swap_on_registered_go_keeps_the_decisions_bank(dut: Any) -> None:
    """The last decision of a feed frame can put go on the first free swap edge."""
    bench = Bench(dut, 5)
    await bench.start()
    await bench.load([0], [MAX_FRAME] * bench.flows)
    await bench.swap()
    await bench.load([0], [MAX_FRAME] * bench.flows)
    old = bench.model_frame(0, 0)
    bench.ask_swap()
    await FallingEdge(dut.clk)
    dut.bank_wr.value = 0
    await ClockCycles(dut.clk, SWAP_ARM - 1, rising=False)
    assert int(dut.swap_now.value)
    assert await bench.frame(0, 0, 1.0) == old
    bench.model.write32(offset("bank"), word("bank", swap=1))
    assert int(dut.active.value) == bench.model.active
    assert await bench.frame(0, 0, 1.0) == bench.model_frame(0, 0) != old


@cocotb.test()
async def a_swap_during_an_order_preserves_its_header_and_template(dut: Any) -> None:
    bench = Bench(dut, 3)
    await bench.start()
    for _ in range(2):
        await bench.load([0], [MAX_FRAME] * bench.flows)
        await bench.swap()
    for at in (0, 3, 6, 20, 28):
        await bench.load([0], [MAX_FRAME] * bench.flows)
        want = bench.model_frame(0, 0)
        before = int(dut.active.value)

        async def ask(old: int = before, beat: int = at) -> None:
            bench.ask_swap()
            await FallingEdge(dut.clk)
            dut.bank_wr.value = 0
            await ClockCycles(dut.clk, 7, rising=False)
            assert int(dut.active.value) != old
            if beat == 0:
                assert int(dut.busy.value)

        assert await bench.frame(0, 0, 0.5, during={at: ask}, start_after=16) == want
        bench.model.write32(offset("bank"), word("bank", swap=1))
        await bench.tables_idle()
        assert int(dut.active.value) == bench.model.active != before
        await bench.check(0, 0)


@cocotb.test()
async def a_host_read_of_the_live_templates_never_delays_a_beat(dut: Any) -> None:
    bench = Bench(dut, 4)
    await bench.start()
    await bench.load([0, 1], [MAX_FRAME] * bench.flows)
    await bench.swap()
    for at in range(12):
        want = bench.model_frame(0, 0)

        async def read(row_word: int = at) -> None:
            await bench.address(Table.TEMPLATES, 1, row_word, from_active=1)

        ready = 1.0 if at % 2 else 0.6
        assert await bench.frame(0, 0, ready, during={at: read}) == want
        await bench.tables_idle()
        assert int(dut.tbl_rdata.value) == bench.model.read32(offset("tbl_rdata"))


@cocotb.test()
async def a_go_while_busy_is_ignored(dut: Any) -> None:
    bench = Bench(dut, 5)
    await bench.start()
    await bench.load([0, 1], [LENGTHS[0], MAX_FRAME] + [100] * (bench.flows - 2))
    await bench.swap()
    for at in (0, 7, 28, 29):  # 29 is the last beat
        want = bench.model_frame(1, 0)

        async def go_again() -> None:
            dut.go.value, dut.go_flow.value, dut.go_slot.value = 1, 0, 1
            dut.go_len.value = LENGTHS[0]
            await FallingEdge(dut.clk)
            dut.go.value = 0

        if at < 29:
            assert await bench.frame(1, 0, during={at: go_again}) == want
        else:
            # held over the last beat's cycle, so it cannot start a frame after it
            async def go_on_last() -> None:
                dut.go.value = 1
                dut.go_flow.value, dut.go_slot.value, dut.go_len.value = 0, 1, LENGTHS[0]
                await ReadOnly()
                assert int(dut.hot_tx_tlast.value)
                await FallingEdge(dut.clk)
                dut.go.value = 0

            assert await bench.frame(1, 0, during={at - 1: go_on_last}) == want
        assert not int(dut.hot_tx_tvalid.value)
        await bench.check(0, 1)


@cocotb.test()
async def poison_is_tuser_on_the_last_beat_only(dut: Any) -> None:
    bench = Bench(dut, 6)
    await bench.start()
    await bench.load([0], [MAX_FRAME] * bench.flows)
    await bench.swap()
    levels: list[Callable[[int], bool]] = [
        lambda cycle: True,  # held from go: beats before the last carry none
        lambda cycle: cycle >= 9,  # rises in mid-frame and holds
        lambda cycle: cycle < 9,  # gone before the last beat
        lambda cycle: bench.rng.random() < 0.5,
    ]
    for level in levels:
        for ready in (1.0, 0.4):
            want = bench.model_frame(0, 0)
            assert await bench.frame(0, 0, ready, poison=level) == want
            assert not int(dut.hot_tx_tuser.value), "nothing once the frame is gone"


@pytest.mark.parametrize(("flows", "slots"), [(2, 4), (16, 64)])
def test_t2t_emit(flows: int, slots: int) -> None:
    run(
        "t2t_emit_tables",
        __file__,
        parameters={"F": flows, "SLOTS": slots},
        extra_sources=[Path(__file__).with_name("t2t_emit_tables.sv")],
    )


@cocotb.test()
async def a_late_start_holds_tstart_and_leaves_no_gap(dut: Any) -> None:
    bench = Bench(dut, 3)
    await bench.start()
    slots = some_slots(bench)
    for _ in range(2):
        await bench.load(slots, some_lengths(bench))
        await bench.swap()
    for start_after in range(41):
        for ready in (1.0, 0.5, 0.05):
            flow = bench.rng.randrange(bench.flows)
            await bench.check(flow, bench.rng.choice(slots), ready, start_after)
