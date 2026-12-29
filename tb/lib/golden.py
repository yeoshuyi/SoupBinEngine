"""The golden reference for the trading block: from a table image and a stream of feed frames and
host events, the orders the card should send and why it sends nothing for the rest
(docs/t2t.md, "Golden reference").

It holds no model of its own. The image is written into `MockNic(t2t=True)` by the host's own
driver and rule-set compiler, the stream is played into it, and what the model does is collected.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, fields
from enum import Enum
from itertools import islice
from pathlib import Path
from typing import Any, Literal

import yaml

from sw.apps.t2tctl.control import Controller
from sw.apps.t2tctl.image import Card, compile_image, validate
from sw.apps.t2tctl.ruleset import RuleSet
from sw.apps.t2tsession.session import TOKEN
from sw.flow.packet import ACK, FIN, PSH, RST, Segment, build_segment
from sw.hal.csr import CsrBus
from sw.hal.flows import Flow, FlowTag
from sw.hal.mock_nic import MockNic, SentFrame
from sw.hal.mock_t2t import GO_DELAY, busy_end, feed_packet, poison_at
from sw.hal.nic import Nic
from sw.hal.t2t import LogRecord, Reason, T2t, Table
from sw.pktio import pcap
from sw.pktio.profile import ORDER_PORT, Profile, apply_port_roles
from sw.proto import soupbintcp

CLOCK_HZ = 161_132_812.5  # the card's time base: 10.3125 Gb/s over 64 bits
EXCHANGE_MAC = bytes.fromhex("b49691000001")
SETTLE = 256  # cycles past the stream's end, longer than any order takes to its last beat
HOST_PAYLOAD = soupbintcp.encode("client_heartbeat")


class GoldenError(ValueError):
    pass


# The table image


@dataclass(frozen=True)
class FlowImage:
    """A TCP connection handed to the card; its addresses come from the lab profile."""

    flow: int
    seq: int = 1000
    ack: int = 5000
    ip_id: int = 1
    token: int = 1  # of the next order the card sends


@dataclass(frozen=True)
class FeedImage:
    port: int = Profile.feed_port
    group: str = Profile.feed_group
    udp_port: int = Profile.feed_udp_port


@dataclass(frozen=True)
class TableImage:
    """Everything the host programs before the feed starts. Rule i of `rules` is CAM entry i and
    template slot i; its globals are the block's risk settings."""

    flows: tuple[FlowImage, ...]
    rules: RuleSet
    feed: FeedImage = field(default_factory=FeedImage)
    preempt: bool = False  # a hot frame may cut a host frame on the order port

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TableImage:
        """From the YAML form: flows, rules, globals, feed, preempt."""
        unknown = set(data) - {"flows", "rules", "globals", "feed", "preempt"}
        if unknown:
            raise GoldenError(f"image: unknown keys {', '.join(sorted(unknown))}")
        preempt = data.get("preempt", False)
        if type(preempt) is not bool:
            raise GoldenError(f"image: preempt must be true or false, not {preempt!r}")
        rules = {k: data[k] for k in ("rules", "globals") if k in data}
        return cls(
            flows=tuple(_strict(FlowImage, f) for f in data.get("flows", ())),
            rules=RuleSet.from_dict(rules),
            feed=_strict(FeedImage, data.get("feed", {})),
            preempt=preempt,
        )

    def profile(self) -> Profile:
        return Profile(
            feed_port=self.feed.port, feed_group=self.feed.group, feed_udp_port=self.feed.udp_port
        )

    def flow(self, index: int) -> FlowImage:
        for f in self.flows:
            if f.flow == index:
                return f
        raise GoldenError(f"the image has no flow {index}")


def _strict[T: (FlowImage, FeedImage)](cls: type[T], data: dict[str, Any]) -> T:
    types = {f.name: str if f.name == "group" else int for f in fields(cls)}
    for name, value in data.items():
        if name not in types or type(value) is not types[name]:
            raise GoldenError(f"{cls.__name__}: bad key or value {name}: {value!r}")
    return cls(**data)


def load_image(path: Path) -> TableImage:
    return TableImage.from_dict(yaml.safe_load(path.read_text()))


def _ip(text: str) -> int:
    return int(ipaddress.IPv4Address(text))


def _to_exchange(profile: Profile, flow: int, flags: int, payload: bytes) -> bytes:
    """A frame of the flow with the fields the card stamps left zero."""
    return build_segment(
        Segment(
            profile.card_mac, EXCHANGE_MAC, profile.card_ip, profile.exchange_ip,
            profile.local_ports[flow], profile.session_ports[flow], 0, 0, flags, payload,
        )
    )  # fmt: skip


def _order_frame(profile: Profile, flow: int, packet: bytes) -> bytes:
    """A rule's Enter Order as the template holds it: the token's digits zero."""
    at, width = TOKEN.offset, TOKEN.width
    return _to_exchange(profile, flow, PSH | ACK, packet[:at] + bytes(width) + packet[at + width :])


def apply(image: TableImage, card: CsrBus) -> T2t:
    """Program the card as the host does: match table, flows, then the block through its driver."""
    nic, profile = Nic(card), image.profile()
    apply_port_roles(nic, profile)
    nic.set_preempt(image.preempt)
    flows = nic.flows()
    for f in image.flows:
        flows.set_up(
            f.flow,
            Flow(
                _ip(profile.card_ip), _ip(profile.exchange_ip), profile.local_ports[f.flow],
                profile.session_ports[f.flow], f.seq, f.ack, f.ip_id, TOKEN.encode(f.token),
                TOKEN.cfg(),
            ),
        )  # fmt: skip
        flows.give(f.flow)
    t2t = T2t(card)
    if t2t.feed_port != image.feed.port:
        raise GoldenError(f"the block listens on port {t2t.feed_port}, not {image.feed.port}")
    up = frozenset(f.flow for f in image.flows)
    problems = validate(image.rules, Card(t2t.cam_entries, t2t.slots, up))
    if problems:
        raise GoldenError("; ".join(map(str, problems)))
    framers = {i: lambda p, i=i: _order_frame(profile, i, p) for i in up}
    Controller(t2t).apply(compile_image(image.rules, framers))
    return t2t


# The stream: feed frames, and what the host and the exchange do between them


@dataclass(frozen=True)
class FeedFrame:
    data: bytes  # without the FCS
    bad: bool = False  # the FCS fails
    at: int | None = None  # card cycle it starts at; None: as soon as the line is free
    verdict_delay: int = 0  # extra cycles until the placed frame can clear poison


@dataclass(frozen=True)
class Wait:
    cycles: int


@dataclass(frozen=True)
class Fire:
    entry: int


@dataclass(frozen=True)
class Kick:
    pass


@dataclass(frozen=True)
class Kill:
    on: bool = True


@dataclass(frozen=True)
class Link:
    port: int
    up: bool


@dataclass(frozen=True)
class OrderPort:
    """A frame from the exchange that ends a flow's session."""

    flow: int
    kind: Literal["rst", "fin", "end_of_session"]

    def frame(self, image: TableImage) -> bytes:
        profile = image.profile()
        flags, payload = {
            "rst": (RST, b""),
            "fin": (FIN | ACK, b""),
            "end_of_session": (PSH | ACK, soupbintcp.encode("end_of_session")),
        }[self.kind]
        return build_segment(
            Segment(
                EXCHANGE_MAC, profile.card_mac, profile.exchange_ip, profile.card_ip,
                profile.session_ports[self.flow], profile.local_ports[self.flow],
                image.flow(self.flow).ack, 0, flags, payload,
            )
        )  # fmt: skip


@dataclass(frozen=True)
class Done:
    """The host reports orders the exchange has finished with."""

    flow: int
    orders: int = 1


@dataclass(frozen=True)
class Arm:
    entry: int
    credits: int


@dataclass(frozen=True)
class HostSend:
    """A host frame (a heartbeat) on the flow. `cut` marks it pre-empted by a hot frame: the
    model does not place a cut by time."""

    flow: int
    cut: bool = False
    at: int | None = None  # TX may start during the following feed frame

    def frame(self, image: TableImage) -> bytes:
        return _to_exchange(image.profile(), self.flow, PSH | ACK, HOST_PAYLOAD)


Event = FeedFrame | Wait | Fire | Kick | Kill | Link | OrderPort | Done | Arm | HostSend


def pcap_stream(path: Path, timed: bool = False, limit: int | None = None) -> Iterator[FeedFrame]:
    """A capture's frames, back to back at line rate, or with `timed` at the capture's own times."""
    first: int | None = None
    for record in islice(pcap.read(path), limit):
        first = record.time_ns if first is None else first
        at = round((record.time_ns - first) * CLOCK_HZ / 1e9) if timed else None
        yield FeedFrame(record.frame, at=at)


# The outputs


class Outcome(Enum):
    COMMIT = "commit"  # the order went out whole
    POISON = "poison"  # it went out with a bad FCS
    SUPPRESS = "suppress"  # nothing went out


@dataclass(frozen=True)
class Decision:
    msg: tuple[int, int] | None  # (MoldUDP64 sequence, index in its packet); None: a host fire
    entry: int
    outcome: Outcome
    reason: Reason
    order: bytes | None  # the frame on the wire, without the FCS; None when suppressed
    # Cycles to the two timing boundaries, for a trigger that got as far as them (else None).
    # From the previous hot order's last BUSY cycle to this decision: BUSY at 0 or below.
    busy_slack: int | None = None
    # From the last cycle the FCS verdict may come in to the one it does: DEADLINE below 0.
    deadline_slack: int | None = None

    @property
    def fcs_bad(self) -> bool:
        return self.outcome is Outcome.POISON


@dataclass(frozen=True)
class HostFrame:
    data: bytes
    fcs_bad: bool
    after: int  # hot frames sent before it


@dataclass(frozen=True)
class Result:
    decisions: list[Decision]  # in the order the card logs them
    records: list[LogRecord]  # every record, disarm events too, even those a full ring drops
    events: list[LogRecord]  # the disarm events only
    counters: dict[Reason, int]  # as with a host that never reads the log ring
    credits: list[int]  # left on each rule's entry
    host_frames: list[HostFrame]


class _Run:
    def __init__(self, image: TableImage, feed_port: int = 0) -> None:
        self.image = image
        self.card = MockNic(flows=len(image.profile().session_ports), t2t=True)
        assert self.card.t2t is not None
        self.block = self.card.t2t
        self.block.feed_port = feed_port
        self.t2t = apply(image, self.card)
        self.nic = Nic(self.card)
        self.hot: list[SentFrame] = []
        self.host: list[HostFrame] = []
        # each record, the hot frame it is the outcome of, and the hot frames sent before it
        # (record, hot frame sent, sends before it, the flow's row length when it was logged)
        self.log: list[tuple[LogRecord, int | None, int, int]] = []
        self.ends: list[int] = []  # each hot frame's last BUSY cycle, by send number
        self.first_seq: dict[int, int] = {}  # by a feed frame's start cycle: its packet's sequence
        self.block.observer = self._observe

    def _observe(self, record: LogRecord, sent: int | None) -> None:
        # a stop is logged as it happens; a sent order's record comes on its last beat
        before = self.block.sends if sent is None else sent
        # the length as it is now: a later bank swap or header write must not change its slack
        length = self.block.banks[self.block.active][Table.HEADERS][record.flow][12]
        self.log.append((record, sent, before, length))

    def step(self, event: Event) -> None:
        match event:
            case FeedFrame():
                self._feed(event)
            case Wait(cycles):
                self.card.cycles += cycles
            case Fire(entry):
                self.t2t.fire(entry)
            case Kick():
                self.t2t.kick()
            case Kill(on):
                self.t2t.kill() if on else self.t2t.unkill()
            case Link(port, up):
                self.card.set_lock(port, up)
            case OrderPort():
                self.card.arrive(ORDER_PORT, event.frame(self.image))
            case Done(flow, orders):
                self.t2t.report_done(flow, orders)
            case Arm(entry, credits):
                self.t2t.set_credit(entry, credits)
            case HostSend():
                self._host_send(event)
        self.hot += self.card.wire[ORDER_PORT]
        self.card.wire[ORDER_PORT].clear()

    def _feed(self, frame: FeedFrame) -> None:
        if frame.at is not None:
            self.card.cycles = max(self.card.cycles, frame.at)
        packet = feed_packet(frame.data)
        if packet is not None:
            self.first_seq[self.card.cycles] = packet.sequence
        self.block.verdict_delay = frame.verdict_delay
        self.card.arrive(self.image.feed.port, frame.data, bad=frame.bad)

    def _host_send(self, event: HostSend) -> None:
        if event.cut and not self.image.preempt:
            raise GoldenError("a host frame can only be cut with preempt set in the image")
        frame = event.frame(self.image)
        self.card.cut_host = lambda _: event.cut
        # A cut heartbeat has no flow effect. Place it on the TX clock without
        # moving the start of the overlapping RX frame past its first beat.
        before = self.card.cycles
        if event.at is not None:
            self.card.cycles = max(before, event.at)
        self.nic.send(ORDER_PORT, [frame], tags=[FlowTag(event.flow, False)])
        if event.cut:
            self.card.cycles = before
        sent = self.card.wire[ORDER_PORT].pop()
        self.host.append(HostFrame(sent.data, sent.poison, len(self.hot)))

    def _slacks(
        self, record: LogRecord, sent: int | None, before: int, length: int
    ) -> tuple[int | None, int | None]:
        if sent is None and record.reason not in (Reason.BUSY, Reason.DEADLINE):
            return None, None
        fire = record.sof + record.fire
        decision = fire - (GO_DELAY if record.msg_type else 0)
        busy = decision - self.ends[before - 1] if before else None
        if not record.msg_type:  # a host fire has no deadline
            return busy, None
        margin = self.image.rules.globals.deadline_margin
        return busy, poison_at(record.fire, length) - record.verdict - margin

    def _decision(self, record: LogRecord, sent: int | None, before: int, length: int) -> Decision:
        msg = None
        if record.msg_type:  # a host fire has none
            msg = (record.sequence, record.sequence - self.first_seq[record.sof])
        outcome, order = Outcome.SUPPRESS, None
        if sent is not None:
            outcome = Outcome.POISON if self.hot[sent].poison else Outcome.COMMIT
            order = self.hot[sent].data
        slacks = self._slacks(record, sent, before, length)
        return Decision(msg, record.entry, outcome, record.reason, order, *slacks)

    def finish(self) -> Result:
        self.card.cycles += SETTLE
        counters = self.t2t.counters()  # the read brings the last orders to their last beats
        assert len(self.hot) == self.block.sends, "a hot frame was missed on the wire"
        sends = sorted(
            (sent, r.sof + busy_end(r.fire, length, host=not r.msg_type))
            for r, sent, _, length in self.log
            if sent is not None
        )
        self.ends = [end for _, end in sends]
        credits = [self.t2t.credit(i) for i in range(len(self.image.rules.rules))]
        # only a trigger or a host fire has an order's last beat; a disarm event has none
        return Result(
            decisions=[self._decision(*entry) for entry in self.log if entry[0].order_end],
            records=[r for r, _, _, _ in self.log],
            events=[r for r, _, _, _ in self.log if not r.order_end],
            counters=counters,
            credits=credits,
            host_frames=self.host,
        )


def run(
    image: TableImage,
    stream: Iterable[Event],
    *,
    feed_port: int = 0,
    extra_delay: Callable[[int, int], int] | None = None,
) -> Result:
    """What the card does with `stream` once `image` is programmed.

    A bench can select the built feed port and pass the extra cycles from the type
    and deciding byte offsets to MockT2t's timing hook.
    """
    session = _Run(image, feed_port)
    session.block.extra_delay = extra_delay
    for event in stream:
        session.step(event)
    return session.finish()
