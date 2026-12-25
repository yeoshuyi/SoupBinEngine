"""The decode log of feed_rx (rtl/l4_proto) as the host software reads the same frames: a MoldUDP64
event per packet from the sequence model (tb/lib/mold_rx) and a record per ITCH message from the
host's decoder (sw/proto); and the check that the card model (sw/hal/mock_t2t) reads the same
trigger fields."""

from __future__ import annotations

import random
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cocotb.triggers import FallingEdge, RisingEdge
from cocotb.utils import get_sim_time

from sw.hal.mock_t2t import feed_packet, tap_fields
from sw.hal.t2t import TAPS as CARD_TAPS
from sw.pktio import udp
from sw.proto.moldudp64 import Packet
from tb.lib.frames import mixed
from tb.lib.itch_taps import IDX, Rec, read_slot, tapped
from tb.lib.mold_rx import Event, Tracker
from tools.synth_titan_feed.feed import Config, build, records

Line = Event | Rec
UDP = 17
PERIOD_PS = 6206  # 161.13 MHz
SESSIONS = [("SYNTH00001", True, 0), ("SYNTH00002", False, 1)]  # (name, learn, expected)
H_PORTS = ("h_wr", "h_idx", "h_name", "h_expected", "h_valid", "h_learn", "h_rd_idx")


@dataclass(frozen=True)
class Sent:
    """A frame on the feed port, and whether it arrives with a bad FCS (tuser on its last beat)."""

    frame: bytes
    bad: bool = False


def is_udp(frame: bytes) -> bool:
    return len(frame) >= 24 and frame[12:14] == b"\x08\x00" and frame[23] == UDP


def expected(frames: Iterable[Sent], tracker: Tracker) -> Iterator[Line]:
    """The log, in order: every UDP frame's event, then its messages' records."""
    for sent in frames:
        if not is_udp(sent.frame):
            continue
        payload = udp.parse(sent.frame).payload
        packet = Packet.decode(payload)
        yield tracker.header(payload[:10], packet.sequence, int.from_bytes(payload[18:20], "big"))
        tracker.verdict(not sent.bad)
        for m in packet.messages:
            yield tapped(m)[0]


def check_card(frames: Iterable[Sent], log: list[Line]) -> int:
    """The card model reads each frame's messages, in order, with the trigger fields the log's
    records hold. Returns the number of messages it read."""
    recs: Iterator[Rec] = (r for r in log if isinstance(r, Rec))
    n = 0
    for sent in frames:
        packet = feed_packet(sent.frame)
        if packet is None:
            continue
        for m in packet.messages:
            rec = next(recs)
            n += 1
            assert rec.type == sent.frame[m.at], (n, rec)
            fields = tap_fields(sent.frame[: m.end], m.at)
            if sent.frame[m.at] not in CARD_TAPS:
                continue
            assert fields is not None, (n, rec)
            obid, side, quantity, price = fields
            v = rec.values
            assert (obid, side) == (v[IDX["order_book_id"]], v[IDX["side"]]), (n, rec, fields)
            if quantity is not None:
                assert quantity == v[IDX["quantity"]], (n, rec, fields)
            if price is not None:
                assert price & 0xFFFFFFFF == v[IDX["price"]], (n, rec, fields)
    assert next(recs, None) is None, "the card model read fewer messages"
    return n


def feed_frames(seed: int, events: int, session: str) -> list[bytes]:
    """A synthetic feed for one session, with gaps, duplicates, reordering and heartbeats."""
    config = Config(
        seed=seed, events=events, session=session, gaps=3, duplicates=3, reorders=3, heartbeats=5
    )
    return [r.frame for r in records(build(config), config)]


def other_traffic(rng: random.Random) -> bytes:
    """A frame that is not UDP (TCP among them), as a session shares the port with the feed. No
    VLAN tags: the parser looks inside them."""
    while True:
        frame = mixed(rng)
        if len(frame) >= 60 and not is_udp(frame) and frame[12:14] != b"\x81\x00":
            return frame


def name_of(session: str) -> bytes:
    """The session field of a MoldUDP64 header, as the session table holds it."""
    return Packet(session, 1).encode()[:10]


async def write_sessions(
    dut: Any, tracker: Tracker, sessions: Sequence[tuple[str, bool, int]] = SESSIONS
) -> None:
    """Writes (name, learn, expected) rows into the session table and the model, from row 0."""
    for idx, (session, learn, exp) in enumerate(sessions):
        await FallingEdge(dut.clk)
        dut.h_wr.value, dut.h_idx.value = 1, idx
        dut.h_name.value = int.from_bytes(name_of(session), "big")
        dut.h_expected.value, dut.h_valid.value, dut.h_learn.value = exp, 1, learn
        tracker.write(idx, name_of(session), exp, True, learn)
    await FallingEdge(dut.clk)
    dut.h_wr.value = 0


def cycle() -> int:
    return int(get_sim_time("ps")) // PERIOD_PS


def read_event(dut: Any) -> Event:
    return Event(
        int(dut.ev.value),
        int(dut.ev_sess.value),
        int(dut.ev_seq.value),
        int(dut.ev_count.value),
        int(dut.ev_skip.value),
        int(dut.ev_gap_first.value),
        int(dut.ev_gap_count.value),
    )


async def watch(dut: Any, got: list[tuple[int, Line]], flags: list[str]) -> None:
    """Collects feed_rx's log with the cycle of each line; flags lost, dropped and errors."""
    while True:
        await RisingEdge(dut.clk)  # these depend on the cycle's inputs: read before the edge
        if int(dut.lost.value) or int(dut.dropped.value):
            flags.append(f"lost or dropped@{cycle()}")
        if int(dut.error.value) and int(dut.s_axis_tvalid.value):
            flags.append(f"error@{cycle()}")
        await FallingEdge(dut.clk)
        if int(dut.ev_valid.value):
            got.append((cycle(), read_event(dut)))
        v = int(dut.m_valid.value)
        for k in range(2):
            if v >> k & 1:
                got.append((cycle(), read_slot(dut, k)))


def first_difference_at(got: list[Line], want: list[Line]) -> int | None:
    """The index of the first line that differs (or is missing from one), or None."""
    bad = next((i for i, (g, w) in enumerate(zip(got, want, strict=False)) if g != w), None)
    if bad is None and len(got) == len(want):
        return None
    return bad if bad is not None else min(len(got), len(want))


def first_difference(got: list[Line], want: list[Line]) -> str | None:
    at = first_difference_at(got, want)
    if at is None:
        return None
    return f"line {at} of {len(got)} (want {len(want)}): {got[at : at + 2]} != {want[at : at + 2]}"


def parse_log(path: Path) -> tuple[list[Line], list[str]]:
    """sim_wrap_feed's log file: the lines, and the flag lines and missed records."""
    log: list[Line] = []
    flags: list[str] = []
    for text in path.read_text().splitlines():
        kind, *fields = text.split()
        v = [int(x, 16) for x in fields]
        if kind == "E":
            log.append(Event(*v))
        elif kind == "M":
            log.append(Rec(v[0], v[1], tuple(v[2:9]), bool(v[9])))
            if v[10]:
                flags.append(f"missed: {text}")
        else:
            flags.append(text)
    return log, flags
