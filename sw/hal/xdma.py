"""`CsrBus` on the card over PCIe: BAR 0 for single words, XDMA bursts for runs of ring words.

Uses the BSP's kernel-bypass driver, `bsp/sw/as02dma` (the card bound to vfio-pci, no kernel
module), through its Python binding. Build the library with `make as02dma`.

A run goes by DMA only where that is safe and possible:
- inside one of the `dma_regions` the caller names. A DMA read fetches whole 32-byte beats, so a
  region must have no unmapped addresses (the NIC's rings, `sw.hal.nic.DMA_REGIONS`; not its
  register block, which has holes);
- below `dma_limit`. The BSP library reaches card addresses below its example's memory size,
  512 KiB, which on the NIC's map covers port 0's rings (the feed port);
- at least `dma_min_words` long. A DMA transfer costs a few microseconds to set up, while a BAR read
  costs about one.

Everything else goes over the BAR. PCIe has no error response for a BAR read: one the card refuses
reads as 0xFFFFFFFF. DMA errors and transport failures raise `BusError`.
"""

from __future__ import annotations

import importlib.util
import os
import struct
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType, TracebackType
from typing import Any

from sw.hal.csr import WORD_BYTES, BusError, WordBus

ROOT = Path(__file__).resolve().parents[2]
BINDING = ROOT / "bsp" / "sw" / "as02dma" / "python" / "as02dma.py"
LIBRARY = ROOT / "build" / "as02dma" / "libas02dma.so"
BSP_DMA_LIMIT = 512 * 1024
DMA_MIN_WORDS = 16


def binding() -> ModuleType:
    """The BSP's Python binding, on the library `make as02dma` builds unless $AS02DMA_LIB is set."""
    if "AS02DMA_LIB" not in os.environ and LIBRARY.is_file():
        os.environ["AS02DMA_LIB"] = str(LIBRARY)
    if "as02dma" in sys.modules:
        return sys.modules["as02dma"]
    spec = importlib.util.spec_from_file_location("as02dma", BINDING)
    if spec is None or spec.loader is None:
        raise BusError(f"no as02dma binding at {BINDING}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["as02dma"] = module  # its dataclasses look themselves up there
    spec.loader.exec_module(module)
    return module


class XdmaBus(WordBus):
    def __init__(
        self,
        card: Any,
        dma_regions: Sequence[tuple[int, int]] = (),
        dma_limit: int = BSP_DMA_LIMIT,
        dma_min_words: int = DMA_MIN_WORDS,
    ) -> None:
        """`card` is an open `as02dma.Card`; `dma_regions` are (base, bytes) of hole-free ranges."""
        self.card = card
        self.dma_regions = tuple(dma_regions)
        self.dma_limit = dma_limit
        self.dma_min_words = dma_min_words

    @classmethod
    def open(
        cls,
        bdf: str | None = None,
        mock: bool = False,
        dma_regions: Sequence[tuple[int, int]] = (),
    ) -> XdmaBus:
        """Open the card at PCI address `bdf` (or the first 10ee:9038), or the BSP's mock card."""
        module = binding()
        try:
            card = module.Card.open(bdf, mock=mock)
        except OSError as e:
            raise BusError(f"cannot open the card: {e}") from e
        return cls(card, dma_regions)

    @property
    def bulk_reads(self) -> XdmaBus:
        """Expose DMA eligibility and direct byte reads to ring readers."""
        return self

    def by_dma(self, address: int, count: int) -> bool:
        end = address + WORD_BYTES * count
        return (
            count >= self.dma_min_words
            and end <= self.dma_limit
            and any(base <= address and end <= base + size for base, size in self.dma_regions)
        )

    def read32(self, address: int) -> int:
        try:
            return int(self.card.read32(address))
        except OSError as e:
            raise BusError(f"BAR read {address:#x}: {e}") from e

    def write32(self, address: int, value: int) -> None:
        if not 0 <= value < 1 << 32:
            raise ValueError(f"{value:#x} is not a 32-bit value")
        try:
            self.card.write32(address, value)
        except OSError as e:
            raise BusError(f"BAR write {address:#x}: {e}") from e

    def read_bytes(self, address: int, count: int) -> bytes:
        """`count` words as little-endian bytes, without converting them to integers."""
        if not self.by_dma(address, count):
            return struct.pack(f"<{count}I", *super().read_words(address, count))
        try:
            data = bytes(self.card.dma_read(address, WORD_BYTES * count))
        except OSError as e:
            raise BusError(f"DMA read {address:#x}+{WORD_BYTES * count}: {e}") from e
        if len(data) != WORD_BYTES * count:
            raise BusError(f"DMA read {address:#x}: {len(data)} of {WORD_BYTES * count} bytes")
        return data

    def read_words(self, address: int, count: int) -> list[int]:
        if not self.by_dma(address, count):
            return super().read_words(address, count)
        try:
            data = self.card.dma_read(address, WORD_BYTES * count)
            return list(struct.unpack(f"<{count}I", data))
        except (OSError, struct.error) as e:
            raise BusError(f"DMA read {address:#x}+{WORD_BYTES * count}: {e}") from e

    def write_words(self, address: int, words: Sequence[int]) -> None:
        if not self.by_dma(address, len(words)):
            super().write_words(address, words)
            return
        if not all(0 <= w < 1 << 32 for w in words):
            raise ValueError("words are 32-bit values")
        try:
            self.card.dma_write(address, b"".join(w.to_bytes(4, "little") for w in words))
        except OSError as e:
            raise BusError(f"DMA write {address:#x}+{WORD_BYTES * len(words)}: {e}") from e

    def close(self) -> None:
        self.card.close()

    def __enter__(self) -> XdmaBus:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
