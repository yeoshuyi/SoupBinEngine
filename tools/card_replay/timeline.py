"""Locate bus writes and receive frames in the trigger's time base."""

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from statistics import median

from sw.hal.mock_t2t import feed_packet
from sw.hal.nic import RxFrame
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import ALL_ENTRIES, T2T_BASE, LogRecord, Reason
from tools.card_replay.journal import Snapshot, Write, read_frames, read_writes

MASK = (1 << 32) - 1
# A host stall between the two bracket reads, in a burst of feed messages, can widen a bracket
# to several messages: an hour on the board saw nine. Every candidate must still reproduce the
# card's records, so a wider limit only costs replay time.
MAX_CANDIDATES = 64
HB = BLOCK.register("hb").offset
TIMEOUT = BLOCK.register("hb_timeout").offset
FIRE = BLOCK.register("fire").offset
TAIL = BLOCK.register("log_tail").offset


class Mismatch(ValueError):
    """The journal cannot be explained by the model."""


def offset(write: Write) -> int:
    if write.address < T2T_BASE:
        return -1
    return (write.address - T2T_BASE) % (1 << BLOCK.address_bits)


@dataclass(frozen=True)
class Frame:
    rx: RxFrame
    sof: int
    # Positions reached after individual messages. Only a straddle can split a packet.
    positions: tuple[int, ...]


@dataclass(frozen=True)
class Placement:
    write: Write
    first: int
    last: int
    stamp: int | None = None


def _stamps(rows: list[LogRecord]) -> dict[tuple[int, bool], list[int]]:
    # A duplicate has its own start time, even when the original didn't trigger.
    # A gap and a trigger can also share one message.
    stamps: dict[tuple[int, bool], list[int]] = {}
    for row in reversed(rows):
        duplicate = row.reason == Reason.MOLD_DUPLICATE
        if row.msg_type or row.reason == Reason.MOLD_GAP or duplicate:
            times = stamps.setdefault((row.sequence, duplicate), [])
            if not times or times[-1] != row.sof:
                times.append(row.sof)
    return stamps


class Timeline:
    def __init__(
        self, directory: Path, state: Snapshot, rows: list[LogRecord], offset: int | None = None
    ) -> None:
        self.path = directory / "writes.bin"
        self.positions = {state.mold_next & MASK: 0}
        self.frames: list[Frame] = []
        stamps = _stamps(rows)
        samples: list[int] = []
        undated: list[int] = []
        current = state.mold_next
        for rx in read_frames(directory / "frames.bin"):
            packet = feed_packet(rx.data)
            positions: list[int] = []
            joined: list[int] = []
            if packet is not None:
                for msg in packet.messages:
                    duplicate = msg.seq < current
                    if times := stamps.get((msg.seq, duplicate)):
                        joined.append(times.pop())
                    if not duplicate:
                        current = msg.seq + 1
                        positions.append(current & MASK)
                if not packet.count and packet.sequence > current:
                    current = packet.sequence
                    positions.append(current & MASK)
                    if times := stamps.get((current, False)):
                        joined.append(times.pop())
                for pos in positions:
                    self.positions[pos] = len(self.frames) + 1
            if joined:
                # Multiple decisions in one packet share a single RX timestamp.
                sof = joined[0]
                if any(stamp != sof for stamp in joined):
                    raise Mismatch(f"inconsistent sof within frame {len(self.frames) + 1}")
                samples.append(sof - rx.ts_sof)
            else:
                sof = rx.ts_sof
                undated.append(len(self.frames))
            self.frames.append(Frame(rx, sof, tuple(positions)))
        if offset is None:
            offset = round(median(samples)) if len(samples) >= 2 else 0
        self.offset = offset
        self.offsets = Counter(samples)
        if self.offset:
            for i in undated:
                frame = self.frames[i]
                self.frames[i] = Frame(frame.rx, frame.sof + self.offset, frame.positions)
        # A pending order can complete at any point between two frames. Stop
        # advancing early if the host accessed the block in that interval.
        self.settle_until = [f.sof - 1 for f in self.frames[1:]] + [2**64 - 1]
        # Only all-entry events date kicks. Stopped triggers also say WATCHDOG.
        expiries = [r.sof for r in rows if r.reason == Reason.WATCHDOG and r.entry == ALL_ENTRIES]
        self.last_expiry = max(expiries, default=0)
        first = next(read_writes(self.path), None)
        self.dates: dict[int, int] = {}
        if state.cycle is not None and (first is None or first.cycle is not None):
            self.start = state.cycle
            self._model_times()
            return
        if first is not None and first.cycle is not None:
            self.start = first.cycle
            self._model_times()
        else:
            self.dates = self._dates(rows, state, expiries)
            self.start = min(self.dates.values(), default=self.frames[0].sof if self.frames else 0)
        if self.frames:
            self.start = min(self.start, self.frames[0].sof)

    def index(self, position: int) -> int:
        if position not in self.positions:
            raise Mismatch(f"mold_next={position} absent from captured feed")
        return self.positions[position]

    def _model_times(self) -> None:
        """Never settle a pending order past the first write after a frame, including TCP."""
        i = 0
        last = self.start
        for w in read_writes(self.path):
            assert w.cycle is not None
            if w.cycle < last:
                raise Mismatch(f"model write at {w.cycle} precedes previous write at {last}")
            last = w.cycle
            before = i
            while i < len(self.frames) and self.frames[i].sof < w.cycle:
                i += 1
            if i > before:
                self.settle_until[i - 1] = w.cycle

    def _dates(self, rows: list[LogRecord], state: Snapshot, expiries: list[int]) -> dict[int, int]:
        """Infer timing for buses without a cycle counter."""
        timeout = state.t2t["hb_timeout"][0]
        wrap = 2 * BLOCK.register("geometry").field("log_records").get(state.t2t["geometry"][0])
        tail = state.t2t["log_tail"][0]
        drained = -((state.t2t["log_head"][0] - tail) % wrap)
        batch = 0
        fires = iter(r.sof for r in rows if not r.msg_type and r.order_end)
        dates: dict[int, int] = {}
        kicks: list[tuple[int, int, int]] = []
        for n, w in enumerate(read_writes(self.path)):
            reg = offset(w)
            if reg == TAIL:
                # The console drains after processing the batch. If the next
                # record still belongs to this batch, the order was in
                # flight through the writes preceding this drain.
                drained += (w.value - tail) % wrap
                tail = w.value
                if (
                    batch
                    and 0 <= drained < len(rows)
                    and rows[drained].msg_type
                    and rows[drained].sof <= self.frames[batch - 1].sof
                ):
                    self.settle_until[batch - 1] = self.frames[batch - 1].sof
                batch = 0
            if w.before is None:
                continue
            batch = self.index(w.before)
            if reg == FIRE:
                stamp = next(fires, None)
                if stamp is None:
                    raise Mismatch("missing host fire record")
                dates[n] = stamp
            if reg == TIMEOUT or (reg == HB and w.value & 1):
                if reg == TIMEOUT:
                    timeout = w.value
                kicks.append((n, batch, timeout))
        for expiry in expiries:
            for n, i, period in reversed(kicks):
                start = self.frames[i - 1].sof if i else 0
                if period and start <= expiry - period and n not in dates:
                    dates[n] = expiry - period
                    break
            else:
                raise Mismatch(f"WATCHDOG sof={expiry} has no possible kick")
        # Several kicks can share a feed position during a quiet interval.
        # Keep the first at frame end and space the rest before the next feed.
        for i, group in groupby(kicks, key=lambda kick: kick[1]):
            indices = [n for n, _, _ in group]
            if not i or len(indices) < 2 or any(n in dates for n in indices):
                continue
            start = self.frames[i - 1].sof
            for frame in range(i, len(self.frames)):
                if not self.frames[frame].positions:
                    continue
                end = self.frames[frame].sof
                for j, n in enumerate(indices[1:], 1):
                    dates[n] = start + (end - start) * j // len(indices)
                break
        return dates

    def writes(self) -> Iterator[Placement]:
        cursor = 0
        for n, w in enumerate(read_writes(self.path)):
            if offset(w) == TAIL:
                continue
            if w.cycle is not None:
                while cursor < len(self.frames) and self.frames[cursor].sof < w.cycle:
                    cursor += 1
                yield Placement(w, cursor, cursor, w.cycle)
                continue
            if w.before is None or w.after is None:
                yield Placement(w, cursor, cursor)
                continue
            count = ((w.after - w.before) & MASK) + 1
            if count > MAX_CANDIDATES:
                raise Mismatch(f"straddle {w.before}..{w.after} has {count} candidates")
            first, last = self.index(w.before), self.index(w.after)
            if (
                w.before != w.after
                and first > cursor
                and self.frames[first - 1].positions[-1] != w.before
            ):
                first -= 1
            if first < cursor or last < first:
                raise Mismatch(f"out-of-order bracket {w.before}..{w.after}")
            yield Placement(w, first, last, self.dates.get(n))
            cursor = last
