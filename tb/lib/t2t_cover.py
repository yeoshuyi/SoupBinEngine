"""Trigger coverage from a quiet interval's records, feed bytes and host strobes.

Each slice has its own gate. YAML cell names include only the axes of the cross,
so summing files combines the shared host, lane and event bins across runs.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from itertools import count
from pathlib import Path

import yaml
from cocotb_coverage.coverage import CoverCross, CoverPoint  # type: ignore[import-untyped]

from sw.flow.packet import FIN, RST, parse_segment
from sw.hal.mock_t2t import GO_DELAY, FeedMessage, busy_end, feed_packet, poison_at, tap_fields
from sw.hal.t2t import HEADER_BYTES, TAPS, LogRecord, Reason
from sw.proto import soupbintcp
from tb.lib.trig_feed import MARGIN, ORDER_BOOK_STATE, ORDER_LENGTHS, TYPE_MASKS, Slice

# (cross, full YAML cell name, reason for exclusion). Every cell is reachable.
ign_bins: list[tuple[str, str, str]] = []

_GATES = (
    Reason.KILL,
    Reason.WATCHDOG,
    Reason.DISARMED,
    Reason.NOT_OWNED,
    Reason.BAD_TEMPLATE,
    Reason.OUTSTANDING,
    Reason.BUCKET,
    Reason.POISON_RATE,
)
_SENT = (Reason.COMMITTED, Reason.POISON_FCS, Reason.POISON_RULE)
_DEADLINE = ("<=-2", "-1", "0", "+1", ">=2")
_BUSY = ("<=-1", "0", "+1", ">=2")
_NAMES = count()  # cocotb-coverage interns points and crosses process-wide


class _Cross:
    def __init__(self, name: str, *axes: Sequence[str]) -> None:
        self.name = name
        root = f"t2t{next(_NAMES)}.{name}"
        points = [f"{root}.axis{i}" for i in range(len(axes))]

        def axis(i: int) -> Callable[[tuple[str, ...]], str]:
            return lambda values: values[i]

        decorators = [
            CoverPoint(p, bins=bins, xf=axis(i))
            for i, (p, bins) in enumerate(zip(points, axes, strict=True))
        ]
        self.cross = CoverCross(
            f"{root}.cells",
            items=points,
            ign_bins=[tuple(cell.split()) for x, cell, _ in ign_bins if x == name],
        )
        sample = self.cross(lambda values: None)
        for point in decorators:
            sample = point(sample)
        self.sample: Callable[[tuple[str, ...]], None] = sample

    def __call__(self, *values: str) -> None:
        # A hit on an excluded cell must fail even though CoverCross silently skips it.
        assert values in self.cross.detailed_coverage, f"{self.name} unexpected cell {values}"
        self.sample(values)

    def hits(self) -> dict[str, int]:
        return {" ".join(cell): hits for cell, hits in self.cross.detailed_coverage.items()}


def _crosses(part: Slice) -> dict[str, _Cross]:
    mode, lane = part.mode, f"lane{part.lane}"
    rule = "RULE_MISS" if part.confirmed else "POISON_RULE"
    outcomes = ("COMMITTED", "POISON_FCS", rule, "DEADLINE", "BUSY", "NO_CREDIT")
    positions = ("first", *(f"later{i}" for i in range(8)))
    gates = [f"{source}/{g.name}" for source in (mode, "host") for g in _GATES]
    events = [f"{lane}/{e}" for e in ("MOLD_GAP", "MOLD_DUPLICATE", "heartbeat", "O9", "O29")]
    return {
        "X1": _Cross("X1", [mode], [lane], "AECDP", positions, outcomes),
        "X2": _Cross("X2", [mode], [lane], ["first", "later"], _DEADLINE),
        "X3": _Cross("X3", [mode], [lane], _BUSY),
        "X4": _Cross("X4", [*gates, "host/COMMITTED", "host/BUSY"]),
        "X5": _Cross("X5", [*events, "DISARM_LINK", "rst", "fin", "eos"]),
        "X6": _Cross("X6", [lane], ["untapped", "unarmed", "masked"]),
        "X7": _Cross("X7", ["decision", "go", "in_flight"]),
    }


def _decision(r: LogRecord) -> int:
    return r.sof + r.fire - (GO_DELAY if r.msg_type else 0)


class Coverage:
    def __init__(
        self,
        lengths: Sequence[int] = ORDER_LENGTHS,
        margin: int = MARGIN,
        masks: Mapping[int, int] = TYPE_MASKS,
    ) -> None:
        self.lengths, self.margin, self.masks = lengths, margin, masks
        self.slices: dict[Slice, dict[str, _Cross]] = {}

    def _slice(self, part: Slice) -> dict[str, _Cross]:
        if part not in self.slices:
            self.slices[part] = _crosses(part)
        return self.slices[part]

    def hits(self, part: Slice) -> dict[str, dict[str, int]]:
        return {name: cross.hits() for name, cross in self._slice(part).items()}

    def closed(self, part: Slice) -> None:
        missing = [
            f"{name} {cell}"
            for name, cells in self.hits(part).items()
            for cell, n in cells.items()
            if not n
        ]
        if missing:
            raise AssertionError(f"{part} missing\n" + "\n".join(missing))

    def dump(self, part: Slice, build: Path) -> Path:
        build.mkdir(parents=True, exist_ok=True)
        path = build / f"coverage-{part.mode}-lane{part.lane}.yaml"
        path.write_text(yaml.safe_dump(self.hits(part), sort_keys=False))
        return path

    def sample(
        self,
        part: Slice,
        records: Sequence[LogRecord],
        *,
        data: bytes,
        orders: int,
        host_at: int | None = None,
        order_rx: bytes = b"",
    ) -> None:
        """One feed frame and its overlapping host fire, or an isolated disarm.
        host_at is the write strobe relative to sof, before any arbitration delay.
        """
        x = self._slice(part)
        lane = f"lane{part.lane}"
        packet = feed_packet(data)
        messages = {m.seq: m for m in packet.messages} if packet else {}
        if not records and not orders:
            self._silent(x["X6"], lane, data, messages.values())
        for r in records:
            if not r.order_end:
                self._event(x["X5"], lane, r, messages, order_rx)

        # A stop is often logged before the earlier order commits.
        attempts = sorted((r for r in records if r.order_end), key=_decision)
        host = next((r for r in attempts if not r.msg_type), None)
        # BAD_TEMPLATE from the stamper occupies the line. A feed match has a
        # valid CAM row, so only a length <= HEADER_BYTES can stop it at that
        # gate. The single host fire can name an invalid row, so use the wire count.
        sent_orders = {
            r
            for r in attempts
            if r.reason in _SENT
            or (
                r.reason == Reason.BAD_TEMPLATE
                and r.msg_type
                and self.lengths[r.flow] > HEADER_BYTES
            )
        }
        if host and host.reason == Reason.BAD_TEMPLATE and orders > len(sent_orders):
            sent_orders.add(host)
        busy_until = None
        for r in attempts:
            reason = r.reason
            sent = r in sent_orders
            if (reason in _GATES and not sent) or (
                not r.msg_type and reason in (Reason.COMMITTED, Reason.BUSY)
            ):
                source = part.mode if r.msg_type else "host"
                x["X4"](f"{source}/{reason.name}")
            if r.msg_type:
                at = messages[r.sequence].at
                assert data[at] == r.msg_type and r.confirmed == part.confirmed
                self._trigger(part, r, at, busy_until, sent)
                if host is not None and host_at is not None:
                    self._collision(x["X7"], r, host_at, sent)
            if sent:
                busy_until = r.sof + busy_end(r.fire, self.lengths[r.flow], host=not r.msg_type)

    def _trigger(
        self, part: Slice, r: LogRecord, at: int, busy_until: int | None, sent: bool
    ) -> None:
        x = self._slice(part)
        mode, lane = part.mode, f"lane{part.lane}"
        if r.reason not in _GATES:
            pos = "first" if at == 64 else f"later{at % 8}"
            x["X1"](mode, lane, chr(r.msg_type), pos, r.reason.name)
        # Only count a boundary if the decision reached that gate.
        if not sent and r.reason not in (Reason.DEADLINE, Reason.BUSY):
            return
        if busy_until is not None:
            slack = _decision(r) - busy_until
            if slack <= 0:
                assert r.reason == Reason.BUSY, f"BUSY slack {slack}: {r}"
            x["X3"](mode, lane, _BUSY[max(-1, min(slack, 2)) + 1])
        if r.reason != Reason.BUSY:
            slack = poison_at(r.fire, self.lengths[r.flow]) - r.verdict - self.margin
            if slack < 0:
                assert r.reason == Reason.DEADLINE, f"DEADLINE slack {slack}: {r}"
            x["X2"](
                mode, lane, "first" if at == 64 else "later", _DEADLINE[max(-2, min(slack, 2)) + 2]
            )

    @staticmethod
    def _collision(cross: _Cross, r: LogRecord, host_at: int, sent: bool) -> None:
        if host_at == r.fire - GO_DELAY:
            cross("decision")
        elif sent and host_at == r.fire:
            cross("go")
        elif sent and r.fire < host_at <= r.order_end:
            cross("in_flight")

    def _silent(
        self, cross: _Cross, lane: str, data: bytes, messages: Iterable[FeedMessage]
    ) -> None:
        for m in messages:
            if m.at == m.end or data[m.at] == ORDER_BOOK_STATE:
                continue
            if data[m.at] not in TAPS:
                cross(lane, "untapped")
            elif fields := tap_fields(data[: m.end], m.at):
                mask = self.masks.get(fields[0])
                if mask is None:
                    cross(lane, "unarmed")
                elif not mask & (1 << TAPS[data[m.at]].bit):
                    cross(lane, "masked")

    @staticmethod
    def _event(
        cross: _Cross, lane: str, r: LogRecord, messages: Mapping[int, FeedMessage], order_rx: bytes
    ) -> None:
        if r.reason in (Reason.MOLD_GAP, Reason.MOLD_DUPLICATE):
            event = r.reason.name if messages else "heartbeat"
            cross(f"{lane}/{event}")
        elif r.reason == Reason.DISARM_STATE:
            m = messages[r.sequence]
            cross(f"{lane}/O{m.end - m.at}")
        elif r.reason == Reason.DISARM_LINK:
            cross("DISARM_LINK")
        elif r.reason == Reason.DISARM_SESSION:
            segment = parse_segment(order_rx)
            if segment.flags & RST:
                cross("rst")
            elif segment.flags & FIN:
                cross("fin")
            else:
                assert segment.payload == soupbintcp.encode("end_of_session")
                cross("eos")
