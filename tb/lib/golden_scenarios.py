"""The named scenarios of `scenarios.yaml`: each one a table image, a stream and what it is built
to show. A full-path test of the card loads them the same way the golden reference's tests do."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from sw.pktio import pcap, udp
from sw.proto import itch
from sw.proto.model import Value
from sw.proto.moldudp64 import Packet
from tb.lib.golden import (
    EXCHANGE_MAC,
    Arm,
    Done,
    Event,
    FeedFrame,
    FeedImage,
    Fire,
    HostSend,
    Kick,
    Kill,
    Link,
    OrderPort,
    TableImage,
    Wait,
    pcap_stream,
)
from tools.synth_titan_feed import feed as synth

SCENARIOS = Path(__file__).with_name("scenarios.yaml")
SESSION = "SCENARIO01"
SPACING = 1000  # idle cycles before a hand-built frame, so earlier orders are out

# Hand-built messages: a scenario gives only the fields that matter to it.
_COMMON: dict[str, Value] = {"timestamp_ns": 1, "order_book_id": 7}
_ORDER: dict[str, Value] = {**_COMMON, "order_id": 9, "side": "S"}
_EXECUTION: dict[str, Value] = {
    **_ORDER, "executed_quantity": 5, "match_id": 1, "combo_group_id": 0, "reserved_1": "",
    "reserved_2": "",
}  # fmt: skip
MESSAGES: dict[str, tuple[str, dict[str, Value]]] = {
    "add": ("add_order", {
        **_ORDER, "order_book_position": 1, "quantity": 5, "price": 100, "order_attributes": 0,
        "lot_type": 2, "ranking_time": 0,
    }),
    "execute": ("order_executed", _EXECUTION),
    "execute_with_price": ("order_executed_with_price", {
        **_EXECUTION, "trade_price": 100, "occurred_at_cross": "N", "printable": "Y",
    }),
    "delete": ("order_delete", _ORDER),
    "trade": ("trade", {
        **_COMMON, "match_id": 1, "combo_group_id": 0, "side": "S", "quantity": 5,
        "trade_price": 100, "reserved_1": "", "reserved_2": "", "printable": "Y",
        "occurred_at_cross": "N",
    }),
    "state": ("order_book_state", {**_COMMON, "state_name": "HALT"}),
}  # fmt: skip


class NoCapture(Exception):
    """A capture scenario with no capture to run on."""


@dataclass(frozen=True)
class Scenario:
    name: str
    tier: str
    image: TableImage
    stream: list[Event]
    expect: dict[str, Any]
    feed: synth.Feed | None = None  # of a synthetic scenario: what its expectations count from


def specs(path: Path = SCENARIOS) -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = yaml.safe_load(path.read_text())["scenarios"]
    return loaded


def message(kind: str, fields: dict[str, Value]) -> bytes:
    name, defaults = MESSAGES[kind]
    return itch.encode(name, {**defaults, **fields})


def frame(packet: Packet, feed: FeedImage, bad: bool = False) -> FeedFrame:
    datagram = udp.Datagram(
        EXCHANGE_MAC, udp.multicast_mac(feed.group), "10.10.0.1", feed.group, 50000,
        feed.udp_port, packet.encode(),
    )  # fmt: skip
    return FeedFrame(udp.build(datagram), bad=bad)


class _Hand:
    """A hand-built stream: packets in sequence unless an entry says otherwise."""

    def __init__(self, image: TableImage, spacing: int) -> None:
        self.feed = image.feed
        self.spacing = spacing
        self.next = 1
        self.out: list[Event] = []

    def add(self, entry: dict[str, Any]) -> None:
        options = dict(entry)
        times = options.pop("times", 1)
        bad, sequence = options.pop("bad", False), options.pop("seq", None)
        ((kind, value),) = options.items()
        for _ in range(times):
            if kind in MESSAGES:
                self._packet([message(kind, value)], sequence, bad)
            elif kind == "packet":
                messages = [message(*m) for part in value for m in part.items()]
                self._packet(messages, sequence, bad)
            elif kind == "heartbeat":  # value: the next sequence number it announces
                self._send(Packet(SESSION, value), bad)
                self.next = max(self.next, value)
            else:
                self.out.append(_event(kind, value))

    def _packet(self, messages: list[bytes], sequence: int | None, bad: bool) -> None:
        first = self.next if sequence is None else sequence
        self._send(Packet(SESSION, first, tuple(messages)), bad)
        self.next = max(self.next, first + len(messages))

    def _send(self, packet: Packet, bad: bool) -> None:
        if self.spacing:
            self.out.append(Wait(self.spacing))
        self.out.append(frame(packet, self.feed, bad))


def _event(kind: str, value: Any) -> Event:
    events: dict[str, type[Any]] = {
        "link": Link, "order_port": OrderPort, "done": Done, "arm": Arm, "host_send": HostSend,
    }  # fmt: skip
    if kind in events:
        built: Event = events[kind](**value)
        return built
    if kind == "wait":
        return Wait(value)
    if kind == "fire":
        return Fire(value)
    if kind == "kick":
        return Kick()
    if kind == "kill":
        return Kill(value)
    raise ValueError(f"unknown stream entry {kind}")


def busiest_books(messages: list[bytes]) -> list[int]:
    """Order books by their count of tapped messages, most first."""
    tapped = {itch.encode(*MESSAGES[k])[0] for k in MESSAGES if k != "state"}
    count: Counter[int] = Counter()
    for m in messages:
        if m[0] in tapped:
            count[itch.decode(m).number("order_book_id")] += 1
    return [obid for obid, _ in sorted(count.items(), key=lambda c: (-c[1], c[0]))]


def _image(spec: dict[str, Any], books: list[int], lots: dict[int, int]) -> TableImage:
    """A rule may name its book by rank among the feed's busiest (`book: 0`); with a directory,
    the order is then one round lot of that book."""
    rules = []
    for rule in spec.get("rules", []):
        rule = dict(rule)
        if "book" in rule:
            obid = books[rule.pop("book")]
            rule["order_book_id"] = obid
            if obid in lots:
                rule["order"] = {**rule["order"], "quantity": lots[obid]}
        rules.append(rule)
    return TableImage.from_dict({**spec, "rules": rules})


def _one_per_frame(packets: list[Packet]) -> list[Packet]:
    """The same messages and sequence numbers, a packet each."""
    out = []
    for p in packets:
        split = [Packet(p.session, p.sequence + i, (m,)) for i, m in enumerate(p.messages)]
        out += split or [p]
    return out


def _synthetic(spec: dict[str, Any]) -> Scenario:
    options = dict(spec["synth"])
    one, spacing = options.pop("one_per_frame", False), options.pop("spacing", 0)
    config = synth.Config(**options)
    feed = synth.build(config)
    image = _image(spec["image"], busiest_books(feed.messages), {})
    packets = [p for _, p in feed.sent]
    if one:
        packets = _one_per_frame(packets)
    state = itch.encode(*MESSAGES["state"])[0]
    last_state = max(i for i, p in enumerate(packets) if any(m[0] == state for m in p.messages))
    stream: list[Event] = []
    for i, packet in enumerate(packets):
        if spacing:
            stream.append(Wait(spacing))
        stream.append(frame(packet, image.feed))
        if i == last_state:  # the session's opening states disarm; the host arms after them
            stream += [Arm(e, r.credits) for e, r in enumerate(image.rules.rules)]
    return Scenario(spec["name"], spec["tier"], image, stream, spec["expect"], feed)


def _directory(path: Path, limit: int) -> tuple[list[bytes], dict[int, int], FeedImage]:
    """A capture's messages, its directory's round lots, and where its feed goes."""
    groups: Counter[tuple[str, int]] = Counter()
    payloads: list[tuple[tuple[str, int], bytes]] = []
    for i, record in enumerate(pcap.read(path)):
        if i == limit:
            break
        try:
            d = udp.parse(record.frame)
        except udp.FrameError:
            continue
        groups[d.dst_ip, d.dst_port] += 1
        payloads.append(((d.dst_ip, d.dst_port), d.payload))
    if not groups:
        raise NoCapture(f"{path.name}: no UDP datagrams")
    ((group, port), _), *_ = groups.most_common(1)
    messages = [m for g, p in payloads if g == (group, port) for m in Packet.decode(p).messages]
    lots = {}
    for m in messages:
        if m[:1] == b"R":
            entry = itch.decode(m)
            lots[entry.number("order_book_id")] = entry.number("round_lot_size") or 1
    return messages, lots, FeedImage(group=group, udp_port=port)


def _capture(spec: dict[str, Any], testdata: Path | None) -> Scenario:
    options = spec["capture"]
    paths = sorted(testdata.glob(options["glob"])) if testdata else []
    if not paths:
        raise NoCapture("needs TESTDATA_DIR with a capture")
    messages, lots, feed = _directory(paths[0], options["limit"])
    books = [b for b in busiest_books(messages) if b in lots]
    wanted = 1 + max(r["book"] for r in spec["image"]["rules"])
    if len(books) < wanted:
        raise NoCapture(f"{paths[0].name}: {len(books)} traded books with a directory entry")
    image = replace(_image(spec["image"], books, lots), feed=feed)
    armed: list[Event] = [Arm(e, r.credits) for e, r in enumerate(image.rules.rules)]
    stream: list[Event] = []
    opened = False
    for f in pcap_stream(paths[0], limit=options["limit"]):
        stream.append(f)
        if not opened and len(stream) == options["arm_after"]:
            stream += armed
            opened = True
    return Scenario(spec["name"], spec["tier"], image, stream, spec["expect"])


def build(spec: dict[str, Any], testdata: Path | None = None) -> Scenario:
    """The scenario of one `scenarios.yaml` entry; NoCapture for a capture scenario without one."""
    if "capture" in spec:
        return _capture(spec, testdata)
    if "synth" in spec:
        return _synthetic(spec)
    image = TableImage.from_dict(spec["image"])
    hand = _Hand(image, spec.get("spacing", SPACING))
    for entry in spec["stream"]:
        hand.add(entry)
    return Scenario(spec["name"], spec["tier"], image, hand.out, spec["expect"])
