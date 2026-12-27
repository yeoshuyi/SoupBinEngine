"""Deterministic loss for the virtual cables: which TCP frames a cable drops.

A cable's `drop` hook is `(direction, frame) -> bool`. `Drops` is one made of rules, each dropping
the first few frames of one direction that match, plus an optional random loss with a seeded
generator. The match helpers look at TCP segments; other frames never match them.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from sw.flow.packet import ACK, Segment, parse_segment
from sw.pktio.cable import Direction
from sw.pktio.udp import FrameError

Match = Callable[[bytes], bool]


@dataclass
class Drop:
    """Drop the first `times` frames going `direction` that match."""

    direction: Direction
    match: Match
    times: int = 1
    count: int = field(default=0, init=False)  # frames this rule has dropped


@dataclass
class Drops:
    """A cable's drop hook: the rules, then random loss at `rate` for what no rule dropped."""

    rules: Sequence[Drop]
    rate: float = 0.0
    rng: random.Random | None = None  # None: seeded with 0, so a run repeats
    dropped: list[tuple[Direction, bytes]] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        if self.rng is None:
            self.rng = random.Random(0)

    def __call__(self, direction: Direction, frame: bytes) -> bool:
        # Every rule of the direction sees every frame, as a match may count them.
        hits = [r for r in self.rules if r.direction is direction and r.match(frame)]
        rule = next((r for r in hits if r.count < r.times), None)
        if rule is not None:
            rule.count += 1
        lost = rule is not None or (self.rng is not None and self.rng.random() < self.rate)
        if lost:
            self.dropped.append((direction, frame))
        return lost


def _segment(frame: bytes) -> Segment | None:
    try:
        return parse_segment(frame)
    except FrameError:
        return None


def tcp_payload_has(needle: bytes) -> Match:
    """A segment whose payload contains `needle`, such as an order token."""

    def match(frame: bytes) -> bool:
        s = _segment(frame)
        return s is not None and needle in s.payload

    return match


def tcp_seq(n: int) -> Match:
    """A segment with sequence number `n` that takes sequence space: the pure ACKs sent at the
    same number do not match."""

    def match(frame: bytes) -> bool:
        s = _segment(frame)
        return s is not None and s.seq == n and s.length > 0

    return match


def pure_ack(n: int) -> Match:
    """A segment that only acknowledges, with ACK number `n`."""

    def match(frame: bytes) -> bool:
        s = _segment(frame)
        return s is not None and s.flags == ACK and not s.payload and s.ack == n

    return match


def nth_data_segment(k: int, port: int) -> Match:
    """Every copy of the `k`-th (from 1) data segment of a connection that uses TCP port `port` at
    either end. Segments are told apart by their sequence numbers, so a resend is not counted
    again. The match remembers what it has seen: use a new one for each rule."""
    seen: dict[tuple[str, int, str, int], list[int]] = {}

    def match(frame: bytes) -> bool:
        s = _segment(frame)
        if s is None or not s.payload or port not in (s.src_port, s.dst_port):
            return False
        order = seen.setdefault((s.src_ip, s.src_port, s.dst_ip, s.dst_port), [])
        if s.seq not in order:
            order.append(s.seq)
        return order.index(s.seq) == k - 1

    return match
