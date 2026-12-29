"""The console's telemetry: one view of the card, the NIC, the sessions, the risk gate, the
trigger, latency and the exchange, gathered in the runtime's own thread.

Latency comes two ways:
- card-internal, from the trigger's log: the cycles from the ingress frame's start to the fire,
  and to the order frame's last beat;
- tick-to-trade as the wire sees it: the capture time of the feed packet that carried the
  triggering message, to the capture time of the order segment the card sent for it.

Hardware mode uses the daemon's wire capture and, with the card executor, the board's log.
Mock and netns modes time the cable model. Only the host executor records the host timestamps
that split each order's latency into three legs.
"""

from __future__ import annotations

import gc
import time
from collections import OrderedDict, deque
from collections.abc import Iterable, MutableMapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sw.apps.console.capture import Row
from sw.apps.t2tctl.control import SENT
from sw.apps.t2tctl.host import Send
from sw.hal.t2t import LogRecord, Reason

if TYPE_CHECKING:
    from sw.apps.console.runtime import Runtime


class GcPauses:
    """The longest pause of Python's full (generation 2) collections in this process. The
    runtime's loop stops for each one, so a long one can outlast the card's watchdog."""

    longest_ns = 0
    _started = 0
    _installed = False

    @classmethod
    def install(cls) -> None:
        if not cls._installed:
            gc.callbacks.append(cls._on_gc)
            cls._installed = True

    @classmethod
    def _on_gc(cls, phase: str, info: dict[str, int]) -> None:
        if info.get("generation") != 2:
            return
        if phase == "start":
            cls._started = time.perf_counter_ns()
        elif cls._started:
            cls.longest_ns = max(cls.longest_ns, time.perf_counter_ns() - cls._started)


CARD_HZ = 161_130_000
KEEP = 1000  # latency samples kept
PLOTTED = 500  # of them, the latest sent to the page for its plot
TIMES = 4096  # capture times kept, of feed messages and of order segments
WAITING = 256  # log records kept while their capture times have not been seen yet
EVENTS = 50  # disarm events shown
ORDERS = 30  # orders shown per session
SYSFS = Path("/sys/bus/pci/devices")


def ns(cycles: int) -> int:
    return cycles * 1_000_000_000 // CARD_HZ


@dataclass(frozen=True)
class Spread:
    count: int
    min: int
    p50: int
    p99: int
    max: int

    @classmethod
    def of(cls, samples: Iterable[int]) -> Spread | None:
        s = sorted(samples)
        if not s:
            return None
        return cls(len(s), s[0], s[len(s) // 2], s[min(len(s) - 1, len(s) * 99 // 100)], s[-1])


@dataclass(frozen=True)
class OrderTime:
    """One order the host executor sent, timed on the exchange's clock: from the feed packet
    leaving the exchange to the order arriving back, in three legs."""

    at_ns: int  # when the order arrived at the exchange
    order_book_id: int
    to_host_ns: int  # the feed packet, wire to card to the host's ring read
    decide_ns: int  # the host's decision: ring read to the order handed to its session
    to_wire_ns: int  # the order, session to card to wire

    @property
    def total_ns(self) -> int:
        return self.to_host_ns + self.decide_ns + self.to_wire_ns


class Latency:
    """Latency samples from the trigger's log and the capture's times."""

    def __init__(
        self, sends: MutableMapping[str, Send] | None = None, source: str = "cable"
    ) -> None:
        self.sends = sends  # the host executor's, when it is the one sending
        # The capture rows the times come from: one source, so one clock and one row per frame.
        # A netns venue has a cable row and the daemon's wire row of each frame.
        self.source = source
        self.orders: deque[OrderTime] = deque(maxlen=KEEP)
        self.fire: deque[int] = deque(maxlen=KEEP)  # ns from ingress start to the fire
        self.order_out: deque[int] = deque(maxlen=KEEP)  # to the order frame's last beat
        self.wire: deque[int] = deque(maxlen=KEEP)  # feed packet to order segment, on the wire
        self._feed: OrderedDict[int, int] = OrderedDict()  # Mold sequence: capture time
        self._orders: OrderedDict[int, int] = OrderedDict()  # TCP sequence: capture time
        self._waiting: deque[LogRecord] = deque(maxlen=WAITING)

    def on_row(self, row: Row) -> None:
        """A row of the source: note when feed messages came to the card and orders left it."""
        if row.source != self.source or row.bad:
            return
        layers = {la.name: dict(la.fields) for la in row.layers}
        if row.direction == "from_card":
            self._time_order(row.time_ns, layers)
        if row.direction == "to_card" and "MoldUDP64" in layers:
            mold = layers["MoldUDP64"]
            count = mold.get("messages", "")
            if count.isdigit():
                first = int(mold["sequence"])
                for seq in range(first, first + int(count)):
                    _remember(self._feed, seq, row.time_ns)
        elif row.direction == "from_card" and "TCP" in layers:
            tcp = layers["TCP"]
            if tcp.get("payload", "0") != "0":
                _remember(self._orders, int(tcp["seq"]), row.time_ns)
        self._match()

    def _time_order(self, at: int, layers: dict[str, dict[str, str]]) -> None:
        enter = layers.get("OUCH enter_order")
        if enter is None or self.sends is None:
            return
        token = enter.get("order_token", "").strip()
        send = self.sends.get(token)
        feed = self._feed.get(send.sequence) if send else None
        if send is None or feed is None:
            return
        del self.sends[token]  # timed once: a retransmission of the order is not a new one
        self.orders.append(
            OrderTime(
                at,
                send.order_book_id,
                send.received_ns - feed,
                send.sent_ns - send.received_ns,
                at - send.sent_ns,
            )
        )

    def on_records(self, records: Sequence[LogRecord]) -> None:
        for r in records:
            if r.reason in SENT:
                self.fire.append(ns(r.fire))
                self.order_out.append(ns(r.order_end))
            if r.reason is Reason.COMMITTED:  # a poisoned frame keeps its flow's SEQ for the next
                self._waiting.append(r)
        self._match()

    def _match(self) -> None:
        still: deque[LogRecord] = deque(maxlen=WAITING)
        for r in self._waiting:
            feed, order = self._feed.get(r.sequence), self._orders.get(r.tcp_seq)
            if feed is not None and order is not None:
                self.wire.append(order - feed)
            elif r.sequence >= next(iter(self._feed), 0):  # its feed time may still come
                still.append(r)
        self._waiting = still

    def view(self, modelled: bool) -> dict[str, object]:
        def spread(samples: Iterable[int]) -> dict[str, int] | None:
            s = Spread.of(samples)
            return None if s is None else asdict(s)

        recent = list(self.orders)[-PLOTTED:]
        return {
            "modelled": modelled,
            "orders": [asdict(o) | {"total_ns": o.total_ns} for o in recent],
            "order_ns": {
                "total": spread(o.total_ns for o in self.orders),
                "to_host": spread(o.to_host_ns for o in self.orders),
                "decide": spread(o.decide_ns for o in self.orders),
                "to_wire": spread(o.to_wire_ns for o in self.orders),
            },
            "fire_ns": spread(self.fire),
            "order_out_ns": spread(self.order_out),
            "wire_tick_to_trade_ns": spread(self.wire),
        }


def _remember(times: OrderedDict[int, int], key: int, t: int) -> None:
    if key not in times:
        times[key] = t
        if len(times) > TIMES:
            times.popitem(last=False)


def _text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def read_pci(address: str, sysfs: Path = SYSFS) -> dict[str, object] | None:
    """The card's PCIe identity and link from sysfs; None if the address is not there."""
    d = sysfs / address
    if not d.is_dir():
        return None
    names = ("vendor", "device", "current_link_speed", "current_link_width", "max_link_speed",
             "max_link_width")  # fmt: skip
    values: dict[str, object] = {n: _text(d / n) for n in names}
    driver = d / "driver"
    values["driver"] = driver.resolve().name if driver.exists() else None
    return {"address": address, **values}


def collect(rt: Runtime) -> dict[str, object]:
    """The whole view, read in the runtime's thread."""
    modelled = rt.venue.card is not None
    nic, t2t = rt.venue.nic, rt.controller.t2t
    link = nic.link()
    ports = [
        {
            "port": p, "up": link.up(p), "block_lock": link.block_lock[p], "los": link.los[p],
            "mod_abs": link.mod_abs[p], "tx_fault": link.tx_fault[p],
            "power_good": link.power_good[p], "cdc_overflow": link.cdc_overflow[p],
            "demux_overflow": link.demux_overflow[p], **asdict(nic.counters(p)),
            "tx_free": nic.tx_free(p), "rx_waiting": nic.rx_waiting(p),
            "traffic": None if (traffic := nic.traffic(p)) is None else asdict(traffic),
        }
        for p in range(2)
    ]  # fmt: skip
    sysmon = nic.sysmon()
    table = nic.flows()
    flows = []
    for i in range(len(rt.sessions)):
        state = table.state(i)
        flows.append({"flow": i, **asdict(state), "session": rt.sessions[i].username})
    live = rt.controller.image
    hb = rt.controller.t2t.regs.read("hb_timeout")
    names = [r.name for r in live.ruleset.rules] if live is not None else []
    # The card's 32-bit counters can wrap between setup and this read.
    triggers = {
        r.name: (value - rt.trigger_baseline.get(r, 0)) & 0xFFFFFFFF
        for r, value in t2t.counters().items()
    }
    return {
        "mode": rt.config.mode.value,
        "executor": rt.config.executor.value,
        "modelled": modelled,
        "card": {
            "nic": {"version": f"{nic.version:#010x}"},
            "trigger": {
                "version": f"{t2t.regs.read('version'):#010x}",
                "cam_entries": t2t.cam_entries,
                "slots": t2t.slots,
                "flows": t2t.flows,
            },
            "pll": {
                "qpll0_lock": link.qpll0_lock,
                "tx_done": link.tx_done,
                "rx_done": link.rx_done,
            },
            "ports": ports,
            "sysmon": None
            if sysmon is None
            else {k: round(v, 3) for k, v in asdict(sysmon).items()},
            "pcie": None if modelled else read_pci(rt.config.pci_address),
        },
        "flows": flows,
        "sessions": [
            {
                "username": s.username,
                "state": s.state.value,
                "on_card": s.on_card,
                "orders": [
                    {**asdict(o), "status": o.status.value}
                    for o in list(s.orders.values())[-ORDERS:]
                ],
            }
            for s in rt.sessions
        ],
        "risk": {
            "killed": t2t.killed,
            "arm_all": bool(t2t.regs.read_field("ctrl", "arm_all")),
            "watchdog_expired": t2t.watchdog_expired,
            "watchdog_age_ms": (rt.venue.t - rt.last_kick_ns) / 1e6,
            "hb_timeout_ms": ns(hb) / 1e6,
            "longest_kick_gap_ms": rt.longest_kick_gap_ns / 1e6,
            "longest_gc_pause_ms": GcPauses.longest_ns / 1e6,
            "poison_limited": bool(t2t.regs.read_field("risk_status", "poison_limited")),
            "flows": [
                {"flow": f, "bucket_level": t2t.bucket_level(f), "outstanding": t2t.outstanding(f)}
                for f in range(len(rt.sessions))
            ],
            "credits": [{"rule": n, "credits": t2t.credit(i)} for i, n in enumerate(names)],
            "events": [
                {"reason": e.reason.name, "sequence": e.sequence, "order_book_id": e.order_book_id}
                for e in rt.controller.events[-EVENTS:]
            ],
        },
        "triggers": {name: count for name, count in triggers.items() if count},
        "latency": rt.latency.view(modelled),
        "exchange": {
            "stats": rt.venue.stats(),
            "participants": participants(rt),
            "partner_rx_crc_errors": dict(
                zip(("value", "source"), rt.venue.partner_rx_crc_errors(), strict=True)
            ),
        },
    }


def participants(rt: Runtime) -> list[dict[str, object]]:
    """Each player at the exchange: the bots, and our own accounts."""
    out: list[dict[str, object]] = [
        {"name": b.name, "ours": False, "orders": b.orders, "fills": b.fills, "traded": b.traded}
        for b in rt.venue.bots()
    ]  # fmt: skip
    for s in rt.sessions:
        out.append(
            {"name": s.username, "ours": True, "orders": len(s.orders), "fills": len(s.fills),
             "traded": sum(f.quantity for f in s.fills)}
        )  # fmt: skip
    return out
