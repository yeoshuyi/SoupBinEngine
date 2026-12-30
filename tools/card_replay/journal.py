"""The port-0 receive stream, host writes and card decisions between two counter reads."""

from __future__ import annotations

import struct
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from sw.apps.t2tlog import log
from sw.hal.csr import WORD_BYTES, Access, Block, CsrBlock, CsrBus, WordBus
from sw.hal.flows import Field, Flows
from sw.hal.mock_nic import MockNic
from sw.hal.nic import SYSMON_BASE, WINDOW_BYTES, Nic, RxFrame, bulk_reads, ring_used
from sw.hal.regmaps.nic import BLOCK as NIC
from sw.hal.regmaps.t2t import BLOCK as T2T
from sw.hal.t2t import ROW_WORDS, T2T_BASE, LogRecord, T2t, Table

WRITES = b"WRITES01"
MODEL_WRITES = b"WRITES02"
FRAMES = b"FRAMES01"
SNAPSHOT = b"CARDST01"
MODEL_SNAPSHOT = b"CARDST02"
COUNTS = b"COUNTS01"
WRITE = struct.Struct("<QII?II")
MODEL_WRITE = struct.Struct("<QII?IIQ")
FRAME = struct.Struct("<Q?H")
FLOW = struct.Struct(f"<{len(Field)}Q")
TABLES: tuple[Table, ...] = tuple(table for table in Table if table != Table.LOG)
MOLD = T2T_BASE + T2T.register("mold_next_lo").offset
LIVE = {
    "bank", "credit_cmd", "ctrl", "kill", "hb", "hb_timeout", "limits", "bucket_period",
    "poison_period", "outstanding_cmd", "flow_mode", "fire",
}  # fmt: skip
LIVE_OFFSETS = {r.address(i) for r in T2T.registers if r.name in LIVE for i in range(r.count)}
NIC_WRITES = {
    r.address(i): r.name == "flow_go" or r.name.startswith(("match_", "mask_"))
    for r in NIC.registers
    if r.name.startswith(("flow_", "match_", "mask_"))
    for i in range(r.count)
}


@dataclass(frozen=True)
class Write:
    time_ns: int
    address: int
    value: int
    before: int | None
    after: int | None
    cycle: int | None = None


class RecordingBus(WordBus):
    """Pass through the transport's bulk ring operations. Only live writes need PCIe fences."""

    def __init__(self, bus: CsrBus, stream: BinaryIO) -> None:
        self.bus = bus
        self.bulk_reads = bulk_reads(bus)
        self.stream = stream
        stream.write(MODEL_WRITES if isinstance(bus, MockNic) else WRITES)

    def read32(self, address: int) -> int:
        return self.bus.read32(address)

    def read_words(self, address: int, count: int) -> list[int]:
        return self.bus.read_words(address, count)

    def write_words(self, address: int, words: Sequence[int]) -> None:
        if address >= WINDOW_BYTES and address + len(words) * WORD_BYTES <= T2T_BASE:
            self.bus.write_words(address, words)
        else:
            super().write_words(address, words)

    def write32(self, address: int, value: int) -> None:
        # Both register blocks repeat within their windows.
        live: bool | None
        if T2T_BASE <= address < T2T_BASE + WINDOW_BYTES:
            live = (address - T2T_BASE) % (1 << T2T.address_bits) in LIVE_OFFSETS
        elif 0 <= address < SYSMON_BASE:
            live = NIC_WRITES.get(address % (1 << NIC.address_bits))
        else:
            live = None
        if live is None:
            self.bus.write32(address, value)
            return
        stamp = time.monotonic_ns()
        before = self.bus.read32(MOLD) if live else 0
        self.bus.write32(address, value)
        after = self.bus.read32(MOLD) if live else 0
        fields = stamp, address, value, live, before, after
        if isinstance(self.bus, MockNic):
            self.stream.write(MODEL_WRITE.pack(*fields, self.bus.cycles))
        else:
            self.stream.write(WRITE.pack(*fields))


def _check(stream: BinaryIO, magic: bytes) -> None:
    if stream.read(len(magic)) != magic:
        raise ValueError(f"expected {magic!r} header")


def _read(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError(f"truncated journal at byte {stream.tell()}")
    return data


def read_writes(path: Path) -> Iterator[Write]:
    with path.open("rb") as stream:
        magic = stream.read(len(WRITES))
        if magic not in (WRITES, MODEL_WRITES):
            raise ValueError("expected writes header")
        layout = MODEL_WRITE if magic == MODEL_WRITES else WRITE
        while data := stream.read(layout.size):
            if len(data) != layout.size:
                raise ValueError("truncated write")
            stamp, addr, value, live, a, b, *cycle = layout.unpack(data)
            yield Write(stamp, addr, value, a if live else None, b if live else None, *cycle)


def read_frames(path: Path) -> Iterator[RxFrame]:
    with path.open("rb") as stream:
        _check(stream, FRAMES)
        while data := stream.read(FRAME.size):
            if len(data) != FRAME.size:
                raise ValueError("truncated frame header")
            stamp, bad, size = FRAME.unpack(data)
            yield RxFrame(_read(stream, size), 0, bad, stamp)


@dataclass(frozen=True)
class Snapshot:
    """Raw register arrays, physical banks and flow fields (ENABLE includes ownership bits)."""

    nic: dict[str, list[int]]
    t2t: dict[str, list[int]]
    credits: list[int]
    banks: list[dict[Table, list[list[int]]]]
    flows: list[dict[Field, int]]
    cycle: int | None = None

    @property
    def active(self) -> int:
        return T2T.register("bank").field("active").get(self.t2t["bank"][0])

    @property
    def mold_next(self) -> int:
        return self.t2t["mold_next_lo"][0] | self.t2t["mold_next_hi"][0] << 32


def _layout(block: Block) -> Iterator[tuple[str, int]]:
    for reg in block.registers:
        if any(f.access != Access.WO for f in reg.fields):
            yield reg.name, reg.count


def _registers(regs: CsrBlock) -> dict[str, list[int]]:
    return {name: [regs.read(name, i) for i in range(n)] for name, n in _layout(regs.block)}


def _bank(t: T2t, active: bool) -> dict[Table, list[list[int]]]:
    return {table: [t.read_row(table, i, active) for i in range(t.rows(table))] for table in TABLES}


def _capture(nic: CsrBlock, t: T2t) -> Snapshot:
    nic_regs = _registers(nic)
    # A write with autoincrement can leave the cursor one word past a row. Reading
    # tbl_rdata there sets range_error, so preserve the original sticky flag.
    status = t.regs.read("tbl_status")
    regs = _registers(t.regs)
    if not status and regs["tbl_status"][0]:
        t.regs.write("tbl_status", 1)
        regs["tbl_status"][0] = status
    try:
        credits = [t.credit(i) for i in range(t.cam_entries)]
        # The owner also drives the model. Thousands of simulated CSR accesses can
        # stall its heartbeat for a full watchdog period on a wall-clock venue.
        bus = nic.bus
        if isinstance(bus, MockNic) and bus.t2t is not None:
            banks = deepcopy(bus.t2t.banks)
        else:
            active = T2T.register("bank").field("active").get(regs["bank"][0])
            banks = [_bank(t, bank == active) for bank in range(2)]
        flows = Flows(nic)
        fields = [{f: flows.read(i, f) for f in Field} for i in range(flows.count)]
        cycle = bus.cycles if isinstance(bus, MockNic) else None
        return Snapshot(nic_regs, regs, credits, banks, fields, cycle)
    finally:
        t.regs.write("credit_sel", regs["credit_sel"][0])
        t.regs.write("tbl_addr", regs["tbl_cursor"][0])
        for name in ("flow_cmd", "flow_value_lo", "flow_value_hi"):
            nic.write(name, nic_regs[name][0])


def take_snapshot(bus: CsrBus, attempts: int = 3) -> Snapshot:
    """Retry a moving feed, but never tie up the owner's heartbeat indefinitely."""
    nic, t = CsrBlock(bus, NIC), T2t(bus)
    for _ in range(attempts):
        before = t.mold_next()
        state = _capture(nic, t)
        if t.mold_next() == before == state.mold_next:
            return state
    raise RuntimeError("feed moved during every snapshot attempt")


def _pack(words: Sequence[int]) -> bytes:
    return struct.pack(f"<{len(words)}I", *words)


def _words(stream: BinaryIO, count: int) -> list[int]:
    return list(struct.unpack(f"<{count}I", _read(stream, count * WORD_BYTES)))


def write_snapshot(path: Path, state: Snapshot) -> None:
    with path.open("xb") as stream:
        if state.cycle is None:
            stream.write(SNAPSHOT)
        else:
            stream.write(MODEL_SNAPSHOT + struct.pack("<Q", state.cycle))
        for block, regs in ((NIC, state.nic), (T2T, state.t2t)):
            for name, _ in _layout(block):
                stream.write(_pack(regs[name]))
        stream.write(_pack(state.credits))
        for bank in state.banks:
            for table in TABLES:
                for row in bank[table]:
                    stream.write(_pack(row))
        for flow in state.flows:
            stream.write(FLOW.pack(*(flow[f] for f in Field)))


def read_snapshot(path: Path) -> Snapshot:
    with path.open("rb") as stream:
        magic = stream.read(len(SNAPSHOT))
        if magic not in (SNAPSHOT, MODEL_SNAPSHOT):
            raise ValueError("expected snapshot header")
        cycle = struct.unpack("<Q", _read(stream, 8))[0] if magic == MODEL_SNAPSHOT else None
        nic = {name: _words(stream, n) for name, n in _layout(NIC)}
        t2t = {name: _words(stream, n) for name, n in _layout(T2T)}
        geometry = T2T.register("geometry")
        entries = geometry.field("cam_entries").get(t2t["geometry"][0])
        rows = {
            Table.CAM: entries,
            Table.RULES: entries,
            Table.TEMPLATES: geometry.field("tpl_slots").get(t2t["geometry"][0]),
            Table.HEADERS: geometry.field("flows").get(t2t["geometry"][0]),
        }
        credits = _words(stream, entries)
        banks = [
            {
                table: [_words(stream, ROW_WORDS[table]) for _ in range(rows[table])]
                for table in TABLES
            }
            for _ in range(2)
        ]
        count = NIC.register("flow_status").field("flows").get(nic["flow_status"][0])
        flows = [
            dict(zip(Field, FLOW.unpack(_read(stream, FLOW.size)), strict=True))
            for _ in range(count)
        ]
        if stream.read(1):
            raise ValueError("trailing bytes in snapshot")
        return Snapshot(nic, t2t, credits, banks, flows, cycle)


def read_counts(path: Path) -> list[int]:
    with path.open("rb") as stream:
        _check(stream, COUNTS)
        counts = _words(stream, T2T.register("count").count)
        if stream.read(1):
            raise ValueError("trailing bytes in counts")
        return counts


class Journal:
    """One recording. Only the runtime owner opens, feeds and closes the files."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._files: ExitStack

    def start(self, bus: CsrBus) -> RecordingBus:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExitStack() as files:
            writes = files.enter_context((self.directory / "writes.bin").open("xb"))
            self._frames = files.enter_context((self.directory / "frames.bin").open("xb"))
            self._records = files.enter_context((self.directory / "records.bin").open("xb"))
            self._frames.write(FRAMES)
            state = take_snapshot(bus)
            write_snapshot(self.directory / "snapshot.bin", state)
            t = state.t2t
            size = T2T.register("geometry").field("log_records").get(t["geometry"][0])
            self._records.write(log.HEADER.pack(log.MAGIC, log.VERSION, log.RECORD.size, size))
            # These entries still belong to the console, but the seed already includes them.
            self._skip_records = (t["log_head"][0] - t["log_tail"][0]) % (2 * size)
            self._skip_frames = ring_used(state.nic["rx_head"][0], state.nic["rx_tail"][0])
            wrapper = RecordingBus(bus, writes)
            self._files = files.pop_all()
        return wrapper

    def on_frames(self, frames: Sequence[RxFrame]) -> None:
        for frame in frames:
            if self._skip_frames:
                self._skip_frames -= 1
                continue
            self._frames.write(FRAME.pack(frame.ts_sof, frame.bad, len(frame.data)))
            self._frames.write(frame.data)

    def on_records(self, records: Sequence[LogRecord]) -> None:
        for record in records:
            if self._skip_records:
                self._skip_records -= 1
                continue
            self._records.write(log.RECORD.pack(*record.words()))

    def stop(
        self,
        bus: CsrBus,
        drain: Callable[[], tuple[list[RxFrame], list[LogRecord]]] | None = None,
    ) -> None:
        with self._files:
            nic, t = CsrBlock(bus, NIC), T2t(bus)

            def heads() -> tuple[int, int, int]:
                return nic.read("rx_head", 0), t.regs.read("log_head"), t.mold_next()

            # The 32 reads aren't atomic. Only accept a window with stable producers.
            for _ in range(3):
                before = heads()
                values = [t.regs.read("count", i) for i in range(T2T.register("count").count)]
                if heads() == before:
                    break
            else:
                raise RuntimeError("rings or feed moved during every final counter read")

            rx_head, log_head, _ = before
            nframes = ring_used(rx_head, nic.read("rx_tail", 0))
            nrecords = (log_head - t.regs.read("log_tail")) % (2 * t.log_records)
            if drain is None:
                frames, records = Nic(bus).receive(0, limit=nframes), t.read_log(limit=nrecords)
            else:
                frames, records = drain()
            if len(frames) < nframes or len(records) < nrecords:
                raise RuntimeError("final drain did not reach the recorded ring heads")
            self.on_frames(frames[:nframes])
            self.on_records(records[:nrecords])
        with (self.directory / "end.bin").open("xb") as stream:
            stream.write(COUNTS + _pack(values))
