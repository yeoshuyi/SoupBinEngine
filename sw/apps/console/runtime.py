"""The console's runtime: the whole loop, owned by one thread, driven by commands.

`Runtime` builds the lab and steps it a millisecond of model time at a time:
- the exchange with its bots, the virtual cable and the card model;
- the host side: the port's receive ring, one order session per partition, and the feed copy;
- the rules: a strategy (the BBO lifter by default) or a fixed rule set, through `t2tctl`.

Only the owner thread touches any of it. Other threads `submit` commands, which run between
steps, and read `snapshot()`, an immutable view published every few steps. The runtime is also
the host heartbeat: it kicks the trigger's watchdog, so a stalled runtime stops the triggers.

The card's trigger (`card`) and its model (`model`) take ownership of the order sessions.
The host executor (`host`) keeps them on the host. The exchange's side is a `Venue` (`venue.py`):
- mock mode: the lab in this process, on model time;
- netns mode: the exchange daemon in its network namespace, on the wall clock, with the card
  model's port 0 cabled to the daemon's TAP. The sessions and the feed then run over the
  kernel's TCP/UDP stack.
- hw mode: the same daemon, with the real card over PCIe cabled by fibre to its interface.
"""

from __future__ import annotations

import ipaddress
import json
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from itertools import islice, pairwise
from typing import Protocol

from sw.apps.console.capture import Capture
from sw.apps.console.rules import Change, diff, problem_dict
from sw.apps.console.telemetry import GcPauses, Latency, collect
from sw.apps.console.venue import DaemonVenue, HwVenue, LabVenue, Venue
from sw.apps.t2tctl.control import CONTINUOUS, Controller, RuleStats
from sw.apps.t2tctl.host import HostExecutor
from sw.apps.t2tctl.image import Card, Problem, compile_image, validate
from sw.apps.t2tctl.ruleset import Globals, RuleSet
from sw.apps.t2tsession.session import TOKEN, OrderSession, OrderStatus, SessionState
from sw.book.market import MarketBook, Update
from sw.flow.port_share import PortShare, route
from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.csr import BusError, CsrBus
from sw.hal.mock_nic import MockNic
from sw.hal.nic import DMA_REGIONS, Nic, NicError, RxFrame
from sw.hal.t2t import CREDIT_MAX, LogRecord, Reason, T2t, T2tError
from sw.hal.xdma import XdmaBus
from sw.pktio.profile import Profile
from sw.strategy.api import BboLifter, Book, Runner
from tools.mock_titan.bots import Players, standard_bots
from tools.mock_titan.control import ControlError
from tools.mock_titan.engine import DAY, Fill, InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange
from tools.mock_titan.lab import Lab

CARD_HZ = 161_130_000
UDP_PAYLOAD_AT = 42
TOKEN_RANGE = 10**12  # each partition's share of the day's tokens
UNKILL_CONFIRM = "CLEAR KILL"  # typed to clear the kill switch
ENDED = {OrderStatus.DONE, OrderStatus.REJECTED}  # a trigger order with nothing to come
SPECS = (InstrumentSpec(7, "SIMA", partition=0), InstrumentSpec(9, "SIMB", partition=1))
ACCOUNTS = (Account("CARD01", "pw", 0), Account("CARD02", "pw", 1))
NS_PER_DAY = 86_400 * 10**9
TOKENS_PER_MS = 5000  # daemon modes: a run's tokens start this far on per millisecond of the day
PORT_RUNS = 10_000  # daemon modes: a run's local ports move on every 100 ms, through this many


class ConsoleError(RuntimeError):
    """A command or a configuration the runtime refuses."""


class Mode(Enum):
    MOCK = "mock"
    NETNS = "netns"
    HW = "hw"


class ExecutorKind(Enum):
    MODEL = "model"  # the card model's trigger, sessions handed to its flows
    HOST = "host"  # the host executor, sessions on the host
    CARD = "card"  # the card's trigger tables


@dataclass(frozen=True)
class Config:
    mode: Mode = Mode.MOCK
    executor: ExecutorKind = ExecutorKind.MODEL
    seed: int = 1
    instruments: tuple[InstrumentSpec, ...] = SPECS
    accounts: tuple[Account, ...] = ACCOUNTS  # one per partition, in partition order
    mid: int = 1000
    orders_per_book: int = 20  # the lifter's budget per book and trading phase
    # the budget comes back this often, so a book that never leaves continuous trading still
    # trades; 0 keeps it to one per trading phase
    budget_period_s: float = 60.0
    heartbeat_ms: int = 100
    watchdog_ms: int = 500
    snapshot_every: int = 10  # steps
    depth: int = 5  # levels per side in a snapshot
    exchange: str = ""  # netns and hw modes: the exchange daemon's control socket
    pci_address: str = ""  # hw mode: the card's PCIe address, for its link in the telemetry


# ---------------------------------------------------------------------------- commands


@dataclass(frozen=True)
class Kill:
    pass


@dataclass(frozen=True)
class Unkill:
    confirm: str  # must be UNKILL_CONFIRM


@dataclass(frozen=True)
class DisarmAll:
    pass


@dataclass(frozen=True)
class ApplyRules:
    """A fixed rule set in place of the strategy. A set that fails validation changes nothing;
    the ticket's result is the problems. A set without a watchdog gets the runtime's."""

    rules: RuleSet


@dataclass(frozen=True)
class ValidateRules:
    """Checks a rule set without applying it: the result is a `Proposal`."""

    rules: RuleSet


@dataclass(frozen=True)
class GetTelemetry:
    """The telemetry view, as plain data."""


@dataclass(frozen=True)
class GetRules:
    """The live rule set and each rule's counts: the result is a `RulesView`."""


@dataclass(frozen=True)
class Rearm:
    """Gives rules (every one, if `names` is None) their configured credits again."""

    names: tuple[str, ...] | None = None


@dataclass(frozen=True)
class TopUp:
    """Adds credits to one rule, on top of what it has left."""

    name: str
    credits: int


@dataclass(frozen=True)
class SetGlobals:
    """The live rules with some globals changed (the rest kept), checked and applied as any
    rule set is."""

    changes: tuple[tuple[str, int | bool], ...]


@dataclass(frozen=True)
class Proposal:
    problems: tuple[Problem, ...]
    changes: tuple[Change, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "problems": [problem_dict(p) for p in self.problems],
            "changes": [c.to_dict() for c in self.changes],
        }


@dataclass(frozen=True)
class RulesView:
    source: str  # "strategy", "fixed" or "none"
    rules: RuleSet | None
    stats: tuple[RuleStats, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "rules": None if self.rules is None else json.loads(self.rules.to_json()),
            "stats": [asdict(s) for s in self.stats],
        }


@dataclass(frozen=True)
class SetStrategy:
    on: bool


@dataclass(frozen=True)
class SetBot:
    name: str
    enabled: bool | None = None
    rate_hz: float | None = None


@dataclass(frozen=True)
class PlayerOrder:
    """A manual order from the other player, entered at the exchange."""

    order_book_id: int
    side: str
    quantity: int
    price: int
    time_in_force: int = DAY


@dataclass(frozen=True)
class SessionOrder:
    """An order of our own, sent by a partition's session (through the card if it owns it)."""

    partition: int
    order_book_id: int
    side: str
    quantity: int
    price: int
    time_in_force: int = DAY


@dataclass(frozen=True)
class SessionCancel:
    partition: int
    token: str


@dataclass(frozen=True)
class SetHeartbeat:
    on: bool


class Tap(Protocol):
    """Observe one card or model run from the owner thread."""

    def start(self, bus: CsrBus) -> CsrBus: ...
    def on_frames(self, frames: list[RxFrame]) -> None: ...
    def on_records(self, records: list[LogRecord]) -> None: ...
    def stop(
        self, bus: CsrBus, drain: Callable[[], tuple[list[RxFrame], list[LogRecord]]]
    ) -> None: ...


@dataclass(frozen=True)
class AddTap:
    tap: Tap


@dataclass(frozen=True)
class RemoveTap:
    pass


Command = (
    Kill | Unkill | DisarmAll | ApplyRules | ValidateRules | GetRules | GetTelemetry | Rearm | TopUp
    | SetGlobals
    | SetStrategy | SetBot | PlayerOrder | SessionOrder | SessionCancel | SetHeartbeat
    | AddTap | RemoveTap
)  # fmt: skip


@dataclass
class Ticket:
    """A submitted command; `wait` gives its result once the owner thread has run it."""

    command: Command
    done: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: Exception | None = None

    def wait(self, timeout: float = 5.0) -> object:
        if not self.done.wait(timeout):
            raise TimeoutError(f"{self.command} did not run within {timeout} s")
        if self.error is not None:
            raise self.error
        return self.result


# ---------------------------------------------------------------------------- snapshots

LevelRow = tuple[int, int, int]  # price, quantity, orders


@dataclass(frozen=True)
class SessionView:
    partition: int
    username: str
    state: str
    on_card: bool
    orders: int
    live: int
    by_trigger: int
    fills: int
    heartbeats_sent: int


@dataclass(frozen=True)
class BookView:
    order_book_id: int
    symbol: str
    partition: int  # whose session trades it
    state: str
    host_bids: tuple[LevelRow, ...]
    host_asks: tuple[LevelRow, ...]
    exchange_bids: tuple[LevelRow, ...]
    exchange_asks: tuple[LevelRow, ...]
    match: bool  # every level, not only those shown


@dataclass(frozen=True)
class TradeView:
    t_ns: int
    order_book_id: int
    price: int
    quantity: int
    match: int
    buyer: str  # the owners on each side: an account, a bot or the other player
    seller: str


@dataclass(frozen=True)
class BotView:
    name: str
    kind: str
    enabled: bool
    rate_hz: float
    actions: int
    orders: int
    fills: int
    traded: int


@dataclass(frozen=True)
class Snapshot:
    version: int
    t_ns: int
    mode: str
    executor: str
    strategy: bool
    killed: bool
    watchdog_expired: bool
    heartbeat: bool
    heartbeats: int
    sessions: tuple[SessionView, ...]
    books: tuple[BookView, ...]
    trades: tuple[TradeView, ...]  # the latest, oldest first
    rules: tuple[RuleStats, ...]
    counters: tuple[tuple[str, int], ...]  # the trigger's outcome counters
    bots: tuple[BotView, ...]
    exchange: tuple[tuple[str, int], ...]  # the exchange's checks: tokens, throttle, ...
    frames: int  # frames seen on the cable
    actions: tuple[tuple[int, str], ...]  # what the console did, with the model time
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# ---------------------------------------------------------------------------- the runtime


STEP_PHASES = ("commands", "exchange", "capture", "card rx", "books", "sessions", "card", "publish")


def check_config(c: Config) -> None:
    """Raise ConsoleError if a runtime could not run with `c`, before anything is opened: a
    restart checks this before it stops the runtime it would replace."""
    if c.mode is not Mode.MOCK and not c.exchange:
        raise ConsoleError(f"{c.mode.value} mode needs the exchange daemon's control socket")
    if c.mode is Mode.HW and c.executor is ExecutorKind.MODEL:
        raise ConsoleError("the model executor needs the card model: use --executor host or card")
    if c.mode is not Mode.HW and c.executor is ExecutorKind.CARD:
        raise ConsoleError("the card executor needs hw mode")
    if len(c.accounts) != len({s.partition for s in c.instruments}):
        raise ConsoleError("one account per partition")
    if c.watchdog_ms <= c.heartbeat_ms:
        raise ConsoleError("the watchdog must be longer than the heartbeat period")


def latency_source(mode: Mode) -> str:
    """The capture rows latency is timed from. The lab and netns modes always have the cable
    model's rows, while the daemon's wire rows need its optional --capture; hw mode has no cable
    model, and the daemon captures the X520's port."""
    return "wire" if mode is Mode.HW else "cable"


class Runtime:
    def __init__(self, config: Config | None = None) -> None:
        self.config = c = config or Config()
        check_config(c)
        specs = list(c.instruments)
        t2t_on = c.executor is ExecutorKind.MODEL
        self.venue: Venue
        if c.mode is Mode.MOCK:
            lab = Lab(Exchange(specs, list(c.accounts)), flows=len(c.accounts), t2t=t2t_on)
            players = Players(lab.exchange, standard_bots(specs, c.seed), lab.t)
            for spec in specs:
                players.set_mid(spec.order_book_id, c.mid)
            self.venue = LabVenue(lab, players)
        elif c.mode is Mode.HW:  # the same daemon, with the card on the far end of a fibre
            try:
                bus = XdmaBus.open(c.pci_address or None, dma_regions=DMA_REGIONS)
                try:
                    nic = Nic(bus)
                except BaseException:  # the venue owns the bus once it has it, not before
                    bus.close()
                    raise
                self.venue = HwVenue(c.exchange, Profile(), nic, c.depth)
            except (OSError, ValueError, ControlError, BusError, NicError) as e:
                raise ConsoleError(f"the card at {c.pci_address or 'the first slot'}: {e}") from e
        else:  # the daemon has the same instruments and accounts as the defaults here
            card = MockNic(flows=len(c.accounts), t2t=t2t_on)
            try:
                self.venue = DaemonVenue(c.exchange, Profile(), card, c.depth)
            except (OSError, ValueError, ControlError) as e:
                raise ConsoleError(f"the exchange daemon at {c.exchange}: {e}") from e
        self.sessions: list[OrderSession] = []
        self._tap: tuple[Tap, CsrBus] | None = None
        self._closed = False
        self.actions: deque[tuple[int, str]] = deque(maxlen=200)
        self.errors: deque[str] = deque(maxlen=50)
        try:
            self._set_up(c, specs)
        except BaseException:  # a runtime that never ran must not hold the TAP or a login
            self._log_out(timeout=1.0)
            self.venue.close()
            raise

    def _set_up(self, c: Config, specs: list[InstrumentSpec]) -> None:
        self.exchange_fills: list[Fill] = []  # ours, as the exchange matched them
        self.trades: deque[TradeView] = deque(maxlen=100)
        self._ours = {a.username for a in c.accounts}
        p = self.venue.profile
        self._feed = ipaddress.IPv4Address(p.feed_group).packed + p.feed_udp_port.to_bytes(2, "big")
        self.capture = Capture(p.feed_udp_port)
        self.cable_frames = 0
        self.latency = Latency(source=latency_source(c.mode))
        self._setting_up = True  # waits while setting up let the lab run
        self.shares: list[PortShare] = []
        # the lab's exchange is new, but the daemon's has seen the tokens of earlier runs today
        run_ms = 0 if self.venue.modelled else self.venue.t % NS_PER_DAY // 10**6
        run = run_ms * TOKENS_PER_MS
        # and its kernel holds the last run's connections in TIME_WAIT for a minute, where a SYN
        # from the same port is refused unless its sequence number happens to be higher
        ports = run_ms // 100 % PORT_RUNS * len(c.accounts)  # a start takes longer than 100 ms
        for i, account in enumerate(c.accounts):
            share = PortShare(self.venue.nic)
            client = TcpClient(
                share, 0, Endpoint(p.card_mac, p.card_ip, p.local_ports[i] + ports), p.exchange_ip,
                p.session_ports[i], now=self._clock, rto=0.05,
            )  # fmt: skip
            self.shares.append(share)
            self.sessions.append(
                OrderSession(
                    client,
                    account.username,
                    account.password,
                    self._clock,
                    token_base=max(1, i * TOKEN_RANGE + run),
                )
            )
        self.market = MarketBook()
        self.trigger_baseline: dict[Reason, int] = {}
        # A killed console can leave flows on the NIC, even if the next run trades on the host.
        flows = self.venue.nic.flows()
        owned = [i for i in range(flows.count) if flows.state(i).fpga]
        self.host: HostExecutor | None = None
        if c.executor is ExecutorKind.HOST:
            # The host controller cannot disarm the NIC's trigger. A plain NIC has no trigger.
            bus = self.venue.nic.bus
            if owned and not (isinstance(bus, MockNic) and bus.t2t is None):
                try:
                    block = T2t(bus)
                except (T2tError, BusError):  # an image without the block: nothing to disarm
                    pass
                else:
                    Controller(block).disarm_all()
            # the exchange stamps the wire with the venue's clock: real time unless modelled
            wall = (lambda: self.venue.t) if self.venue.modelled else time.time_ns
            self.host = HostExecutor(
                dict(enumerate(self.sessions)), self.cycles, (p.feed_group, p.feed_udp_port), wall
            )
            self.controller = self.host.controller
            self.latency.sends = self.host.sends
        else:
            try:
                self.controller = Controller(T2t(self.venue.nic.bus))
            except (T2tError, BusError) as e:
                if c.executor is not ExecutorKind.CARD:
                    raise
                raise ConsoleError(
                    f"cannot open the tick-to-trade block ({e}). "
                    "Load top_t2t_pcie.bit built with make t2t-pcie-bit"
                ) from e
            if c.executor is ExecutorKind.CARD or owned:
                # The card keeps the previous run's tables across a restart. Its rules must
                # have no credits when the new sessions take over the same flow numbers.
                self.controller.disarm_all()
            if c.executor is ExecutorKind.CARD:
                # The log and free-running counters survive too. Keep the old records
                # out of the new controller's rule stats and latency samples.
                self.controller.t2t.read_log()
                self.trigger_baseline = self.controller.t2t.counters()
        for i in owned:
            flows.take_back(i)
        self.framers = {
            i: (lambda packet, s=s: s.client.stamped_frame(packet, TOKEN))
            for i, s in enumerate(self.sessions)
        }
        self.watchdog = c.watchdog_ms * CARD_HZ // 1000  # cycles
        self.lifter = BboLifter(
            [
                Book(
                    spec.order_book_id,
                    spec.partition,
                    1,
                    orders=c.orders_per_book,
                    # in a busy book a speculative fire poisons on every other Add, and the
                    # poison limiter then holds the fires that would have matched
                    mode="confirmed",
                )
                for spec in specs
            ],
            Globals(arm_all=True, hb_timeout=self.watchdog),
        )
        self.runner = Runner(self.lifter, self.controller, self.framers, self.card)
        self.strategy_on = True
        self.rules_source = "strategy"  # until a fixed set is applied
        self._next_refill = self.venue.t + int(c.budget_period_s * 1e9)
        self.book_match: dict[int, bool] = {}  # by book, the last time the feed positions agreed
        self.book_checks = self.book_mismatches = 0
        self._judged_seq: int | None = None
        self._events_seen = 0  # disarm events by the last refill
        self._refill_held = False  # a disarm since: only a re-arm by hand gives credits back
        self.heartbeat_on = True
        self.heartbeats = 0
        self.last_kick_ns = self.venue.t  # the runtime kicks the watchdog as it starts
        self.longest_kick_gap_ns = 0  # since the heartbeat was last switched on
        self._kick_judged = True  # False for the first kick after the heartbeat is switched on
        GcPauses.install()
        self.counters: Counter[Reason] = Counter()
        self._fills_seen = [0] * len(self.sessions)
        self._orders_seen = [0] * len(self.sessions)
        self._open_fires: list[set[str]] = [set() for _ in self.sessions]  # by flow
        self._commands: deque[Ticket] = deque()
        self._lock = threading.Lock()
        self._published = threading.Condition()
        self._snapshot: Snapshot | None = None
        self._version = 0
        self._steps = 0
        self._next_beat = self.venue.t
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._failed = False  # the owner thread died: commands are refused until a new start

        for packet in self.venue.replay():  # the feed so far, if the exchange started earlier
            self.market.on_packet(packet)
        for s in self.sessions:
            s.login()
        if self.host is None:
            for i, s in enumerate(self.sessions):
                s.hand_off(self.venue.nic.flows(), i)
        # armed once the replay and the logins are done: they take wall time on the wire, and
        # nothing kicks the watchdog while they wait
        t2t = self.controller.t2t
        t2t.regs.write("hb_timeout", self.watchdog)
        t2t.kick()
        self.last_kick_ns = self.venue.t
        self._next_beat = self.venue.t + c.heartbeat_ms * 1_000_000
        self._setting_up = False
        self.run(0.3)  # the directory, the states and the first quotes
        self._log("started")
        self._publish()

    # ------------------------------------------------------------------ time

    def cycles(self) -> int:
        """The simulated trigger's time base, from the venue's clock."""
        return (self.venue.t - self.venue.start_ns) * CARD_HZ // 1_000_000_000

    def _clock(self) -> float:
        if self._setting_up:  # a login waits on its clock: let the venue run meanwhile
            self._advance([])  # not timed: no step is running
        return self.venue.t / 1e9

    # ------------------------------------------------------------------ the owner thread

    def submit(self, command: Command) -> Ticket:
        ticket = Ticket(command)
        with self._lock:
            if self._failed:
                ticket.error = ConsoleError("the runtime stopped")
                ticket.done.set()
            else:
                self._commands.append(ticket)
        return ticket

    def start(self, speed: float = 1.0) -> None:
        """Step in a thread of its own, `speed` times real time."""
        if self._thread is not None:
            raise ConsoleError("already running")
        self._stop.clear()
        self._failed = False
        self._thread = threading.Thread(target=self._loop, args=(speed,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        thread = self._thread  # read once: a failing loop clears it from its own thread
        if thread is not None:
            self._stop.set()
            thread.join()
            self._thread = None
            self._refuse_waiting()

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self, timeout: float = 1.0) -> None:
        """Stop, log the sessions out and let go of the venue. The daemon's exchange outlives this
        runtime: a session left open there would refuse the next login of its account. Closing
        again does nothing."""
        self.stop()
        if self._closed:
            return
        self._closed = True
        try:
            try:
                if self._tap is not None:
                    self._remove_tap()
            finally:
                self._log_out(timeout)
        finally:
            self.venue.close()

    def _log_out(self, timeout: float) -> None:
        self._setting_up = True  # the logouts wait on the clock: let the venue run meanwhile
        for s in self.sessions:
            try:
                if s.on_card:
                    s.take_back()
                if s.state is SessionState.OPEN:
                    s.logout(timeout)
            except Exception as e:  # the rest still log out, and the venue still closes
                self._error(f"{s.username}: logout: {e}")

    def _refuse_waiting(self) -> None:
        """Nothing runs the commands still queued, or any that come: fail them now."""
        with self._lock:
            self._failed = True
            waiting, self._commands = list(self._commands), deque()
        for ticket in waiting:
            ticket.error = ConsoleError("the runtime stopped")
            ticket.done.set()

    def _loop(self, speed: float) -> None:
        wall0, t0 = time.monotonic(), self.venue.t
        try:
            while not self._stop.is_set():
                self.step()
                if not self.venue.modelled:  # the wall clock: the venue's step waits on the TAP
                    continue
                ahead = (self.venue.t - t0) / 1e9 / speed - (time.monotonic() - wall0)
                if ahead > 0:
                    time.sleep(ahead)
        except Exception as e:  # the loop is dead: say so, and fail what is still waiting
            self._error(f"the runtime stopped: {type(e).__name__}: {e}")
            self._refuse_waiting()
            self._thread = None
            self._publish()

    def run(self, seconds: float) -> None:
        """Step for `seconds` of the venue's time here, for a caller that owns the runtime."""
        if self._thread is not None and threading.current_thread() is not self._thread:
            raise ConsoleError("the runtime is running in its own thread")
        end = self.venue.t + int(seconds * 1e9)
        while self.venue.t < end:
            self.step()

    def step(self) -> None:
        """One step of the whole loop: commands, then the venue's step, then the host."""
        marks = [time.perf_counter_ns()]
        self._run_commands()
        marks.append(time.perf_counter_ns())
        self._advance(marks)
        self._judge_books()
        marks.append(time.perf_counter_ns())
        for i, s in enumerate(self.sessions):
            try:
                s.poll()
            except Exception as e:  # the session is shown as it is; the loop carries on
                self._error(f"{s.username}: {e}")
            for fill in s.fills[self._fills_seen[i] :]:
                order = s.orders.get(fill.token)
                if order is not None and self.strategy_on:  # off, its rules are disarmed
                    self.runner.on_fill(fill, order.order_book_id)
            self._fills_seen[i] = len(s.fills)
            self._report_done(i, s)
        marks.append(time.perf_counter_ns())
        if self.heartbeat_on and self.venue.t >= self._next_beat:
            self.controller.t2t.kick()
            self._judge_kick()
            self.last_kick_ns = self.venue.t
            self.heartbeats += 1
            self._next_beat = self.venue.t + self.config.heartbeat_ms * 1_000_000
        self._drain_records()
        self._refill_budget()
        marks.append(time.perf_counter_ns())
        self._steps += 1
        if self._steps % self.config.snapshot_every == 0:
            self._publish()
        marks.append(time.perf_counter_ns())
        self._judge_step(marks)

    def _judge_step(self, marks: list[int]) -> None:
        """Log a step that took a quarter of the watchdog, with where its time went: the loop
        kicks only between steps, so a step that long can let the watchdog expire."""
        if (marks[-1] - marks[0]) * 4 <= self.config.watchdog_ms * 1_000_000:
            return
        parts = ", ".join(
            f"{name} {(b - a) // 1_000_000}"
            for name, (a, b) in zip(STEP_PHASES, pairwise(marks), strict=True)
        )
        self._log(f"slow step: {(marks[-1] - marks[0]) // 1_000_000} ms ({parts} ms)")

    def _judge_kick(self) -> None:
        """Keep the longest gap between kicks, and log a gap past half the watchdog: it means
        the loop stalled, and a stall past the whole watchdog disarms every rule."""
        gap = self.venue.t - self.last_kick_ns
        if not self._kick_judged:  # the gap since a heartbeat switched off by hand is intended
            self._kick_judged = True
            return
        self.longest_kick_gap_ns = max(self.longest_kick_gap_ns, gap)
        if gap * 2 > self.config.watchdog_ms * 1_000_000:
            self._log(
                f"heartbeat late: {gap // 1_000_000} ms since the last kick, against a"
                f" {self.config.watchdog_ms} ms watchdog (longest full GC pause so far"
                f" {GcPauses.longest_ns // 1_000_000} ms)"
            )

    def _refill_budget(self) -> None:
        """Each `budget_period_s` the strategy's rules get their budget back. The budget stays a
        cap on orders per period; a disarm (the card's or the operator's) is never undone here."""
        if len(self.controller.events) > self._events_seen:
            self._events_seen = len(self.controller.events)
            self._refill_held = True
        period = int(self.config.budget_period_s * 1e9)
        if not period or self.venue.t < self._next_refill:
            return
        self._next_refill = self.venue.t + period
        if not self.strategy_on or self.rules_source != "strategy" or self.controller.t2t.killed:
            return
        if self.controller.image is None:  # slow logins can outlast a period: no rules yet
            return
        if self._refill_held:
            self._log("budget refill held: a disarm since the last; switch the strategy off and on")
            return
        self._new_budget()

    def _report_done(self, flow: int, s: OrderSession) -> None:
        """The card counts each committed order of a flow until the host reports it done: tell
        it as each one the trigger sent ends, or a `max_outstanding` cap would hold for good. With
        the host executor the block's orders go out through the session, so they are its fires."""
        if len(s.orders) > self._orders_seen[flow]:
            new = islice(s.orders.values(), self._orders_seen[flow], None)
            fired = self.host.fired if self.host is not None else set()
            for o in new:
                if o.by_trigger or o.token in fired:
                    self._open_fires[flow].add(o.token)
                    fired.discard(o.token)  # seen: the set holds only orders not yet looked at
            self._orders_seen[flow] = len(s.orders)
        ended = {t for t in self._open_fires[flow] if s.orders[t].status in ENDED}
        if ended:
            self._open_fires[flow] -= ended
            self.controller.t2t.report_done(flow, len(ended))

    def _advance(self, marks: list[int]) -> None:
        """A step of the venue, then the frames the port received go where they belong. Each part
        ends with a mark, for _judge_step."""
        v = self.venue
        if v.card is not None:
            v.card.cycles = max(v.card.cycles, self.cycles())  # the card's clock keeps up
        self._on_fills(v.step())
        marks.append(time.perf_counter_ns())
        for c in v.captured:  # drained every step: the ring keeps the latest
            row = self.capture.add(c.time_ns, "cable", c.direction.value, c.frame, c.bad_fcs)
            self.latency.on_row(row)
        self.cable_frames += len(v.captured)
        v.captured.clear()
        for f in v.take_wire():  # the exchange's own copy, stamped by its kernel
            way = "to_card" if f.outgoing else "from_card"
            self.latency.on_row(self.capture.add(f.time_ns, "wire", way, f.frame))
        marks.append(time.perf_counter_ns())
        while rx := v.nic.receive(0):
            self._on_frames(rx)
        marks.append(time.perf_counter_ns())

    def _on_frames(self, rx: list[RxFrame]) -> None:
        if self._tap is not None:
            self._tap[0].on_frames(rx)
        for frame in rx:
            self.capture.add(self.venue.t, "host", "to_host", frame.data, frame.bad)
            if not frame.bad:
                self._route(frame)

    def _drain_records(self) -> list[LogRecord]:
        records = self.controller.drain()
        if self._tap is not None:
            self._tap[0].on_records(records)
        for r in records:
            self.counters[r.reason] += 1
        self.latency.on_records(records)
        return records

    def _on_fills(self, fills: list[Fill]) -> None:
        """Every fill the exchange made: ours, and each trade once (from its two fills)."""
        self.exchange_fills.extend(f for f in fills if f.owner in self._ours)
        sides: dict[int, dict[str, Fill]] = {}
        for f in fills:
            sides.setdefault(f.match_id, {})[f.side] = f
        for match, pair in sides.items():
            if "B" in pair and "S" in pair:
                b, s = pair["B"], pair["S"]
                self.trades.append(
                    TradeView(
                        b.time_ns, b.order_book_id, b.price, b.quantity, match, b.owner, s.owner
                    )
                )

    def _route(self, rx: RxFrame) -> None:
        frame = rx.data
        if frame[30:34] + frame[36:38] == self._feed:
            if self.host is not None:  # KILL holds its fires; it still follows the feed
                self.host.on_frame(frame)  # the block sees it before the books move
            for update in self.market.on_datagram(frame[UDP_PAYLOAD_AT:]):
                self._on_update(update)
            return
        route(rx, zip(self.shares, (s.client.local.port for s in self.sessions), strict=True))

    def _on_update(self, update: Update) -> None:
        if self._setting_up:  # no flows are up yet: the strategy starts with the next move
            return
        if self.strategy_on:
            self.runner.on_update(update, self.market)
        else:
            self.controller.on_update(update, self.market)

    def card(self) -> Card:
        """Open sessions, handed to the flow table when the trigger owns them."""
        up = frozenset(
            i
            for i, s in enumerate(self.sessions)
            if s.state is SessionState.OPEN and (s.on_card or self.host is not None)
        )
        return Card.of(self.controller.t2t, up, self.market.instruments)

    # ------------------------------------------------------------------ commands

    def _set_bus(self, bus: CsrBus) -> None:
        # Flows already handed to sessions keep the NIC's register block.
        nic = self.venue.nic
        nic.bus = nic.regs.bus = self.controller.t2t.regs.bus = bus

    def _remove_tap(self) -> None:
        if self._tap is None:
            raise ConsoleError("no tap installed")
        tap, bus = self._tap
        self._tap = None
        self._set_bus(bus)
        tap.stop(bus, self._drain_tap)

    def _drain_tap(self) -> tuple[list[RxFrame], list[LogRecord]]:
        frames = self.venue.nic.receive(0)
        self._on_frames(frames)
        return frames, self._drain_records()

    def _run_commands(self) -> None:
        while True:
            with self._lock:
                if not self._commands:
                    return
                ticket = self._commands.popleft()
            try:
                ticket.result = self._do(ticket.command)
            except Exception as e:
                ticket.error = e
                self._log(f"refused {type(ticket.command).__name__}: {e}")
            ticket.done.set()

    def _do(self, cmd: Command) -> object:
        if isinstance(cmd, AddTap):
            if self.host is not None:
                raise ConsoleError("a tap needs the card or model executor")
            if self._tap is not None:
                raise ConsoleError("a tap is already installed")
            bus = self.venue.nic.bus
            self._set_bus(cmd.tap.start(bus))
            self._tap = cmd.tap, bus
        elif isinstance(cmd, RemoveTap):
            self._remove_tap()
        elif isinstance(cmd, Kill):
            self.controller.kill()
            self._log("KILL set")
        elif isinstance(cmd, Unkill):
            if cmd.confirm != UNKILL_CONFIRM:
                raise ConsoleError(f"type {UNKILL_CONFIRM!r} to clear KILL")
            self.controller.unkill()
            self._log("KILL cleared")
        elif isinstance(cmd, DisarmAll):
            self.controller.disarm_all()
            self._refill_held = True
            self._log("disarmed all")
        elif isinstance(cmd, ApplyRules):
            return self._apply_rules(cmd.rules)
        elif isinstance(cmd, SetGlobals):
            live = self._editable("change the globals")
            changed = RuleSet.from_dict(
                {"globals": {**asdict(live.globals), **dict(cmd.changes)}}
            ).globals
            return self._apply_rules(replace(live, globals=changed))
        elif isinstance(cmd, ValidateRules):
            rules, problems = self._checked(cmd.rules)
            return Proposal(tuple(problems), tuple(diff(self._live(), rules)))
        elif isinstance(cmd, GetTelemetry):
            return collect(self)
        elif isinstance(cmd, GetRules):
            source = "none" if self._live() is None else self.rules_source
            return RulesView(source, self._live(), tuple(self.controller.rule_stats()))
        elif isinstance(cmd, Rearm):
            live = self._editable("re-arm")
            known = {r.name for r in live.rules}
            unknown = sorted(set(cmd.names or ()) - known)
            if unknown:
                raise ConsoleError(f"no rule {', '.join(unknown)}")
            if cmd.names == ():
                raise ConsoleError("name a rule to re-arm, or none for all")
            self.controller.rearm(cmd.names)
            self._log(f"re-armed {', '.join(cmd.names) if cmd.names else 'every rule'}")
        elif isinstance(cmd, TopUp):
            live = self._editable("top up")
            names = [r.name for r in live.rules]
            if cmd.name not in names:
                raise ConsoleError(f"no rule {cmd.name}")
            i = names.index(cmd.name)
            t2t = self.controller.t2t
            if not 0 < cmd.credits <= CREDIT_MAX - t2t.credit(i):
                raise ConsoleError(f"a rule holds at most {CREDIT_MAX} credits")
            t2t.add_credit(i, cmd.credits)
            self._log(f"topped up {cmd.name} by {cmd.credits}")
        elif isinstance(cmd, SetStrategy):
            self._set_strategy(cmd.on)
        elif isinstance(cmd, SetBot):
            if cmd.name not in {b.name for b in self.venue.bots()}:
                raise ConsoleError(f"no bot {cmd.name!r}")
            if cmd.rate_hz is not None and cmd.rate_hz <= 0:
                raise ConsoleError("a bot's rate must be positive")
            bot = self.venue.set_bot(cmd.name, cmd.enabled, cmd.rate_hz)
            self._log(f"bot {bot.name}: {'on' if bot.enabled else 'off'} at {bot.rate_hz} Hz")
        elif isinstance(cmd, PlayerOrder):
            self.venue.enter(
                cmd.order_book_id, cmd.side, cmd.quantity, cmd.price, cmd.time_in_force
            )
            self._log(f"player {cmd.side} {cmd.quantity} @ {cmd.price} on {cmd.order_book_id}")
        elif isinstance(cmd, SessionOrder):
            order = self._session(cmd.partition).enter(
                cmd.order_book_id, cmd.side, cmd.quantity, cmd.price, cmd.time_in_force
            )
            self._log(f"order {order.token}: {cmd.side} {cmd.quantity} @ {cmd.price}")
            return order.token
        elif isinstance(cmd, SessionCancel):
            self._session(cmd.partition).cancel(cmd.token)
            self._log(f"cancel {cmd.token}")
        elif isinstance(cmd, SetHeartbeat):
            self.heartbeat_on = cmd.on
            self._kick_judged = not cmd.on and self._kick_judged
            self._log(f"heartbeat {'on' if cmd.on else 'off'}")
        return None

    def _live(self) -> RuleSet | None:
        image = self.controller.image
        return None if image is None else image.ruleset

    def _editable(self, what: str) -> RuleSet:
        """The live fixed rule set; ConsoleError if there is none, or the strategy owns them."""
        if self.strategy_on:
            raise ConsoleError(f"the strategy owns the rules: switch it off to {what}")
        live = self._live()
        if live is None:
            raise ConsoleError("no rules are live")
        return live

    def _checked(self, rules: RuleSet) -> tuple[RuleSet, list[Problem]]:
        """The set as it would be applied, and what stops it."""
        if not rules.globals.hb_timeout:  # the runtime is the heartbeat: keep its watchdog
            rules = replace(rules, globals=replace(rules.globals, hb_timeout=self.watchdog))
        problems: list[Problem] = validate(rules, self.card())
        beat = self.config.heartbeat_ms * CARD_HZ // 1000
        if rules.globals.hb_timeout <= beat:
            problems.append(Problem("", "globals: hb_timeout is not longer than the heartbeat"))
        return rules, problems

    def _apply_rules(self, proposed: RuleSet) -> list[Problem]:
        """A set that fails validation changes nothing: the result is its problems."""
        rules, problems = self._checked(proposed)
        if problems:
            return problems
        self.controller.apply(compile_image(rules, self.framers))
        self.strategy_on = False
        self.rules_source = "fixed"
        self._log(f"applied {len(rules.rules)} rules; strategy off")
        return problems

    def _set_strategy(self, on: bool) -> None:
        """Off disarms every rule, so nothing trades at a limit the strategy no longer moves.
        On puts its rules back from the current books, with a new budget."""
        if on and not self.strategy_on:
            applied = self.runner.applied
            self.lifter.limits.clear()  # every book's limit is new
            for spec in self.config.instruments:
                top = Update("add", spec.order_book_id, 0, 0, top_changed=True)
                self.runner.on_update(top, self.market)
            if self.runner.applied == applied:  # refused, or no book to trade: nothing changed
                why = self.runner.refused[-1][1] if self.runner.refused else []
                reasons = "; ".join(p.message for p in why) or "no book has a two-sided market"
                raise ConsoleError(f"the strategy's rules were refused: {reasons}")
            self.strategy_on = True
            self.rules_source = "strategy"  # until a fixed set is applied
            self._new_budget()
            self._refill_held = False
        elif not on:
            self.strategy_on = False
            self.controller.disarm_all()
        self._log(f"strategy {'on' if on else 'off'}")

    def _new_budget(self) -> None:
        """The strategy's rules get their credits back, only where the book trades."""
        image = self.controller.image
        assert image is not None
        for i, rule in enumerate(image.ruleset.rules):
            live = self._continuous(rule.order_book_id)
            self.controller.t2t.set_credit(i, rule.credits if live else 0)

    def _continuous(self, order_book_id: int) -> bool:
        inst = self.market.instruments.get(order_book_id)
        return inst is not None and inst.state == CONTINUOUS

    def _session(self, partition: int) -> OrderSession:
        if not 0 <= partition < len(self.sessions):
            raise ConsoleError(f"no partition {partition}")
        return self.sessions[partition]

    def _log(self, text: str) -> None:
        self.actions.append((self.venue.t, text))

    def _error(self, text: str) -> None:
        if not self.errors or self.errors[-1] != text:
            self.errors.append(text)

    # ------------------------------------------------------------------ snapshots

    def follow(self, version: int) -> None:
        """Take over from a runtime whose last snapshot was `version`, before `start`: this one's
        go on from there, so a stream that follows both never sees the versions go back."""
        if self._thread is not None:
            raise ConsoleError("follow before start")
        self._version = max(self._version, version)
        self._publish()

    def snapshot(self) -> Snapshot:
        """The latest published view (one is published as the runtime starts)."""
        with self._published:
            assert self._snapshot is not None
            return self._snapshot

    def wait_snapshot(self, after: int, timeout: float = 1.0) -> Snapshot:
        """The first snapshot with a version past `after`, or the latest at the timeout."""
        with self._published:
            self._published.wait_for(
                lambda: self._snapshot is not None and self._snapshot.version > after, timeout
            )
        return self.snapshot()

    def _publish(self) -> None:
        view = self._view()
        with self._published:
            self._snapshot = view
            self._published.notify_all()

    def _view(self) -> Snapshot:
        self._version += 1
        sessions = tuple(self._session_view(i, s) for i, s in enumerate(self.sessions))
        if self._closed:  # a failed restart still publishes its error after releasing the bus
            return replace(
                self.snapshot(), version=self._version, sessions=sessions, errors=tuple(self.errors)
            )
        c, t2t = self.config, self.controller.t2t
        return Snapshot(
            version=self._version,
            t_ns=self.venue.t,
            mode=c.mode.value,
            executor=c.executor.value,
            strategy=self.strategy_on,
            killed=t2t.killed,
            watchdog_expired=t2t.watchdog_expired,
            heartbeat=self.heartbeat_on,
            heartbeats=self.heartbeats,
            sessions=sessions,
            books=tuple(self._book_view(spec) for spec in c.instruments),
            trades=tuple(self.trades),
            rules=tuple(self.controller.rule_stats()),
            counters=tuple((k.name, v) for k, v in sorted(self.counters.items())),
            bots=tuple(
                BotView(
                    b.name, b.kind, b.enabled, b.rate_hz, b.actions, b.orders, b.fills, b.traded
                )
                for b in self.venue.bots()
            ),
            exchange=tuple(self.venue.stats().items()),
            frames=self.cable_frames,
            actions=tuple(self.actions),
            errors=tuple(self.errors),
        )

    def _session_view(self, i: int, s: OrderSession) -> SessionView:
        orders = s.orders.values()
        return SessionView(
            i, s.username, s.state.value, s.on_card, len(s.orders), len(s.live()),
            sum(o.by_trigger for o in orders), len(s.fills), s.heartbeats_sent,
        )  # fmt: skip

    def _sides(self, obid: int) -> dict[str, tuple[list[LevelRow], list[LevelRow]]]:
        """Each side's ladder in the host book and the exchange's, as deep as the exchange's."""
        host = self.market.book(obid)
        deep = self.venue.book_depth  # the daemon's ladders are cut: compare as deep
        return {
            side: (
                [(lv.price, lv.quantity, lv.orders) for lv in host.depth(side)][:deep],
                self.venue.depth(obid, side),
            )
            for side in "BS"
        }

    def _judge_books(self) -> None:
        """Against the daemon, the ladders come from its last poll: they equal the host book only
        when the host has applied the same feed messages. Judge the books then, and keep it."""
        seq = self.venue.ladder_seq()
        expected = self.market.sequencer.expected
        if self.venue.modelled or seq is None or seq == self._judged_seq:
            return
        if expected is None or expected - 1 != seq:
            return
        self._judged_seq = seq
        for spec in self.config.instruments:
            same = all(h == e for h, e in self._sides(spec.order_book_id).values())
            self.book_match[spec.order_book_id] = same
            self.book_checks += 1
            if not same:
                self.book_mismatches += 1
                self._log(f"{spec.symbol}: the host book differs from the exchange's at {seq}")

    def _book_view(self, spec: InstrumentSpec) -> BookView:
        n = self.config.depth
        obid = spec.order_book_id
        sides = self._sides(obid)
        live = all(h == e for h, e in sides.values())  # modelled: read at the same instant
        inst = self.market.instruments.get(obid)
        return BookView(
            obid, spec.symbol, spec.partition, inst.state if inst else "",
            tuple(sides["B"][0][:n]), tuple(sides["S"][0][:n]),
            tuple(sides["B"][1][:n]), tuple(sides["S"][1][:n]),
            live if self.venue.modelled else self.book_match.get(obid, live),
        )  # fmt: skip
