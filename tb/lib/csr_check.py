"""Generic cocotb check of a generated register block (`<block>_csr`) through AXI-Lite.

`check_block` walks every register copy of a `Block` and checks, against the field ports:
- reset values (constants, including parameter defaults, and rw resets);
- rw fields: random write and read back, byte strobes, and the value on the output port;
- ro fields: random values on the input port read back;
- w1c fields: `_set` pulses make bits sticky, writing 1 clears exactly those bits;
- wo fields: one write gives one `<register>_wr` pulse with the written value (only the strobed
  bytes change), and reads 0;
- unmapped addresses answer SLVERR on read and write.
"""

from __future__ import annotations

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge
from cocotbext.axi import AxiLiteBus, AxiLiteMaster

from sw.hal.csr import WORD_BYTES, Access, Block, Field, Register
from tools.csrgen.naming import has_strobe, set_port, strobe_port, value_port

OKAY = 0
SLVERR = 2


class _Ports:
    """Packed-array aware access to a block's field ports."""

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.driven: dict[str, int] = {}

    def get(self, port: str, reg: Register, index: int, width: int) -> int:
        value = int(getattr(self.dut, port).value)
        return (value >> (index * width)) & ((1 << width) - 1)

    def drive(self, port: str, reg: Register, index: int, width: int, value: int) -> None:
        whole = self.driven.get(port, 0)
        shift = index * width
        whole = (whole & ~(((1 << width) - 1) << shift)) | (value << shift)
        self.driven[port] = whole
        getattr(self.dut, port).value = whole


class _Checker:
    def __init__(self, dut: Any, block: Block, rng: random.Random) -> None:
        self.dut = dut
        self.block = block
        self.rng = rng
        self.ports = _Ports(dut)
        self.master = AxiLiteMaster(AxiLiteBus.from_prefix(dut, "s_axil"), dut.clk, dut.rst)

    async def read(self, address: int) -> tuple[int, int]:
        resp = await self.master.read(address, WORD_BYTES)
        return int.from_bytes(resp.data, "little"), resp.resp

    async def write(self, address: int, value: int, strobe: int = 0xF) -> int:
        """Write the bytes of `value` selected by `strobe` (one contiguous run of byte lanes)."""
        offset = (strobe & -strobe).bit_length() - 1
        length = strobe.bit_length() - offset
        assert strobe == ((1 << length) - 1) << offset, f"strobe {strobe:#x} is not contiguous"
        data = value.to_bytes(WORD_BYTES, "little")[offset : offset + length]
        resp = await self.master.write(address + offset, data)
        return int(resp.resp)

    def expected_word(self, reg: Register, index: int) -> int:
        """What a read returns now: rw ports, ro/w1c ports, constants; wo reads 0."""
        word = 0
        for f in reg.fields:
            if f.access is Access.CONST:
                value = f.reset
            elif f.access is Access.WO:
                continue
            else:
                value = self.ports.get(value_port(reg, f), reg, index, f.width)
            word = f.put(word, value)
        return word

    async def check_read(self, reg: Register, index: int) -> int:
        word, resp = await self.read(reg.address(index))
        assert resp == OKAY, f"{reg.name}[{index}] read answered {resp}"
        expected = self.expected_word(reg, index)
        assert word == expected, (
            f"{reg.name}[{index}]: read {word:#010x}, expected {expected:#010x}"
        )
        return word

    async def reset_values(self) -> None:
        for reg in self.block.registers:
            for i in range(reg.count):
                word = await self.check_read(reg, i)
                for f in reg.fields:
                    if f.access in (Access.RW, Access.CONST):
                        assert f.get(word) == f.reset, f"{reg.name}.{f.name} reset value"
                    if f.access is Access.W1C:
                        assert f.get(word) == 0, f"{reg.name}.{f.name} is clear after reset"

    async def rw_fields(self, reg: Register, index: int) -> None:
        rw = [f for f in reg.fields if f.access is Access.RW]
        if not rw:
            return
        first = self.rng.randrange(WORD_BYTES)
        last = self.rng.randrange(first, WORD_BYTES)
        for strobe in (0xF, (1 << (last + 1)) - (1 << first)):
            before = {f.name: self.ports.get(value_port(reg, f), reg, index, f.width) for f in rw}
            value = self.rng.getrandbits(32)
            mask = sum(0xFF << 8 * b for b in range(4) if strobe >> b & 1)
            assert await self.write(reg.address(index), value, strobe) == OKAY
            for f in rw:
                old = f.put(0, before[f.name])
                want = f.get((old & ~mask) | (value & mask))
                got = self.ports.get(value_port(reg, f), reg, index, f.width)
                assert got == want, f"{reg.name}[{index}].{f.name} = {got:#x}, want {want:#x}"
            await self.check_read(reg, index)

    async def ro_fields(self, reg: Register, index: int) -> None:
        ro = [f for f in reg.fields if f.access is Access.RO]
        if not ro:
            return
        for _ in range(2):
            for f in ro:
                value = self.rng.getrandbits(f.width)
                self.ports.drive(value_port(reg, f), reg, index, f.width, value)
            await self.check_read(reg, index)

    async def w1c_fields(self, reg: Register, index: int) -> None:
        w1c = [f for f in reg.fields if f.access is Access.W1C]
        if not w1c:
            return
        for f in w1c:
            bits = self.rng.getrandbits(f.width) | 1
            await FallingEdge(self.dut.clk)
            self.ports.drive(set_port(reg, f), reg, index, f.width, bits)
            await FallingEdge(self.dut.clk)
            self.ports.drive(set_port(reg, f), reg, index, f.width, 0)
            await RisingEdge(self.dut.clk)
            got = self.ports.get(value_port(reg, f), reg, index, f.width)
            assert got == bits, f"{reg.name}[{index}].{f.name} sticky {got:#x}, want {bits:#x}"
            await self.check_read(reg, index)
            clear = bits & self.rng.getrandbits(f.width) | (bits & -bits)
            assert await self.write(reg.address(index), f.put(0, clear)) == OKAY
            await ClockCycles(self.dut.clk, 2)
            got = self.ports.get(value_port(reg, f), reg, index, f.width)
            assert got == bits & ~clear, f"{reg.name}[{index}].{f.name} after clearing {clear:#x}"
            await self.check_read(reg, index)
            assert await self.write(reg.address(index), f.put(0, bits)) == OKAY
            await ClockCycles(self.dut.clk, 2)

    async def wo_fields(self, reg: Register, index: int) -> None:
        # The strobe's fields: the wo ones, and the rw ones of a register marked strobe, whose
        # new value must be there in the strobe's cycle.
        wo = [f for f in reg.fields
              if f.access is Access.WO or (reg.strobe and f.access is Access.RW)]  # fmt: skip
        if not has_strobe(reg):
            return
        pulses: list[dict[str, int]] = []

        async def watch() -> None:
            while True:
                await FallingEdge(self.dut.clk)
                if self.ports.get(strobe_port(reg), reg, index, 1):
                    pulses.append(
                        {
                            f.name: self.ports.get(value_port(reg, f), reg, index, f.width)
                            for f in wo
                        }
                    )

        watcher = cocotb.start_soon(watch())
        value = self.rng.getrandbits(32)
        assert await self.write(reg.address(index), value) == OKAY
        await ClockCycles(self.dut.clk, 4)
        assert pulses == [{f.name: f.get(value) for f in wo}], f"{reg.name}[{index}] strobe"
        # A partial write changes only the strobed bytes, and still pulses the strobe.
        first = self.rng.randrange(WORD_BYTES)
        strobe = (1 << self.rng.randrange(first + 1, WORD_BYTES + 1)) - (1 << first)
        mask = sum(0xFF << 8 * b for b in range(WORD_BYTES) if strobe >> b & 1)
        update = self.rng.getrandbits(32)
        assert await self.write(reg.address(index), update, strobe) == OKAY
        await ClockCycles(self.dut.clk, 4)
        watcher.cancel()
        merged = (value & ~mask) | (update & mask)
        assert pulses[1:] == [{f.name: f.get(merged) for f in wo}], (
            f"{reg.name}[{index}] write with strobe {strobe:#x}"
        )
        await self.check_read(reg, index)

    async def unmapped(self) -> None:
        used = {r.address(i) for r in self.block.registers for i in range(r.count)}
        free = [a for a in range(0, 1 << self.block.address_bits, WORD_BYTES) if a not in used]
        for address in self.rng.sample(free, min(4, len(free))):
            _, resp = await self.read(address)
            assert resp == SLVERR, f"read of unmapped {address:#x} answered {resp}"
            assert await self.write(address, 0xFFFFFFFF) == SLVERR, f"write of {address:#x}"


def _fields(block: Block, access: Access) -> list[tuple[Register, Field]]:
    return [(r, f) for r in block.registers for f in r.fields if f.access is access]


async def check_block(dut: Any, block: Block, seed: int = 1) -> None:
    """Run every check on the `<block>_csr` instance `dut`, with parameters at their defaults."""
    Clock(dut.clk, 10, unit="ns").start()
    checker = _Checker(dut, block, random.Random(seed))
    for reg, f in _fields(block, Access.RO):
        for i in range(reg.count):
            checker.ports.drive(value_port(reg, f), reg, i, f.width, 0)
    for reg, f in _fields(block, Access.W1C):
        for i in range(reg.count):
            checker.ports.drive(set_port(reg, f), reg, i, f.width, 0)
    dut.rst.value = 1
    await ClockCycles(dut.clk, 3)
    dut.rst.value = 0
    await ClockCycles(dut.clk, 2)
    await checker.reset_values()
    for reg in block.registers:
        for i in range(reg.count):
            await checker.rw_fields(reg, i)
            await checker.ro_fields(reg, i)
            await checker.w1c_fields(reg, i)
            await checker.wo_fields(reg, i)
    await checker.unmapped()
