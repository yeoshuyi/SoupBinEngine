"""Replay a card-side journal against an independent NIC and trigger model."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path

from sw.apps.t2tlog import log
from sw.hal.csr import Access
from sw.hal.flows import Field, Op
from sw.hal.mock_nic import MockNic
from sw.hal.mock_t2t import GO_DELAY, Bucket, FeedMessage, MockT2t, beat, feed_packet, poison_at
from sw.hal.regmaps.nic import BLOCK as NIC
from sw.hal.regmaps.t2t import BLOCK as T2T
from sw.hal.t2t import T2T_BASE, LogRecord, Reason, Table
from tools.card_replay.journal import Snapshot, read_counts, read_snapshot
from tools.card_replay.timeline import FIRE, MASK, Frame, Mismatch, Placement, Timeline, offset

__all__ = ["Mismatch", "Report", "replay", "seed"]

EXACT = (
    "reason",
    "entry",
    "flow",
    "confirmed",
    "msg_type",
    "order_book_id",
    "sequence",
    "price",
    "quantity",
    "credit",
    "sof",
)
TIMING = ("fire", "order_end", "verdict")
STOPS = {Reason.BUSY, Reason.DEADLINE}
SENT = {Reason.COMMITTED, Reason.POISON_RULE, Reason.POISON_FCS}


def seed(state: Snapshot, now: int) -> MockNic:
    card = MockNic(flows=len(state.flows), t2t=True)
    block = card.t2t
    assert block is not None
    card.cycles = now
    for reg in NIC.registers:
        if reg.name.startswith(("match_", "mask_", "flow_")) and reg.name in state.nic:
            for i, value in enumerate(state.nic[reg.name]):
                card.write32(reg.address(i), value)
    locks = NIC.register("status").field("block_lock").get(state.nic["status"][0])
    card.block_lock = [bool(locks >> i & 1) for i in range(len(card.block_lock))]
    block.locked = card.block_lock.copy()
    for i, flow in enumerate(state.flows):
        for key, value in flow.items():
            card.flow_table.command(Op.WRITE, i, key, value)
        flags = flow[Field.ENABLE]
        card.flow_table.command(Op.OWN, i, 0, flags >> 1)
        card.flow_table.flows[i].wrapped = bool(flags & 8)

    regs = state.t2t
    for reg in T2T.registers:
        if reg.name != "log_tail" and any(f.access == Access.RW for f in reg.fields):
            for i, value in enumerate(regs[reg.name]):
                card.write32(T2T_BASE + reg.address(i), value)
    block.feed_port = regs["feed_port"][0]
    block.banks = deepcopy(state.banks)
    block.active = state.active
    block.credits = state.credits.copy()
    block.outstanding = regs["outstanding"].copy()
    block.counts = regs["count"].copy()
    block.mold_next = state.mold_next
    block.cursor = regs["tbl_cursor"][0]
    block.range_error = bool(regs["tbl_status"][0])
    block.poison_limited = bool(regs["risk_status"][0])
    block.killed = bool(T2T.register("kill").field("killed").get(regs["kill"][0]))
    block.expired = bool(T2T.register("hb").field("expired").get(regs["hb"][0]))
    block.buckets = [Bucket(level, now, regs["bucket_period"][0]) for level in regs["bucket_level"]]
    block.poisons = Bucket()
    return card


def distribution(hist: Counter[int]) -> str:
    if not hist:
        return "n/a"
    total = hist.total()

    def percentile(p: int) -> int:
        count = 0
        for delta in sorted(hist):
            count += hist[delta]
            if count * 100 >= p * total:
                return delta
        raise AssertionError("empty distribution")

    return f"{min(hist)}/{percentile(50)}/{percentile(99)}/{max(hist)}"


@dataclass
class Report:
    frames: int
    offset: int
    offsets: Counter[int]
    tolerance: int
    matched: int = 0
    straddles: int = 0
    boundaries: list[str] = field(default_factory=list)
    timing: dict[str, Counter[int]] = field(default_factory=lambda: {k: Counter() for k in TIMING})

    @property
    def samples(self) -> int:
        return self.offsets.total()

    def calibration(self) -> str:
        errors = Counter({d - self.offset: n for d, n in self.offsets.items()})
        return (
            f"c={self.offset} samples={self.samples} sof-ts_sof min/p50/p99/max="
            f"{distribution(self.offsets)} residual min/p50/p99/max={distribution(errors)} "
            f"T={self.tolerance} cycles"
        )

    def lines(self) -> list[str]:
        return [
            f"replay frames={self.frames} {self.calibration()}",
            f"replay matched={self.matched} mismatches=0 "
            f"straddles={self.straddles} boundaries={len(self.boundaries)}",
            *(
                f"replay {name} card-model min/p50/p99/max={distribution(hist)}"
                for name, hist in self.timing.items()
            ),
            *(f"replay boundary {line}" for line in self.boundaries),
            "replay counters=32/32 LOG_DROP=0",
            "replay PASS",
        ]


def difference(index: int, card: LogRecord, model: LogRecord, tolerance: int) -> None:
    for key in (*EXACT, *TIMING):
        a, b = getattr(card, key), getattr(model, key)
        if a == b or (key in TIMING and abs(a - b) <= tolerance):
            continue
        if key == "reason":
            a, b = a.name, b.name
        raise Mismatch(f"record {index + 1} sequence={model.sequence} {key} card={a} model={b}")


class Replay:
    def __init__(
        self, state: Snapshot, timeline: Timeline, rows: list[LogRecord], tolerance: int
    ) -> None:
        self.timeline = timeline
        self.rows = rows
        self.timed = {
            (r.sof, r.sequence): r
            for r in rows
            if tolerance and r.msg_type and r.reason in STOPS | SENT
        }
        self.timed_frames = {sof for sof, _ in self.timed}
        self.report = Report(len(timeline.frames), timeline.offset, timeline.offsets, tolerance)
        for delta in timeline.offsets:
            if abs(delta - timeline.offset) > tolerance:
                raise Mismatch(f"sof-ts_sof={delta} outside tolerance, {self.report.calibration()}")
        first = timeline.frames[0].sof if timeline.frames else 0
        self.nic = seed(state, min(first, min(timeline.dates.values(), default=first)))
        assert self.nic.t2t is not None
        self.block: MockT2t = self.nic.t2t
        self.block.observer = self.observe
        self.records: list[LogRecord] = []
        self.index = 0
        self.end_shift = 0

    def copy(self) -> Replay:
        # Input and reference records are immutable for the duration of a replay.
        shared = (self.timeline, self.rows, self.timed, self.timed_frames)
        return deepcopy(self, {id(value): value for value in shared})

    def observe(self, row: LogRecord, sent: int | None) -> None:
        self.records.append(row)

    def compare(self) -> None:
        for model in self.records:
            i = self.report.matched
            if i >= len(self.rows):
                raise Mismatch(
                    f"missing card record {i + 1} sequence={model.sequence} {model.reason.name}"
                )
            card = self.rows[i]
            difference(i, card, model, self.report.tolerance)
            if model.reason in SENT:
                self.end_shift = card.order_end - model.order_end
            for key in TIMING:
                self.report.timing[key][getattr(card, key) - getattr(model, key)] += 1
            self.report.matched += 1
        self.records.clear()

    def settle(self, until: int) -> None:
        if self.block.pending:
            self.nic.cycles = max(self.nic.cycles, min(until, self.block.pending[-1][0]))
            self.nic.read32(T2T_BASE)

    def write(self, p: Placement, *, split_end: int | None = None) -> None:
        if p.stamp is not None:
            frames = self.timeline.frames
            if split_end is not None:
                low, high = self.nic.cycles, split_end
            else:
                # A TCP segment can fall inside a feed bracket. A dated strobe
                # belongs on its actual side of that segment.
                while self.index < len(frames):
                    frame = frames[self.index]
                    if frame.positions or frame.sof >= p.stamp:
                        break
                    self.advance(self.index + 1)
                low = self.nic.cycles if self.index else 0
                high = frames[self.index].sof if self.index < len(frames) else 2**64 - 1
            if not low <= p.stamp <= high:
                event = "host fire" if offset(p.write) == FIRE else "WATCHDOG kick"
                raise Mismatch(f"{event} at {p.stamp} outside [{low}, {high}]")
            self.nic.cycles = p.stamp
        before, after = p.write.before, p.write.after
        if before is not None and after is not None:
            actual = self.block.mold_next & MASK
            if (actual - before) & MASK > (after - before) & MASK:
                raise Mismatch(f"write bracket {before}..{after} at model position {actual}")
        self.nic.write32(p.write.address, p.write.value)

    def _receive(self, frame: Frame, split: tuple[int, Placement] | None) -> None:
        nic = self.nic
        nic.cycles = frame.sof
        applied = False
        if split is not None:
            position, placement = split

            def after(msg: FeedMessage) -> None:
                nonlocal applied
                if (msg.seq + 1) & MASK == position:
                    end = nic.cycles
                    nic.cycles = frame.sof + beat(msg.end)
                    # The next message boundary closes this interval, even in frame zero.
                    packet = feed_packet(frame.rx.data)
                    assert packet is not None
                    following = packet.messages[msg.seq + 1 - packet.sequence]
                    self.write(placement, split_end=frame.sof + beat(following.end))
                    applied = True
                    nic.cycles = end

            self.block.after_message = after
        nic.arrive(0, frame.rx.data, bad=frame.rx.bad)
        self.block.after_message = None
        if split is not None and not applied:
            raise Mismatch(f"split write did not run at position {split[0]}")
        self.index += 1
        frames = self.timeline.frames
        self.settle(frames[self.index].sof - 1 if self.index < len(frames) else 2**64 - 1)
        # Only the trigger consumes these frames. Bound the state copied on a straddle.
        nic.hot[0].clear()
        nic.wire[0].clear()
        self.block.decisions = {d for d in self.block.decisions if d >= nic.cycles}

    def receive(self, frame: Frame, split: tuple[int, Placement] | None) -> None:
        if frame.sof not in self.timed_frames:
            self._receive(frame, split)
            return
        packet = feed_packet(frame.rx.data)
        if not packet:
            self._receive(frame, split)
            return
        # A stop may be logged before a previous order's commit. Capture the last
        # busy cycle at decision time, independently of the order of the log.
        saved = deepcopy(self.nic, {id(self): self})
        prev: dict[int, int] = {}

        def remember(at: int, deciding: int) -> int:
            prev[at] = self.block.busy_until
            return 0

        self.block.extra_delay = remember
        self._receive(frame, split)
        self.block.extra_delay = None
        for msg in packet.messages:
            card = self.timed.get((frame.sof, msg.seq))
            model = next(
                (
                    r
                    for r in self.records
                    if r.msg_type and r.sof == frame.sof and r.sequence == msg.seq
                ),
                None,
            )
            if card is None or model is None or card.reason == model.reason or msg.at not in prev:
                continue
            if not ({card.reason, model.reason} & STOPS and {card.reason, model.reason} & SENT):
                continue
            stop = card.reason if card.reason in STOPS else model.reason
            if stop == Reason.BUSY:
                if prev[msg.at] < 0:
                    continue
                slack = model.sof + model.fire - GO_DELAY - prev[msg.at]
            else:
                length = self.block.banks[self.block.active][Table.HEADERS][model.flow][12]
                margin = (
                    T2T.register("ctrl")
                    .field("deadline_margin")
                    .get(self.nic.read32(T2T_BASE + T2T.register("ctrl").offset))
                )
                slack = poison_at(model.fire, length) - model.verdict - margin
            if abs(slack) > self.report.tolerance:
                continue
            self.retry(saved, frame, split, msg, card, model, stop, slack)
            break

    def retry(
        self,
        saved: MockNic,
        frame: Frame,
        split: tuple[int, Placement] | None,
        msg: FeedMessage,
        card: LogRecord,
        model: LogRecord,
        stop: Reason,
        slack: int,
    ) -> None:
        # The delay can change a send into a stop or vice versa. Nothing else
        # in the decision or the original timing comparison gets a waiver.
        i = self.report.matched + self.records.index(model)
        credit = (
            model.credit
            + int(model.reason == Reason.COMMITTED)
            - int(card.reason == Reason.COMMITTED)
        )
        difference(
            i, card, replace(model, reason=card.reason, credit=credit), self.report.tolerance
        )
        # A prior commit can have arrived during this frame, before compare().
        previous_shift = self.end_shift
        for n, prior in enumerate(self.records, self.report.matched):
            if n >= i or n >= len(self.rows):
                break
            if prior.reason in SENT:
                previous_shift = self.rows[n].order_end - prior.order_end
        self.nic = saved
        assert saved.t2t is not None
        self.block = saved.t2t
        self.records.clear()
        self.index -= 1
        delay = card.fire - model.fire
        self.block.extra_delay = lambda at, deciding: delay if at == msg.at else 0
        self.block.verdict_delay = card.verdict - model.verdict
        self._receive(frame, split)
        self.block.extra_delay = None
        self.block.verdict_delay = 0
        mode = "retry"
        for j, row in enumerate(self.records):
            if row.sequence != msg.seq or not row.msg_type or row.sof != frame.sof:
                continue
            if row.reason != card.reason:
                # Neither hook changes the predicted deadline or the phase
                # of the TX gearbox. Require the measured shift to cross it.
                if stop == Reason.BUSY:
                    stopped = slack + delay - previous_shift <= 0
                else:
                    shift = card.order_end - model.order_end - (card.verdict - model.verdict)
                    stopped = slack + shift < 0
                if row.reason != model.reason or stopped != (card.reason == stop):
                    return
                self.resync(card, row)
                mode = "resync"
            else:
                difference(i, card, row, self.report.tolerance)
            # Keep the raw card-minus-model distribution, before any correction.
            self.records[j] = replace(model, reason=card.reason, credit=credit)
            self.report.boundaries.append(
                f"sequence={msg.seq} {stop.name} slack={slack} card={card.reason.name} "
                f"model={model.reason.name} {mode}"
            )
            return

    def resync(self, card: LogRecord, model: LogRecord) -> None:
        b = self.block
        b.credits[card.entry] = card.credit
        delta = int(card.reason == Reason.COMMITTED) - int(model.reason == Reason.COMMITTED)
        b.outstanding[card.flow] = min(255, max(0, b.outstanding[card.flow] + delta))
        for reason, change in (
            (model.reason, -1),
            (card.reason, 1),
            (Reason.FIRED, 1 if card.reason in SENT else -1),
        ):
            b.counts[reason] = (b.counts[reason] + change) & MASK

    def advance(self, end: int, split: tuple[int, Placement] | None = None) -> None:
        while self.index < end:
            frame = self.timeline.frames[self.index]
            self.receive(frame, split if self.index + 1 == end else None)
            self.compare()

    def straddle(self, p: Placement) -> Replay:
        w = p.write
        assert w.before is not None and w.after is not None
        errors = []
        for step in range(((w.after - w.before) & MASK) + 1):
            position = (w.before + step) & MASK
            at = self.timeline.positions.get(position)
            if at is None:
                continue
            trial = self.copy()
            try:
                if at > p.first and position != self.timeline.frames[at - 1].positions[-1]:
                    trial.advance(at, (position, p))
                else:
                    trial.advance(at)
                    trial.write(p)
                    trial.compare()
                trial.advance(p.last)
                i = trial.report.matched
                if (
                    i < len(self.rows)
                    and self.rows[i].msg_type
                    and any(
                        f.sof == self.rows[i].sof for f in self.timeline.frames[p.first : p.last]
                    )
                ):
                    raise Mismatch(f"missing model record {i + 1}")
            except Mismatch as exc:
                errors.append(str(exc))
                continue
            trial.report.straddles += 1
            return trial
        detail = ", ".join(dict.fromkeys(errors))
        raise Mismatch(f"straddle {w.before}..{w.after} no match, {detail}")

    def finish(self) -> None:
        self.advance(len(self.timeline.frames))
        self.settle(2**64 - 1)
        # No end timestamp is recorded. A final expiry is itself evidence
        # that the clock reached that cycle, even if the feed stayed quiet.
        if self.timeline.last_expiry >= self.nic.cycles:
            self.nic.cycles = self.timeline.last_expiry
            self.nic.read32(T2T_BASE)
        self.compare()
        if self.report.matched < len(self.rows):
            raise Mismatch(f"missing model record {self.report.matched + 1}")


def replay(directory: Path, tolerance: int = 0, *, offset: int | None = None) -> Report:
    if tolerance < 0:
        raise ValueError("tolerance must be non-negative")
    state = read_snapshot(directory / "snapshot.bin")
    end = read_counts(directory / "end.bin")
    start = state.t2t["count"]
    if end[Reason.LOG_DROP] != start[Reason.LOG_DROP]:
        raise Mismatch("LOG_DROP increased during recording")
    rows = list(log.records(directory / "records.bin"))
    timeline = Timeline(directory, state, rows, offset)
    run = Replay(state, timeline, rows, tolerance)
    for p in timeline.writes():
        run.advance(p.first)
        if p.first != p.last:
            run = run.straddle(p)
        else:
            run.write(p)
            run.compare()
    run.finish()
    for i, (a, b) in enumerate(zip(end, run.block.counts, strict=True)):
        # The observer sees every decision, even when the unused model ring fills.
        if i != Reason.LOG_DROP and a != b:
            key = Reason(i).name if i in Reason else str(i)
            raise Mismatch(
                f"counter {key} card={(a - start[i]) & MASK} model={(b - start[i]) & MASK}"
            )
    return run.report
