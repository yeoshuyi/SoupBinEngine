"""cocotb tests for t2t_tables: random table port traffic against the card model (MockT2t),
driven through its own registers; the swap's wait for swap_ok; the busy cycles the header
states; and the hot side's reads of the live bank."""

from __future__ import annotations

import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from sw.hal.mock_t2t import MockT2t
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import ROW_WORDS, Table, word
from tb.l3_infra.test_cam_entry import chunks
from tb.runner import run

STROBES = ("tbl_addr_wr", "tbl_wdata_wr", "tbl_rdata_rd", "bank_wr")
# The banks keep their contents through rst, so each simulation's tests share the model's banks too.
kept_banks: list[Any] = []


def offset(name: str) -> int:
    return BLOCK.register(name).address(0)


class Port:
    """The DUT's table port beside the model's: every access goes to both."""

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.flows = int(dut.F.value)
        self.model = MockT2t(
            self.flows,
            owned=lambda flow: False,
            send=lambda flow, frame, poison: (False, 0),
            now=lambda: 0,
            link=lambda: [True, True],
        )
        if kept_banks:
            self.model.banks = kept_banks[0]
        kept_banks[:] = [self.model.banks]
        self.range_error = False  # the register block's sticky flag
        self.log_reads = 0
        rng = random.Random(9)
        self.model.log = [[rng.getrandbits(32) for _ in range(16)] for _ in self.model.log]

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6.2, unit="ns").start()
        for name in (*STROBES, "bank_swap", "swap_ok", "in_valid", "in_first", "in_last"):
            getattr(dut, name).value = 0
        for name in ("tbl_addr_word", "tbl_addr_row", "tbl_addr_table", "tbl_addr_autoinc"):
            getattr(dut, name).value = 0
        for name in ("tbl_addr_from_active", "tbl_wdata", "in_mask", "in_word", "take"):
            getattr(dut, name).value = 0
        for name in ("tpl_rd_en", "tpl_rd_addr", "hdr_sel"):
            getattr(dut, name).value = 0
        dut.log_rd_data.value = 0
        dut.emit_shadow.value = 0
        dut.swap_ok.value = 1
        dut.rst.value = 1
        await ClockCycles(dut.clk, 3)
        await FallingEdge(dut.clk)
        dut.rst.value = 0
        cocotb.start_soon(self._log_ram())
        cocotb.start_soon(self._sticky_flag())
        assert await self.idle() == 2

    async def _log_ram(self) -> None:
        """The log RAM's stub: the model's records, one cycle after log_rd_en."""
        dut = self.dut
        while True:
            await FallingEdge(dut.clk)
            await ReadOnly()
            if not int(dut.log_rd_en.value):
                continue
            row, at = int(dut.log_rd_row.value), int(dut.log_rd_word.value)
            await FallingEdge(dut.clk)
            dut.log_rd_data.value = self.model.log[row][at]
            self.log_reads += 1

    async def _sticky_flag(self) -> None:
        while True:
            await FallingEdge(self.dut.clk)
            await ReadOnly()
            if int(self.dut.range_error_set.value):
                self.range_error = True

    async def idle(self, limit: int = 100) -> int:
        """Cycles busy stays high from here; returns at a falling edge with it low."""
        cycles = 0
        await ReadOnly()
        while int(self.dut.busy.value):
            cycles += 1
            assert cycles <= limit, "busy did not fall"
            await FallingEdge(self.dut.clk)
            await ReadOnly()
        await FallingEdge(self.dut.clk)
        return cycles

    async def strobe(self, name: str) -> None:
        getattr(self.dut, name).value = 1
        await ReadOnly()
        if name != "tbl_rdata_rd":
            assert int(self.dut.busy.value), "busy from the strobe's cycle"
        await FallingEdge(self.dut.clk)
        getattr(self.dut, name).value = 0

    async def start_command(self, name: str) -> int:
        """Strobe it and wait; the cycles busy was high, the strobe's included."""
        await self.strobe(name)
        return 1 + await self.idle()

    async def address(
        self, table: int, row: int, at: int, autoinc: int = 0, from_active: int = 0
    ) -> int:
        fields = dict(table=table, row=row, word=at, autoinc=autoinc, from_active=from_active)
        for field, v in fields.items():
            getattr(self.dut, f"tbl_addr_{field}").value = v
        self.model.write32(offset("tbl_addr"), word("tbl_addr", **fields))
        return await self.start_command("tbl_addr_wr")

    async def write(self, value: int) -> int:
        self.dut.tbl_wdata.value = value
        self.model.write32(offset("tbl_wdata"), value)
        return await self.start_command("tbl_wdata_wr")

    async def read(self) -> int:
        want = self.model.read32(offset("tbl_rdata"))
        cursor = self.cursor()
        got = int(self.dut.tbl_rdata.value)
        await self.strobe("tbl_rdata_rd")
        assert got == want, f"cursor {cursor:#x}: {got:#x}, the model has {want:#x}"
        return got

    def ask_swap(self) -> None:
        self.dut.bank_swap.value = 1
        self.model.write32(offset("bank"), word("bank", swap=1))

    async def swap(self) -> int:
        self.ask_swap()
        return await self.start_command("bank_wr")

    def clear(self) -> None:
        self.range_error = False
        self.model.write32(offset("tbl_status"), 1)

    def cursor(self) -> int:
        fields = ("word", "row", "table", "autoinc", "from_active")
        values = {f: int(getattr(self.dut, f"tbl_cursor_{f}").value) for f in fields}
        return word("tbl_addr", **values)

    def check(self) -> None:
        assert self.cursor() == self.model.read32(offset("tbl_cursor"))
        assert int(self.dut.active.value) == self.model.active
        assert self.range_error == bool(self.model.read32(offset("tbl_status")))

    def rows(self, table: int) -> int:
        return {0: 64, 1: 64, 2: 64, 3: self.flows, 4: 128}.get(table, 64)


def words_of(table: int) -> int:
    return ROW_WORDS[Table(table)] if table <= Table.LOG else 2


def any_address(port: Port, rng: random.Random) -> tuple[int, int, int]:
    """A table, row and word, often few enough to meet again, sometimes just outside."""
    table = rng.choices(range(8), (6, 6, 6, 6, 3, 1, 1, 1))[0]
    rows, words = port.rows(table), words_of(table)
    row = rng.choice((0, 1, rows - 1, rows - 1, rows, rng.randrange(1024)))
    at = rng.choice((0, 1, words - 2, words - 1, rng.randrange(words), words, rng.randrange(256)))
    return table, row, at


@cocotb.test()
async def random_traffic_reads_as_the_model(dut: Any) -> None:
    port = Port(dut)
    await port.start()
    rng = random.Random(1)
    for _ in range(4000):
        op = rng.choices(("address", "write", "read", "swap", "clear"), (30, 35, 30, 3, 2))[0]
        if op == "address":
            table, row, at = any_address(port, rng)
            await port.address(table, row, at, rng.randrange(2), rng.randrange(2))
        elif op == "write":
            await port.write(rng.getrandbits(32))
        elif op == "read":
            await port.read()
        elif op == "swap":
            await port.swap()
        else:
            port.clear()
        port.check()
    assert port.log_reads


@cocotb.test()
async def every_word_of_both_banks_reads_as_the_model(dut: Any) -> None:
    port = Port(dut)
    await port.start()
    rng = random.Random(2)
    tables = (Table.CAM, Table.RULES, Table.TEMPLATES, Table.HEADERS)
    for _ in range(2):
        for table in tables:
            for row in (0, port.rows(table) - 1):
                await port.address(table, row, 0, autoinc=1)
                for _ in range(words_of(table) + 1):  # one past the row's end
                    await port.write(rng.getrandbits(32))
        await port.swap()
    port.check()
    for table in tables:
        for row in (0, port.rows(table) - 1):
            for from_active in (0, 1):
                for at in range(words_of(table)):
                    await port.address(table, row, at, from_active=from_active)
                    await port.read()
    await check_hot_side(port, rng)


async def check_hot_side(port: Port, rng: random.Random) -> None:
    """The live outputs and read ports against the model's active bank."""
    dut, bank = port.dut, port.model.banks[port.model.active]
    cam = bank[Table.CAM]
    for row, (_, control) in enumerate(cam):
        assert int(dut.live_valid.value) >> row & 1 == control >> 31
        assert int(dut.live_flow.value) >> 4 * row & 15 == control >> 8 & 15
        assert int(dut.live_slot.value) >> 6 * row & 63 == control & 63
    for f, header in enumerate(bank[Table.HEADERS]):
        assert int(dut.hdr_len.value) >> 32 * f & 0xFFFFFFFF == header[12]
        assert int(dut.hdr_ok.value) >> f & 1 == (header[12] > 48)
        dut.hdr_sel.value = f
        await FallingEdge(dut.clk)
        assert int(dut.hdr_head.value) == sum(w << 32 * i for i, w in enumerate(header[:12]))
    assert int(dut.rule_masks.value) == masks_of(bank[Table.RULES])
    for row in (0, 63):
        template = bank[Table.TEMPLATES][row]
        for beat in range(24):
            dut.tpl_rd_en.value, dut.tpl_rd_addr.value = 1, row * 32 + beat
            await FallingEdge(dut.clk)
            assert int(dut.tpl_rd_data.value) == template[2 * beat] | template[2 * beat + 1] << 32
    dut.tpl_rd_en.value = 0

    armed = [i for i, e in enumerate(cam) if e[1] >> 31]
    assert armed
    for row in armed:
        dut.take.value = 1 << row
        for mask, value, first, last in chunks(cam[row][0], rng):
            dut.in_valid.value, dut.in_mask.value, dut.in_word.value = 1, mask, value
            dut.in_first.value, dut.in_last.value = int(first), int(last)
            await FallingEdge(dut.clk)
        dut.in_valid.value = dut.in_first.value = dut.in_last.value = 0
        assert int(dut.hit.value) and int(dut.hit_idx.value) == row
        assert int(dut.hit_slot.value) == cam[row][1] & 63
        assert int(dut.rule_row.value) == row_of(bank[Table.RULES][row])  # in the hit's cycle


def row_of(words: list[int]) -> int:
    return sum(w << 32 * i for i, w in enumerate(words))


def masks_of(rules: list[list[int]]) -> int:
    return sum((w[0] & 0x1F | (w[0] >> 8 & 3) << 5) << 7 * i for i, w in enumerate(rules))


@cocotb.test()
async def a_shadow_write_waits_for_the_order_using_that_bank(dut: Any) -> None:
    port = Port(dut)
    await port.start()
    for table in (Table.HEADERS, Table.TEMPLATES):
        await port.address(table, 0, 0)
        await port.write(123)
        dut.emit_shadow.value = 1
        dut.tbl_wdata.value = 456
        await port.strobe("tbl_wdata_wr")
        # The port holds the write even between reads of a stalled order.
        await ClockCycles(dut.clk, 30, rising=False)
        assert int(dut.busy.value)
        dut.tpl_rd_en.value = 1
        await FallingEdge(dut.clk)
        source = dut.hdr_head if table == Table.HEADERS else dut.tpl_rd_data
        assert int(source.value) & 0xFFFFFFFF == 123
        dut.tpl_rd_en.value = dut.emit_shadow.value = 0
        port.model.write32(offset("tbl_wdata"), 456)
        await port.idle()
        assert await port.read() == 456


@cocotb.test()
async def a_swap_waits_for_swap_ok_and_flips_every_table_at_once(dut: Any) -> None:
    port = Port(dut)
    await port.start()
    tables = (Table.CAM, Table.RULES, Table.TEMPLATES, Table.HEADERS)
    for values in ((0x22, 0x00000022), (0x11, 0x80000011)):
        for table in tables:
            for at, value in enumerate(values):
                await port.address(table, 0, at)
                await port.write(value)
            if table is Table.HEADERS:
                await port.address(table, 0, 12)
                await port.write(values[0])
        if values[0] == 0x22:
            await port.swap()
    await port.address(Table.TEMPLATES, 0, 1, from_active=1)

    def live() -> list[int]:
        """Row 0 of every table as the model's active bank has it."""
        bank = port.model.banks[port.model.active]
        rules, template, header = (
            bank[t][0] for t in (Table.RULES, Table.TEMPLATES, Table.HEADERS)
        )
        valid = sum((e[1] >> 31) << row for row, e in enumerate(bank[Table.CAM]))
        pair = template[0] | template[1] << 32
        masks = masks_of(bank[Table.RULES])
        return [valid, row_of(rules), pair, masks, header[12], header[0]]

    async def hot() -> list[int]:
        dut.tpl_rd_en.value = 1
        await FallingEdge(dut.clk)
        signals = (dut.live_valid, dut.rule_row, dut.tpl_rd_data, dut.rule_masks)
        length = int(dut.hdr_len.value) & 0xFFFFFFFF
        head = int(dut.hdr_head.value) & 0xFFFFFFFF
        return [*(int(s.value) for s in signals), length, head]

    dut.tpl_rd_addr.value = dut.hdr_sel.value = 0
    dut.swap_ok.value = 0
    before = live()
    assert await hot() == before
    dut.tpl_rd_en.value = 0
    port.ask_swap()
    after = live()
    assert all(a != b for a, b in zip(after[:4], before[:4], strict=True))
    await port.strobe("bank_wr")
    for _ in range(60):
        await FallingEdge(dut.clk)
        assert int(dut.busy.value) and int(dut.active.value) != port.model.active
    assert await hot() == before
    dut.tpl_rd_en.value = 0
    dut.swap_ok.value = 1
    await FallingEdge(dut.clk)
    dut.swap_ok.value = 0  # one cycle is enough
    assert await hot() == after
    assert int(dut.active.value) == port.model.active
    # the hot path keeps reading, so the fetch from the live templates waits for a gap
    for _ in range(40):
        await FallingEdge(dut.clk)
        assert int(dut.busy.value)
    dut.tpl_rd_en.value = 0
    await port.idle()
    await port.read()
    port.check()


@cocotb.test()
async def busy_lasts_the_stated_cycles(dut: Any) -> None:
    port = Port(dut)
    await port.start()
    short, long = (Table.CAM, Table.RULES, Table.HEADERS), (Table.TEMPLATES,)
    for table in (*short, *long, Table.LOG):
        assert await port.address(table, 0, 0) == (12 if table in long else 3)
    assert await port.address(5, 0, 0) == 2
    assert await port.address(Table.CAM, 64, 0) == 2
    assert await port.write(1) == 1  # dropped
    assert await port.swap() == 12  # the cursor outside
    for table in (*short, *long):
        await port.address(table, 0, 0)
        for at in (0, 1):  # both template RAMs
            await port.address(table, 0, at)
            assert await port.write(1) == (21 if table in long else 3)
        await port.address(table, 0, words_of(table) - 1, autoinc=1)
        assert await port.write(1) == (11 if table in long else 2)
        await port.address(table, 0, 0)
        assert await port.swap() == (22 if table in long else 13)
    await port.address(Table.LOG, 0, 0)
    assert await port.swap() == 13
    port.check()


@pytest.mark.parametrize("flows", [2, 16])
def test_t2t_tables(flows: int) -> None:
    run("t2t_tables", __file__, parameters={"F": flows})
