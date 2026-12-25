"""Control and status register model, and access to a register block over a 32-bit bus.

`Block`, `Register` and `Field` describe a register map. `tools/csrgen` builds them from
`csr/*.yaml` and writes each block out as SystemVerilog and as a Python module in
`sw/hal/regmaps/`. `CsrBlock` reads and writes a block through any `CsrBus`: `sim` (cocotb), `jtag`
(the board, through a Vivado hardware session), `mock_nic` (a model of the card) and later PCIe.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

WORD_BITS = 32
WORD_BYTES = WORD_BITS // 8


class Access(StrEnum):
    """How software and hardware see a field."""

    RW = "rw"  # software reads and writes; hardware reads
    RO = "ro"  # hardware drives; software reads
    W1C = "w1c"  # hardware sets bits (sticky); software reads and writes 1 to clear
    WO = "wo"  # software writes; hardware sees the value and a one-cycle strobe; reads 0
    CONST = "const"  # fixed value (optionally a build parameter); software reads


@dataclass(frozen=True)
class Field:
    """Bits [lsb + width - 1 : lsb] of a register."""

    name: str
    lsb: int
    width: int
    access: Access
    reset: int = 0
    param: bool = False  # CONST only: the value is a module parameter, `reset` its default
    description: str = ""

    @property
    def msb(self) -> int:
        return self.lsb + self.width - 1

    @property
    def mask(self) -> int:
        return ((1 << self.width) - 1) << self.lsb

    def get(self, word: int) -> int:
        """This field's value in a register word."""
        return (word & self.mask) >> self.lsb

    def put(self, word: int, value: int) -> int:
        """`word` with this field set to `value`."""
        if not 0 <= value < 1 << self.width:
            raise ValueError(f"{self.name}: {value:#x} does not fit in {self.width} bits")
        return (word & ~self.mask) | (value << self.lsb)


@dataclass(frozen=True)
class Register:
    """One 32-bit register, or `count` copies of it `stride` bytes apart."""

    name: str
    offset: int
    fields: tuple[Field, ...]
    count: int = 1
    stride: int = 0
    description: str = ""
    strobe: bool = False  # the RTL gets a `<name>_wr` pulse per write, as with wo fields

    def address(self, index: int = 0) -> int:
        """Byte offset of copy `index` within the block."""
        if not 0 <= index < self.count:
            raise IndexError(f"{self.name}[{index}]: the register has {self.count} copies")
        return self.offset + index * self.stride

    def field(self, name: str) -> Field:
        for f in self.fields:
            if f.name == name:
                return f
        raise KeyError(f"{self.name} has no field {name!r}")

    @property
    def reset(self) -> int:
        """Value read back after reset, with read-only fields reading 0."""
        word = 0
        for f in self.fields:
            if f.access in (Access.RW, Access.CONST):
                word = f.put(word, f.reset)
        return word


@dataclass(frozen=True)
class Block:
    """A register block: its registers sit in the first 2**address_bits bytes of its window."""

    name: str
    address_bits: int
    registers: tuple[Register, ...]
    description: str = ""

    def register(self, name: str) -> Register:
        for r in self.registers:
            if r.name == name:
                return r
        raise KeyError(f"block {self.name} has no register {name!r}")


class BusError(RuntimeError):
    """The bus answered an access with an error response, or the transport failed."""


class CsrBus(Protocol):
    """32-bit access at byte addresses, one word or a run of consecutive words.

    A run is transferred in ascending address order, so a wide word written through 32-bit lanes
    lands when its top lane arrives. A transport that can batch (a JTAG session, PCIe DMA) does the
    run in one exchange.
    """

    def read32(self, address: int) -> int: ...

    def write32(self, address: int, value: int) -> None: ...

    def read_words(self, address: int, count: int) -> list[int]: ...

    def write_words(self, address: int, words: Sequence[int]) -> None: ...


class WordBus(ABC):
    """A `CsrBus` that moves a run one word at a time; subclasses give single-word access."""

    @abstractmethod
    def read32(self, address: int) -> int: ...

    @abstractmethod
    def write32(self, address: int, value: int) -> None: ...

    def read_words(self, address: int, count: int) -> list[int]:
        return [self.read32(address + WORD_BYTES * i) for i in range(count)]

    def write_words(self, address: int, words: Sequence[int]) -> None:
        for i, word in enumerate(words):
            self.write32(address + WORD_BYTES * i, word)


class CsrBlock:
    """A register block at byte address `base` on `bus`, accessed by register and field name."""

    def __init__(self, bus: CsrBus, block: Block, base: int = 0) -> None:
        self.bus = bus
        self.block = block
        self.base = base

    def _address(self, register: str, index: int) -> int:
        return self.base + self.block.register(register).address(index)

    def read(self, register: str, index: int = 0) -> int:
        return self.bus.read32(self._address(register, index))

    def write(self, register: str, value: int, index: int = 0) -> None:
        if not 0 <= value < 1 << WORD_BITS:
            raise ValueError(f"{register}: {value:#x} is not a 32-bit value")
        self.bus.write32(self._address(register, index), value)

    def read_field(self, register: str, field: str, index: int = 0) -> int:
        return self.block.register(register).field(field).get(self.read(register, index))

    def update(self, register: str, index: int = 0, **fields: int) -> None:
        """Write the given fields and keep the other read-write fields as they read back.

        Write-1-to-clear and write-only fields that are not given are written as 0, so an update
        never clears a sticky bit by accident. Every write to a register with write-only fields
        pulses its `_wr` strobe, so updating one needs at least one of those fields.
        """
        reg = self.block.register(register)
        strobed = [f.name for f in reg.fields if f.access is Access.WO]
        if strobed and not set(strobed) & set(fields):
            raise ValueError(
                f"{register}: a write pulses its strobe; give {' or '.join(strobed)}, "
                "or use write()"
            )
        current = self.read(register, index)
        word = 0
        for f in reg.fields:
            if f.name in fields:
                word = f.put(word, fields.pop(f.name))
            elif f.access is Access.RW:
                word = f.put(word, f.get(current))
        if fields:
            raise KeyError(f"{register} has no field(s) {sorted(fields)}")
        self.write(register, word, index)
