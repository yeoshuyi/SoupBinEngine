"""The two-port NIC from the host: identity, link status, counters, the match table and the frame
rings, over any `CsrBus` (docs/nic.md).

The host owns two ring indices per port, `tx_head` and `rx_tail`. `Nic` starts from the values the
card holds, so a restarted host carries on where the last one stopped. Only one `Nic` may drive a
card at a time.
"""

from __future__ import annotations

import struct
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Protocol

from sw.hal.csr import WORD_BYTES, CsrBlock, CsrBus
from sw.hal.flows import RETX_SLOT_BYTES, RETX_SLOTS, Flows, FlowTag, RetxFrame
from sw.hal.match import Entry, Fields, Key
from sw.hal.regmaps.nic import BLOCK

PORTS = 2
SLOTS = 64
SLOT_BYTES = 2048  # one frame per slot, without its FCS
DATA_WORD_BYTES = 8  # a ring data word; the host moves it as two 32-bit lanes
HEADER_BYTES = 16
INDEX_WRAP = 2 * SLOTS  # ring indices count frames modulo this, so full and empty differ
WINDOW_BYTES = 0x20000
ENTRIES_PER_PORT = 4
HOST_SINK, HOT_SINK = 0, 1  # match table sink bits
NEAR_END_PMA = 2  # ctrl.sfpN_loopback value
RING_RESET_POLLS = 1000
TELEMETRY_MINOR = 1  # register map minor version that adds the traffic counters and SYSMON
RETX_MINOR = 2  # ... that adds the retransmit ring
RETX_BASE = 10 * WINDOW_BYTES  # the retransmit ring's window, after the tick-to-trade block's
# The register window's upper half is the top's SYSMONE4 DRP: DRP register n at SYSMON_BASE + 4 n.
SYSMON_BASE = 0x10000
# DRP addresses of the current readings (UG580): temperature, VCCINT, VCCAUX, VCCBRAM.
SYSMON_REGS = {"temperature_c": 0x00, "vccint_v": 0x01, "vccaux_v": 0x02, "vccbram_v": 0x06}
WIDE_READS = 3


class NicError(RuntimeError):
    """The card is not a NIC, or answered with something a NIC never sends."""


class Ring(IntEnum):
    RX_DATA = 1
    RX_HEADER = 2
    TX_DATA = 3
    TX_HEADER = 4


def window(port: int, ring: Ring) -> int:
    """Byte address of a port's ring window."""
    if not 0 <= port < PORTS:
        raise IndexError(f"port {port}: the NIC has {PORTS}")
    return (ring + 4 * port) * WINDOW_BYTES


def ring_bytes(ring: Ring) -> int:
    """Bytes of a ring in its window; the rest of the window answers SLVERR."""
    return SLOTS * (HEADER_BYTES if ring in (Ring.RX_HEADER, Ring.TX_HEADER) else SLOT_BYTES)


# Address ranges without holes, where a bus may move runs by DMA (whole 32-byte beats).
DMA_REGIONS = tuple((window(p, r), ring_bytes(r)) for p in range(PORTS) for r in Ring)


def ring_used(head: int, tail: int) -> int:
    """Frames between two ring indices."""
    return (head - tail) % INDEX_WRAP


@dataclass(frozen=True)
class FrameHeader:
    """A ring slot's 128-bit header."""

    length: int  # bytes, without the FCS
    bad: bool = False  # received: bad FCS, or cut short
    poison: bool = False  # to send: send with a bad FCS
    port: int = 0  # received: the cage it came from
    ts_sof: int = 0  # received: when its start block arrived, in 161.13 MHz cycles
    flow: int = 0  # to send, with stamp: the flow it belongs to
    ctr: bool = False  # to send, with stamp: it carries the flow's counter
    stamp: bool = False  # to send: stamp it for its flow, if the card owns the flow

    def pack(self) -> int:
        if not 0 <= self.flow < 16:
            raise ValueError(f"flow {self.flow}: the header has 4 bits for it")
        return (
            self.length
            | int(self.bad) << 16
            | int(self.poison) << 17
            | self.port << 18
            | self.flow << 20
            | int(self.ctr) << 24
            | int(self.stamp) << 25
            | self.ts_sof << 64
        )

    @classmethod
    def unpack(cls, value: int) -> FrameHeader:
        return cls(
            length=value & 0xFFFF,
            bad=bool(value >> 16 & 1),
            poison=bool(value >> 17 & 1),
            port=value >> 18 & 0x3,
            flow=value >> 20 & 0xF,
            ctr=bool(value >> 24 & 1),
            stamp=bool(value >> 25 & 1),
            ts_sof=value >> 64 & ((1 << 64) - 1),
        )


def words_to_int(words: Sequence[int]) -> int:
    """32-bit lanes, lowest first, as one integer."""
    return sum(w << (32 * i) for i, w in enumerate(words))


def int_to_words(value: int, count: int) -> list[int]:
    return [value >> (32 * i) & 0xFFFFFFFF for i in range(count)]


def bytes_to_words(data: bytes) -> list[int]:
    """Frame bytes as the 32-bit lanes of whole data words, zero-padded."""
    padded = data.ljust(-(-len(data) // DATA_WORD_BYTES) * DATA_WORD_BYTES, b"\0")
    return [int.from_bytes(padded[i : i + 4], "little") for i in range(0, len(padded), 4)]


def words_to_bytes(words: Sequence[int], length: int) -> bytes:
    return struct.pack(f"<{len(words)}I", *words)[:length]


def lanes_for(length: int) -> int:
    """32-bit lanes holding `length` bytes in whole data words."""
    return -(-length // DATA_WORD_BYTES) * (DATA_WORD_BYTES // WORD_BYTES)


@dataclass(frozen=True)
class RxFrame:
    data: bytes
    port: int
    bad: bool
    ts_sof: int


@dataclass(frozen=True)
class LinkStatus:
    qpll0_lock: bool
    tx_done: bool
    rx_done: bool
    block_lock: tuple[bool, bool]
    power_good: tuple[bool, bool]
    mod_abs: tuple[bool, bool]
    los: tuple[bool, bool]
    tx_fault: tuple[bool, bool]
    cdc_overflow: tuple[bool, bool]
    demux_overflow: tuple[bool, bool]

    def up(self, port: int) -> bool:
        """The port's receiver has block lock with the transceivers out of reset."""
        return self.qpll0_lock and self.tx_done and self.rx_done and self.block_lock[port]


@dataclass(frozen=True)
class PortCounters:
    rx_drops: int
    rx_oversize: int
    tx_bad: int
    preemptions: int


@dataclass(frozen=True)
class Traffic:
    """A port's traffic counters, from reset; bytes without the FCS. The 32-bit ones wrap."""

    rx_frames: int
    rx_bytes: int
    rx_fcs_errors: int
    tx_frames: int
    tx_bytes: int
    tx_fcs_errors: int


@dataclass(frozen=True)
class Sysmon:
    temperature_c: float
    vccint_v: float
    vccaux_v: float
    vccbram_v: float


def sysmon_value(key: str, code: int) -> float:
    """A SYSMONE4 register code as degrees or volts (UG580 transfer functions)."""
    if key == "temperature_c":
        return code * 509.3140064 / 65536 - 280.23087870
    return code * 3.0 / 65536


def _pair(word: int, lsb: int) -> tuple[bool, bool]:
    return bool(word >> lsb & 1), bool(word >> (lsb + 1) & 1)


def read_match_table(regs: CsrBlock, port: int) -> list[Entry]:
    """A port's match table, read from the NIC's register block."""
    out = []
    for i in range(ENTRIES_PER_PORT):
        e = ENTRIES_PER_PORT * port + i
        value, mask = (
            Fields(
                dst_mac=regs.read(f"{p}_mac_lo", e) | (regs.read(f"{p}_mac_hi", e) & 0xFFFF) << 32,
                ethertype=regs.read(f"{p}_mac_hi", e) >> 16,
                ip_proto=regs.read(f"{p}_l4", e) & 0xFF,
                dst_ip=regs.read(f"{p}_ip", e),
                dst_port=regs.read(f"{p}_l4", e) >> 16,
            )
            for p in ("match", "mask")
        )
        ctrl = regs.read("match_ctrl", e)
        out.append(Entry(Key(value, mask, bool(ctrl & 1)), ctrl >> 8 & 0x3, bool(ctrl >> 1 & 1)))
    return out


class BulkReads(Protocol):
    """Optional fast path for ring reads. Counts are in 32-bit words."""

    dma_min_words: int

    def by_dma(self, address: int, count: int) -> bool: ...

    def read_bytes(self, address: int, count: int) -> bytes: ...


def bulk_reads(bus: CsrBus) -> BulkReads | None:
    return getattr(bus, "bulk_reads", None)


class Nic:
    def __init__(self, bus: CsrBus) -> None:
        self.bus = bus
        self.regs = CsrBlock(bus, BLOCK)
        ident = self.regs.read("id"), self.regs.read("design")
        want = BLOCK.register("id").reset, BLOCK.register("design").reset
        if ident != want:
            raise NicError(f"not a NIC: id {ident[0]:#010x}, design {ident[1]:#010x}")
        self.version = self.regs.read("version")
        if self.version >> 16 != BLOCK.register("version").reset >> 16:
            raise NicError(f"register map version {self.version:#010x} is not supported")
        self._wait_for_rings()
        self._tx_head = [self.regs.read("tx_head", p) for p in range(PORTS)]
        self._tx_count = [0] * PORTS  # frames handed over; unlike _tx_head it never wraps
        self._retx_cache: dict[int, RetxFrame] = {}  # by frame number
        self._rx_tail = [self.regs.read("rx_tail", p) for p in range(PORTS)]

    def _wait_for_rings(self, polls: int = RING_RESET_POLLS) -> None:
        """After a host reset the rings reset on both sides; that needs the line clock running."""
        for _ in range(polls):
            if not self.regs.read_field("status", "ring_reset"):
                return
        raise NicError("the rings stay in reset: is the transceivers' transmit clock running?")

    # Control and status

    def link(self) -> LinkStatus:
        s = self.regs.read("status")
        return LinkStatus(
            qpll0_lock=bool(s & 1),
            tx_done=bool(s >> 1 & 1),
            rx_done=bool(s >> 2 & 1),
            block_lock=_pair(s, 4),
            power_good=_pair(s, 8),
            mod_abs=_pair(s, 12),
            los=_pair(s, 14),
            tx_fault=_pair(s, 16),
            cdc_overflow=_pair(s, 18),
            demux_overflow=_pair(s, 20),
        )

    def clear_overflows(self) -> None:
        self.regs.update("status", cdc_overflow=0b11, demux_overflow=0b11)

    def reset_transceivers(self) -> None:
        self.regs.update("ctrl", gt_reset=1)
        self.regs.update("ctrl", gt_reset=0)

    def set_loopback(self, port: int, mode: int) -> None:
        """Transceiver loopback: 0 normal, 2 near-end PMA, 4 far-end PMA."""
        self.regs.update("ctrl", **{f"sfp{port}_loopback": mode})

    def flows(self) -> Flows:
        """Port 0's flow table (count 0 on a NIC built without flows)."""
        return Flows(self.regs)

    def set_preempt(self, enabled: bool) -> None:
        self.regs.update("ctrl", preempt_en=int(enabled))

    def retx_head(self) -> int:
        """The count of frames written to the retransmit ring so far."""
        if self.version & 0xFFFF < RETX_MINOR or not self.flows().count:
            raise NicError("this NIC has no retransmit ring")
        self._wait_for_rings()  # the window crosses into the line clock, which must be running
        return self.regs.read("retx_head")

    def retx_frames(self, since: int = 0) -> tuple[int, list[RetxFrame]]:
        """The retransmit ring's frames written after the first `since`, oldest first, and the
        count written so far. Those already overwritten (more than a ring behind) are gone,
        including any the card overwrote while they were read.

        A frame is read from the card once: several connections can each follow the ring."""
        head = self.retx_head()
        if self._retx_cache and head <= max(self._retx_cache):
            self._retx_cache.clear()  # the count went back: the card was reset
        if since > head:
            raise NicError(f"the ring has {head} frames, not {since}: was the card reset?")
        # The card writes the next slot before its head steps, so a ring holds one frame less.
        first = max(since, head - RETX_SLOTS + 1)
        read = {
            n: RetxFrame.from_slot(self._retx_slot(n % RETX_SLOTS))
            for n in range(first, head)
            if n not in self._retx_cache
        }
        kept = self.regs.read("retx_head") - RETX_SLOTS + 1  # older ones may have been rewritten
        self._retx_cache.update((n, f) for n, f in read.items() if n >= kept)
        for n in [n for n in self._retx_cache if n < head - RETX_SLOTS]:
            del self._retx_cache[n]
        return head, [self._retx_cache[n] for n in range(first, head) if n in self._retx_cache]

    def _retx_slot(self, slot: int) -> bytes:
        """A slot's header word, then only the words its frame fills."""
        base = RETX_BASE + slot * RETX_SLOT_BYTES
        header = [self.bus.read32(base), self.bus.read32(base + 4)]
        length = min(header[0] & 0xFFFF, RETX_SLOT_BYTES - 8)
        words = header + [self.bus.read32(base + 8 + 4 * i) for i in range((length + 3) // 4)]
        return b"".join(w.to_bytes(4, "little") for w in words)

    def counters(self, port: int) -> PortCounters:
        return PortCounters(
            rx_drops=self.regs.read("rx_drops", port),
            rx_oversize=self.regs.read("rx_oversize", port),
            tx_bad=self.regs.read("tx_bad", port),
            preemptions=self.regs.read("preemptions", port),
        )

    @property
    def has_telemetry(self) -> bool:
        """The card has the traffic counters and SYSMON (older bitstreams do not)."""
        return self.version & 0xFFFF >= TELEMETRY_MINOR

    def _wide(self, name: str, port: int) -> int:
        """A 64-bit counter from its two halves: hi, lo, then hi again until it holds still."""
        for _ in range(WIDE_READS):
            hi = self.regs.read(f"{name}_hi", port)
            lo = self.regs.read(f"{name}_lo", port)
            if self.regs.read(f"{name}_hi", port) == hi:
                return hi << 32 | lo
        raise NicError(f"{name} of port {port} kept carrying into its high half")

    def traffic(self, port: int) -> Traffic | None:
        """The port's traffic counters, or None on a card without them."""
        if not self.has_telemetry:
            return None
        return Traffic(
            rx_frames=self.regs.read("rx_frames", port),
            rx_bytes=self._wide("rx_bytes", port),
            rx_fcs_errors=self.regs.read("rx_fcs_errors", port),
            tx_frames=self.regs.read("tx_frames", port),
            tx_bytes=self._wide("tx_bytes", port),
            tx_fcs_errors=self.regs.read("tx_fcs_errors", port),
        )

    def sysmon(self) -> Sysmon | None:
        """The FPGA's temperature and supplies, or None on a card without SYSMON."""
        if not self.has_telemetry:
            return None
        codes = {k: self.bus.read32(SYSMON_BASE + 4 * r) & 0xFFFF for k, r in SYSMON_REGS.items()}
        return Sysmon(**{k: sysmon_value(k, c) for k, c in codes.items()})

    # Match table

    def set_match(self, port: int, index: int, entry: Entry | None) -> None:
        """Entry `index` of the port's table, or disable it with None.

        The entry is disabled while its fields change, so a frame never meets half of each.
        """
        if not 0 <= index < ENTRIES_PER_PORT:
            raise IndexError(f"entry {index}: each port has {ENTRIES_PER_PORT}")
        e = ENTRIES_PER_PORT * port + index
        self.regs.write("match_ctrl", 0, e)
        if entry is None:
            return
        for prefix, fields in (("match", entry.key.value), ("mask", entry.key.mask)):
            self.regs.write(f"{prefix}_mac_lo", fields.dst_mac & 0xFFFFFFFF, e)
            self.regs.write(f"{prefix}_mac_hi", fields.dst_mac >> 32 | fields.ethertype << 16, e)
            self.regs.write(f"{prefix}_ip", fields.dst_ip, e)
            self.regs.write(f"{prefix}_l4", fields.ip_proto | fields.dst_port << 16, e)
        ctrl = BLOCK.register("match_ctrl")
        word = ctrl.field("enable").put(0, int(entry.key.enable))
        word = ctrl.field("mirror").put(word, int(entry.mirror))
        self.regs.write("match_ctrl", ctrl.field("sinks").put(word, entry.sinks), e)

    def match_table(self, port: int) -> list[Entry]:
        """The port's table as the card holds it."""
        return read_match_table(self.regs, port)

    # Frames

    def tx_free(self, port: int) -> int:
        """Transmit slots free now."""
        return SLOTS - ring_used(self._tx_head[port], self.regs.read("tx_tail", port))

    def tx_mark(self, port: int) -> int:
        """How many frames this driver has handed over on the port, for `tx_done`."""
        return self._tx_count[port]

    def tx_done(self, port: int, mark: int) -> bool:
        """Whether the card has taken the first `mark` of them from the transmit ring."""
        waiting = ring_used(self._tx_head[port], self.regs.read("tx_tail", port))
        return self._tx_count[port] - waiting >= mark

    def send(
        self,
        port: int,
        frames: Sequence[bytes],
        poison: bool = False,
        tags: Sequence[FlowTag | None] | None = None,
    ) -> int:
        """Queue frames on the port, as many as there are free slots, and hand them over with one
        index write. Returns how many were queued; the rest are for the caller to retry.

        On an order port, a frame with a FlowTag is stamped if the card owns its flow (see
        sw.hal.flows): its IP ID, SEQ, ACK and counter (with ctr) zero, and its checksums computed
        that way."""
        if tags is not None:
            if len(tags) != len(frames):
                raise ValueError("one tag (or None) per frame")
            count_flows = self.regs.read_field("flow_status", "flows")
            for tag in tags:
                if tag is not None and not 0 <= tag.flow < count_flows:
                    raise ValueError(f"flow {tag.flow}: the card has {count_flows}")
        for frame in frames:
            if not 0 < len(frame) <= SLOT_BYTES:
                raise ValueError(f"a frame of {len(frame)} bytes does not fit a slot")
        count = min(len(frames), self.tx_free(port))
        head = self._tx_head[port]
        for i, frame in enumerate(frames[:count]):
            slot = head % SLOTS
            tag = tags[i] if tags is not None else None
            self.bus.write_words(
                window(port, Ring.TX_DATA) + slot * SLOT_BYTES, bytes_to_words(frame)
            )
            header = FrameHeader(
                len(frame),
                poison=poison,
                stamp=tag is not None,
                flow=tag.flow if tag is not None else 0,
                ctr=tag is not None and tag.ctr,
            ).pack()
            self.bus.write_words(
                window(port, Ring.TX_HEADER) + slot * HEADER_BYTES,
                int_to_words(header, HEADER_BYTES // WORD_BYTES),
            )
            head = (head + 1) % INDEX_WRAP
        if count:
            self._tx_head[port] = head
            self._tx_count[port] += count
            self.regs.write("tx_head", head, port)
        return count

    def rx_waiting(self, port: int) -> int:
        return ring_used(self.regs.read("rx_head", port), self._rx_tail[port])

    def _rx_headers(self, port: int, tail: int, count: int) -> list[FrameHeader]:
        """At wrap only DMA justifies fetching the whole 1 KiB header RAM."""
        bulk = bulk_reads(self.bus)
        lanes = HEADER_BYTES // WORD_BYTES
        first = tail % SLOTS
        base = window(port, Ring.RX_HEADER)
        if first + count > SLOTS:
            wrapped = (first + count - SLOTS) * lanes
            if bulk is not None and bulk.by_dma(base, SLOTS * lanes):
                words = self.bus.read_words(base, SLOTS * lanes)
                words = words[first * lanes :] + words[:wrapped]
            else:
                words = self.bus.read_words(base + first * HEADER_BYTES, (SLOTS - first) * lanes)
                words.extend(self.bus.read_words(base, wrapped))
        else:
            start, size = first, count * lanes
            if bulk is not None:
                # Fetch at least one DMA run even on an almost empty ring. At the
                # end of RAM extend the read backwards so it never touches a hole.
                minimum = bulk.dma_min_words
                if size < minimum <= SLOTS * lanes and bulk.by_dma(base, minimum):
                    start = min(first, SLOTS - (minimum + lanes - 1) // lanes)
                    size = max(minimum, (first - start + count) * lanes)
            words = self.bus.read_words(base + start * HEADER_BYTES, size)
            offset = (first - start) * lanes
            words = words[offset : offset + count * lanes]
        return [
            FrameHeader.unpack(words_to_int(words[i : i + lanes]))
            for i in range(0, len(words), lanes)
        ]

    def receive(self, port: int, limit: int = SLOTS) -> list[RxFrame]:
        """Read one producer snapshot and release the whole batch after copying its frames."""
        tail = self._rx_tail[port]
        count = min(limit, ring_used(self.regs.read("rx_head", port), tail))
        if count <= 0:
            return []
        if count > SLOTS:
            raise NicError(f"port {port}: {count} frames in a {SLOTS}-slot ring")
        headers = self._rx_headers(port, tail, count)
        for i, header in enumerate(headers):
            if header.length > SLOT_BYTES or header.port != port:
                slot = (tail + i) % SLOTS
                raise NicError(f"port {port} slot {slot}: impossible header {header}")

        out: list[RxFrame] = []
        bulk = bulk_reads(self.bus)
        stride = SLOT_BYTES // WORD_BYTES
        while len(out) < count:
            slot = (tail + len(out)) % SLOTS
            start = window(port, Ring.RX_DATA) + slot * SLOT_BYTES
            run = headers[len(out) : len(out) + SLOTS - slot]
            # Only the last slot can omit its padding. Avoid paying for the gaps on
            # a BAR-only window, where every extra lane is a separate transaction.
            lanes = (len(run) - 1) * stride + lanes_for(run[-1].length)
            if len(run) > 1 and (bulk is None or not bulk.by_dma(start, lanes)):
                run = run[:1]
                lanes = lanes_for(run[0].length)
            # Slice DMA bytes directly to avoid unpacking and repacking a long run.
            if bulk is not None:
                raw = bulk.read_bytes(start, lanes)
            else:
                raw = words_to_bytes(self.bus.read_words(start, lanes), lanes * WORD_BYTES)
            for i, h in enumerate(run):
                offset = i * SLOT_BYTES
                out.append(RxFrame(raw[offset : offset + h.length], port, h.bad, h.ts_sof))
        new_tail = (tail + count) % INDEX_WRAP
        self.regs.write("rx_tail", new_tail, port)
        self._rx_tail[port] = new_tail
        return out
