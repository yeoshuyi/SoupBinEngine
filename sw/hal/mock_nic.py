"""A model of the NIC as host software sees it, for developing and testing host code without the
card or a simulator.

`MockNic` is a `CsrBus` with the NIC's address map: the register block, the frame rings and the
error responses (docs/nic.md). The line side is Python:
- `arrive(port, frame)` is a frame received on a cage. The match table routes it to the host ring,
  to `hot[port]` (the hot path's input), or both.
- A frame the host sends goes to `wire[port]`; or back into the same port when that port's
  transceiver is in near-end PMA loopback; or into the other port when `cable` joins them.
  `hold_tx[port]` keeps frames in the transmit ring, as a busy line would, so the ring can fill.
- `cut_host(frame)` returning True cuts a port-0 host frame on the line, as a hot frame does while
  `preempt_en` is set: it goes out with a bad FCS, is counted in `preemptions` and
  `tx_fcs_errors`, and neither advances its flow nor enters the retransmit ring.
- With `flows`, port 0 is an order port (sw.hal.mock_flows): its frames pass the stamper, and
  `send_hot(flow, frame, ctr, poison)` is a frame from the hot path.
- With `t2t`, the tick-to-trade block (sw.hal.mock_t2t) sits in its window: feed frames the match
  table sends to the hot path trigger its hot frames on port 0.

It is exact about what the host can observe: indices, drops, counters, headers, bus errors. It is
not about timing: a frame the host hands over is sent at once, and the start-of-frame stamp is a
counter that advances by each frame's time on the wire.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sw.hal.csr import WORD_BYTES, Access, BusError, CsrBlock, Register, WordBus
from sw.hal.flows import RETX_SLOT_BYTES, RETX_SLOTS
from sw.hal.match import route
from sw.hal.mock_flows import MockFlowTable
from sw.hal.mock_t2t import MockT2t
from sw.hal.nic import (
    HEADER_BYTES,
    HOST_SINK,
    HOT_SINK,
    INDEX_WRAP,
    NEAR_END_PMA,
    PORTS,
    RETX_BASE,
    SLOT_BYTES,
    SLOTS,
    SYSMON_BASE,
    WINDOW_BYTES,
    FrameHeader,
    Ring,
    read_match_table,
    ring_used,
    words_to_int,
)
from sw.hal.regmaps.nic import BLOCK
from sw.hal.regmaps.t2t import BLOCK as T2T_BLOCK
from sw.hal.t2t import T2T_BASE

WINDOWS = 1 + 4 * PORTS
_HEADER_LANES = HEADER_BYTES // WORD_BYTES
_PREAMBLE_FCS_GAP = 8 + 4 + 12  # bytes of line time around each frame
_DRP_REGS = 256
# The mock SYSMON's readings, as UG580 codes: 45.0 C, VCCINT 0.85 V, VCCAUX 1.80 V, VCCBRAM 0.85 V.
SYSMON_CODES = {0x00: 0xA379, 0x01: 0x4889, 0x02: 0x9999, 0x06: 0x4889}


@dataclass(frozen=True)
class SentFrame:
    data: bytes
    poison: bool


class MockNic(WordBus):
    def __init__(self, flows: int = 0, t2t: bool = False) -> None:
        self._regs: dict[int, tuple[Register, int]] = {
            r.address(i): (r, i) for r in BLOCK.registers for i in range(r.count)
        }
        self._stored = {a: r.reset for a, (r, _) in self._regs.items()}
        self._counts: dict[tuple[str, int], int] = {}
        self.drp = dict(SYSMON_CODES)  # the SYSMON's DRP registers
        self._rx_head = [0] * PORTS
        self._tx_tail = [0] * PORTS
        self._rx_data = [bytearray(SLOTS * SLOT_BYTES) for _ in range(PORTS)]
        self._rx_header = [[0] * (SLOTS * _HEADER_LANES) for _ in range(PORTS)]
        self._tx_data = [bytearray(SLOTS * SLOT_BYTES) for _ in range(PORTS)]
        self._tx_header = [[0] * (SLOTS * _HEADER_LANES) for _ in range(PORTS)]
        self.block_lock = [True, True]
        self.hold_tx = [False, False]  # frames wait in the transmit ring until released
        self.cable: dict[int, int] = {}
        self.cut_host: Callable[[bytes], bool] | None = None
        self.wire: list[list[SentFrame]] = [[] for _ in range(PORTS)]
        self.hot: list[list[bytes]] = [[] for _ in range(PORTS)]
        self.cycles = 0  # the card's time base, 161.13 MHz cycles
        self._block = CsrBlock(self, BLOCK)
        self.flow_table = MockFlowTable(flows)
        self._flow_answer = (False, 0)
        if t2t and not flows:
            raise ValueError("the tick-to-trade block sends on flows: give flows")
        self.t2t = (
            MockT2t(
                flows,
                owned=self._owned,
                send=self._send_stamped,
                now=self._now,
                link=self._link,
            )
            if t2t
            else None
        )

    def _owned(self, flow: int) -> bool:
        return self.flow_table.owned(flow) is not None

    def _now(self) -> int:
        return self.cycles

    def _link(self) -> list[bool]:
        return list(self.block_lock)

    # Line side

    def set_lock(self, port: int, locked: bool) -> None:
        """A port's block lock comes or goes (the link, as the card sees it)."""
        self.block_lock[port] = locked
        if self.t2t is not None:
            self.t2t.link_changed(self.cycles)

    def arrive(self, port: int, frame: bytes, bad: bool = False) -> None:
        """A frame (without its FCS) received on the port's cage."""
        stamp = self.cycles
        self.cycles += -(-(len(frame) + _PREAMBLE_FCS_GAP) // 8)
        if self.t2t is not None:
            self.t2t.link_changed(stamp)  # in case the lock changed without set_lock
        if not self.block_lock[port]:
            return
        self._traffic("rx", port, frame, bad)
        if self.t2t is not None and port == 0:  # the order port: the block watches its flows
            self.t2t.on_order_rx(frame, self.flow_table.inbound(frame), stamp)
        sinks, _ = route(read_match_table(self._block, port), frame, HOST_SINK)
        if sinks >> HOT_SINK & 1:
            self.hot[port].append(frame)
            if self.t2t is not None and port == self.t2t.feed_port:
                self.t2t.on_frame(frame, stamp, bad)
        if not sinks >> HOST_SINK & 1:
            return
        if len(frame) > SLOT_BYTES:
            self._count("rx_oversize", port)
        elif ring_used(self._rx_head[port], self._reg("rx_tail", port)) == SLOTS:
            self._count("rx_drops", port)
        else:
            slot = self._rx_head[port] % SLOTS
            start = slot * SLOT_BYTES
            self._rx_data[port][start : start + len(frame)] = frame
            header = FrameHeader(len(frame), bad=bad, port=port, ts_sof=stamp).pack()
            lanes = [header >> (32 * i) & 0xFFFFFFFF for i in range(_HEADER_LANES)]
            self._rx_header[port][slot * _HEADER_LANES : (slot + 1) * _HEADER_LANES] = lanes
            self._rx_head[port] = (self._rx_head[port] + 1) % INDEX_WRAP

    def send_hot(self, flow: int, frame: bytes, ctr: bool = True, poison: bool = False) -> None:
        """A frame from port 0's hot path, pre-stamped for its flow, which it advances."""
        self.flow_table.hot(flow, frame, ctr, poison)
        self._line_out(0, SentFrame(frame, poison))

    def _send_stamped(self, flow: int, frame: bytes, poison: bool) -> tuple[bool, int]:
        """A hot frame of the tick-to-trade block, stamped as the card pre-stamps it."""
        f = self.flow_table.owned(flow)
        seq = f.seq if f is not None else 0
        out, poisoned = self.flow_table.send(frame, True, True, flow, poison, hot=True)
        self._line_out(0, SentFrame(out, poisoned))
        return poisoned, seq

    def _line_out(self, port: int, sent: SentFrame) -> None:
        self._traffic("tx", port, sent.data, sent.poison)
        loopback = BLOCK.register("ctrl").field(f"sfp{port}_loopback")
        if loopback.get(self._reg("ctrl")) == NEAR_END_PMA:
            self.arrive(port, sent.data, bad=sent.poison)
        elif port in self.cable:
            self.arrive(self.cable[port], sent.data, bad=sent.poison)
        else:
            self.wire[port].append(sent)

    def release_tx(self, port: int) -> None:
        """Send what the host has queued on a held port, and stop holding it."""
        self.hold_tx[port] = False
        self._transmit(port)

    def _transmit(self, port: int) -> None:
        if self.hold_tx[port]:
            return
        while self._tx_tail[port] != self._reg("tx_head", port):
            slot = self._tx_tail[port] % SLOTS
            header = FrameHeader.unpack(
                words_to_int(
                    self._tx_header[port][slot * _HEADER_LANES : (slot + 1) * _HEADER_LANES]
                )
            )
            self._tx_tail[port] = (self._tx_tail[port] + 1) % INDEX_WRAP
            if not 0 < header.length <= SLOT_BYTES:
                self._count("tx_bad", port)
                continue
            start = slot * SLOT_BYTES
            data = bytes(self._tx_data[port][start : start + header.length])
            poison = header.poison
            if port == 0 and self._cut(data):
                poison = True
                self._count("preemptions", port)
            elif port == 0:
                data, poison = self.flow_table.send(
                    data, header.stamp, header.ctr, header.flow, poison
                )
            self._line_out(port, SentFrame(data, poison))

    def _cut(self, frame: bytes) -> bool:
        """A hot frame cuts this host frame: only with preempt_en, and when the test says so."""
        preempt = BLOCK.register("ctrl").field("preempt_en").get(self._reg("ctrl"))
        return bool(preempt) and self.cut_host is not None and self.cut_host(frame)

    # Registers

    def _reg(self, name: str, index: int = 0) -> int:
        return self._stored[BLOCK.register(name).address(index)]

    def _count(self, name: str, port: int, by: int = 1, bits: int = 32) -> None:
        self._counts[name, port] = (self._counts.get((name, port), 0) + by) % (1 << bits)

    def _traffic(self, side: str, port: int, frame: bytes, bad: bool) -> None:
        """The port counters, as port_stats counts the stream past the MAC."""
        self._count(f"{side}_frames", port)
        self._count(f"{side}_bytes", port, len(frame), 64)
        if bad:
            self._count(f"{side}_fcs_errors", port)

    def _status(self) -> int:
        lock = sum(int(b) << p for p, b in enumerate(self.block_lock))
        return 0b111 | lock << 4 | 0b11 << 8

    def _csr_read(self, offset: int) -> int:
        if offset not in self._regs:
            raise BusError(f"register offset {offset:#x}: SLVERR")
        reg, index = self._regs[offset]
        if reg.name == "status":
            return self._status()
        if reg.name == "rx_head":
            return self._rx_head[index]
        if reg.name == "tx_tail":
            return self._tx_tail[index]
        if reg.name == "flow_status":
            return int(self._flow_answer[0]) << 1 | len(self.flow_table.flows) << 8
        if reg.name == "flow_rd_lo":
            return self._flow_answer[1] & 0xFFFFFFFF
        if reg.name == "flow_rd_hi":
            return self._flow_answer[1] >> 32
        if reg.name == "retx_head":
            return self.flow_table.retx.head
        if reg.name == "retx_oversize":
            return self.flow_table.retx.oversize
        for half, shift in (("_lo", 0), ("_hi", 32)):
            if reg.name.endswith("_bytes" + half):
                return self._counts.get((reg.name[: -len(half)], index), 0) >> shift & 0xFFFFFFFF
        if all(f.access is Access.RO for f in reg.fields):
            return self._counts.get((reg.name, index), 0)
        return self._stored[offset]

    def _csr_write(self, offset: int, value: int) -> None:
        if offset not in self._regs:
            raise BusError(f"register offset {offset:#x}: SLVERR")
        reg, index = self._regs[offset]
        word = 0
        for f in reg.fields:
            if f.access is Access.RW:
                word = f.put(word, f.get(value))
            elif f.access is Access.CONST:
                word = f.put(word, f.reset)
        if any(f.access is Access.RW for f in reg.fields):
            self._stored[offset] = word
        if reg.name == "tx_head":
            self._transmit(index)
        if reg.name == "flow_go" and value & 1 and self.flow_table.flows:
            cmd = self._reg("flow_cmd")
            self._flow_answer = self.flow_table.command(
                cmd & 3,
                cmd >> 4 & 15,
                cmd >> 8 & 15,
                self._reg("flow_value_lo") | self._reg("flow_value_hi") << 32,
            )

    # Bus

    def _decode(self, address: int) -> tuple[int, int, Ring | None, int]:
        if address % WORD_BYTES:
            raise BusError(f"address {address:#x} is not word aligned")
        w, offset = divmod(address, WINDOW_BYTES)
        if not 0 <= w < WINDOWS:
            raise BusError(f"address {address:#x}: DECERR")
        if w == 0:
            return w, 0, None, offset
        ring = Ring((w - 1) % 4 + 1)
        size = SLOTS * (HEADER_BYTES if ring in (Ring.RX_HEADER, Ring.TX_HEADER) else SLOT_BYTES)
        if offset >= size:
            raise BusError(f"address {address:#x}: past the ring, SLVERR")
        return w, (w - 1) // 4, ring, offset

    def _t2t_offset(self, address: int) -> int | None:
        if self.t2t is None or not T2T_BASE <= address < T2T_BASE + WINDOW_BYTES:
            return None
        return (address - T2T_BASE) % (1 << T2T_BLOCK.address_bits)  # repeats through its window

    @staticmethod
    def _drp_addr(offset: int) -> int:
        """The DRP register at a register-window offset; the DRP repeats every 1 KB."""
        return (offset - SYSMON_BASE) // WORD_BYTES % _DRP_REGS

    def read32(self, address: int) -> int:
        t2t = self._t2t_offset(address)
        if t2t is not None and self.t2t is not None:
            return self.t2t.read32(t2t)
        if self.flow_table.flows and RETX_BASE <= address < RETX_BASE + WINDOW_BYTES:
            at = (address - RETX_BASE) % (
                RETX_SLOTS * RETX_SLOT_BYTES
            )  # repeats through its window
            return int.from_bytes(self.flow_table.retx.data[at : at + 4], "little")
        _, port, ring, offset = self._decode(address)
        if ring is None and offset >= SYSMON_BASE:
            return self.drp.get(self._drp_addr(offset), 0)
        if ring is None:
            return self._csr_read(offset % (1 << BLOCK.address_bits))
        if ring is Ring.RX_DATA:
            return int.from_bytes(self._rx_data[port][offset : offset + 4], "little")
        if ring is Ring.RX_HEADER:
            return self._rx_header[port][offset // 4]
        return 0  # the transmit rings are write-only

    def write32(self, address: int, value: int) -> None:
        if not 0 <= value < 1 << 32:
            raise ValueError(f"{value:#x} is not a 32-bit value")
        t2t = self._t2t_offset(address)
        if t2t is not None and self.t2t is not None:
            return self.t2t.write32(t2t, value)
        _, port, ring, offset = self._decode(address)
        if ring is None and offset >= SYSMON_BASE:
            self.drp[self._drp_addr(offset)] = value & 0xFFFF
        elif ring is None:
            self._csr_write(offset % (1 << BLOCK.address_bits), value)
        elif ring is Ring.TX_DATA:
            self._tx_data[port][offset : offset + 4] = value.to_bytes(4, "little")
        elif ring is Ring.TX_HEADER:
            self._tx_header[port][offset // 4] = value
