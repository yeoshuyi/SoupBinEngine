"""cocotb tests for t2t_risk against the card model (MockT2t): random register writes (credits,
arm_all, limits, periods, timeouts, risk_status clears, outstanding reports), kicks, kill and
unkill, link drops and session ends, triggers on random entries, and their commits and poisons
some cycles later. The model is stepped a cycle at a time: its timers, then the cycle's events in
the order the wired modules take them (commit, host write, disarm). In every cycle the read-backs,
the gates' answer for the selected entry and for entries in reasons (all of them every few
cycles), and the disarm records are the model's."""

from __future__ import annotations

import os
import random
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from sw.hal.mock_t2t import MockT2t, Order
from sw.hal.regmaps.t2t import BLOCK
from sw.hal.t2t import KILL_KEY, CamEntry, LogRecord, Reason, Table, word
from tb.runner import run

N = 64
LOCKED = 0b11
GATE_REASONS = (
    Reason.KILL, Reason.WATCHDOG, Reason.DISARMED, Reason.NO_CREDIT, Reason.NOT_OWNED,
    Reason.BAD_TEMPLATE, Reason.OUTSTANDING, Reason.BUCKET, Reason.POISON_RATE,
)  # fmt: skip
PULSES = ("credit_cmd_wr", "kill_wr", "hb_wr", "hb_timeout_wr", "poison_clear",
          "outstanding_cmd_wr", "flow_end_valid", "fire", "stop", "commit", "poison")  # fmt: skip
VALUES = ("credit_cmd_entry", "credit_cmd_value", "credit_cmd_add", "credit_sel", "kill_set",
          "kill_clear", "kill_key", "hb_kick", "hb_timeout", "outstanding_cmd_flow",
          "outstanding_cmd_done", "flow_end_flow", "flow_end_ts", "sel", "fire_flow",
          "stop_reason", "commit_entry", "commit_flow", "now")  # fmt: skip


def pack(values: list[int], width: int) -> int:
    return sum(v << (width * i) for i, v in enumerate(values))


def unpack(value: int, width: int, count: int) -> list[int]:
    return [value >> (width * i) & ((1 << width) - 1) for i in range(count)]


class Card:
    """The card model, driven a cycle at a time by the test. Its disarms are held back until the
    cycle's commit and host write are in, since a disarm wins over both."""

    def __init__(self, flows: int) -> None:
        self.now = 0
        self.owned = [True] * flows
        self.flows = flows
        self.model = MockT2t(flows, lambda f: self.owned[f], lambda *_: (False, 0),
                             lambda: self.now, lambda: [True, True])  # fmt: skip
        self.records: list[LogRecord] = []
        self.due: list[tuple[Any, ...]] = []
        self.disarm = self.model._disarm
        self.cam = [CamEntry(1, 0, 0, True) for _ in range(N)]
        # the test brings the timers up to date itself
        setattr(self.model, "_catch_up", lambda *_, **__: None)  # noqa: B010
        setattr(self.model, "_disarm", lambda *a, **kw: self.due.append((a, kw)))  # noqa: B010
        setattr(self.model, "_log", lambda record, sent=None: self.records.append(record))  # noqa: B010

    def put(self, name: str, **fields: int) -> None:
        """A setting held in a register, without a write's side effects."""
        self.model._stored[BLOCK.register(name).address()] = word(name, **fields)

    def write(self, name: str, **fields: int) -> None:
        self.model.write32(BLOCK.register(name).address(), word(name, **fields))

    def set_cam(self, entry: int, row: CamEntry) -> None:
        self.cam[entry] = row
        self.model.banks[self.model.active][Table.CAM][entry] = row.words()

    def set_headers(self, ok: list[bool]) -> None:
        for f, there in enumerate(ok):
            self.model.banks[self.model.active][Table.HEADERS][f][12] = 100 if there else 0

    def gate(self, entry: int) -> int:
        """The reason the model's risk gates give a fire in the next cycle, 0 if none stops it:
        a trigger with no rules that finds the order port busy, so nothing is sent or taken."""
        model = self.model
        logged, limited, self.now = len(self.records), model.poison_limited, self.now + 1
        model.busy_until = 1 << 62
        model._attempt(entry, self.cam[entry], 0, Order(sof=self.now, feed=False))
        reason = Reason(self.records.pop().reason)
        assert len(self.records) == logged
        model.poison_limited, self.now = limited, self.now - 1
        return 0 if reason is Reason.BUSY else int(reason)


class Traffic:
    """The inputs' levels, which change now and then, and each cycle's random events."""

    def __init__(self, rng: random.Random, flows: int) -> None:
        self.rng, self.flows = rng, flows
        self.arm_all = 1
        self.bucket_period, self.bucket_burst = 40, 2
        self.poison_period, self.poison_burst = 60, 2
        self.max_out, self.ports = 3, 0b01
        self.header_ok = [True] * flows
        self.lock = LOCKED
        self.orders: list[tuple[int, int]] = []

    def flow(self) -> int:
        built = min(self.flows, 3)
        return self.rng.randrange(built) if self.rng.random() < 0.94 else self.rng.randrange(16)

    def entry(self) -> int:
        return self.rng.randrange(8) if self.rng.random() < 0.85 else self.rng.randrange(N)

    def cam_row(self) -> CamEntry:
        return CamEntry(1, self.flow(), 0, self.rng.random() < 0.9)

    def settle(self, card: Card) -> None:
        rng = self.rng

        def p(x: float) -> bool:
            return rng.random() < x

        if p(0.004):
            self.arm_all = int(p(0.9))
        if p(0.002):
            self.bucket_period = rng.choice([0, 1, 7, 40, 40, 200])
        if p(0.002):
            self.bucket_burst = rng.choice([0, 1, 2, 2, 8])
        if p(0.002):
            self.poison_period = rng.choice([0, 1, 60, 60, 400])
        if p(0.002):
            self.poison_burst = rng.choice([0, 1, 2, 2, 4])
        if p(0.003):
            self.max_out = rng.choice([0, 1, 3, 3, 255])
        if p(0.002):
            self.ports = rng.randrange(4)
        if p(0.004):
            self.header_ok = [p(0.85) for _ in range(self.flows)]
        if p(0.004):
            card.owned = [p(0.85) for _ in range(self.flows)]
        if p(0.01):
            card.set_cam(self.entry(), self.cam_row())
        card.put("ctrl", arm_all=self.arm_all)
        card.put("bucket_period", value=self.bucket_period)
        card.put("poison_period", value=self.poison_period)
        card.put("limits", bucket_burst=self.bucket_burst, poison_burst=self.poison_burst,
                 max_outstanding=self.max_out, disarm_ports=self.ports)  # fmt: skip
        card.set_headers(self.header_ok)


def drive_levels(dut: Any, card: Card, t: Traffic) -> None:
    dut.ctrl_arm_all.value = t.arm_all
    dut.bucket_period.value, dut.poison_period.value = t.bucket_period, t.poison_period
    dut.limits_bucket_burst.value, dut.limits_poison_burst.value = t.bucket_burst, t.poison_burst
    dut.limits_max_outstanding.value, dut.limits_disarm_ports.value = t.max_out, t.ports
    dut.header_ok.value = pack([int(h) for h in t.header_ok], 1)
    dut.flow_owned.value = pack([int(o) for o in card.owned], 1)
    dut.cam_valid.value = pack([int(c.valid) for c in card.cam], 1)
    dut.cam_flow.value = pack([c.flow for c in card.cam], 4)


async def start(dut: Any, card: Card, t: Traffic) -> None:
    Clock(dut.clk, 6206, unit="ps").start()
    for name in PULSES + VALUES:
        getattr(dut, name).value = 0
    t.settle(card)
    drive_levels(dut, card, t)
    dut.block_lock.value = LOCKED
    dut.rst.value = 1
    await ClockCycles(dut.clk, 2)
    await FallingEdge(dut.clk)
    dut.rst.value = 0


def host_events(card: Card, t: Traffic, cycle: int) -> dict[str, int]:
    """This cycle's inputs besides the levels and the fire logic's reports."""
    rng = t.rng

    def p(x: float) -> bool:
        return rng.random() < x

    ev: dict[str, int] = {"now": cycle, "credit_sel": rng.randrange(256)}
    if p(0.15):
        entry = t.entry() if p(0.95) else rng.randrange(N, 256)
        value = rng.choice([0, 1, 1, 2, 5, 200, 255])
        ev |= {"credit_cmd_wr": 1, "credit_cmd_entry": entry, "credit_cmd_value": value,
               "credit_cmd_add": int(p(0.5))}  # fmt: skip
    if p(0.0008) or (card.model.killed and p(0.02)):
        clear = card.model.killed
        ev |= {"kill_wr": 1, "kill_set": int(not clear or p(0.1)), "kill_clear": int(clear),
               "kill_key": KILL_KEY if p(0.8) else rng.getrandbits(16)}  # fmt: skip
    if p(0.006):
        ev |= {"hb_wr": 1, "hb_kick": int(p(0.9))}
    if p(0.001):
        ev |= {"hb_timeout_wr": 1, "hb_timeout": rng.choice([0, 30, 200, 600, 600])}
    if p(0.01):
        ev["poison_clear"] = 1
    if p(0.03):
        ev |= {"outstanding_cmd_wr": 1, "outstanding_cmd_flow": t.flow(),
               "outstanding_cmd_done": rng.choice([0, 1, 1, 2, 255])}  # fmt: skip
    if p(0.004):
        ev |= {"flow_end_valid": 1, "flow_end_flow": t.flow(),
               "flow_end_ts": rng.getrandbits(40)}  # fmt: skip
    if p(0.003):
        t.lock ^= 1 << rng.randrange(2)
    elif t.lock != LOCKED and p(0.05):
        t.lock = LOCKED
    return ev


def model_events(card: Card, t: Traffic, ev: dict[str, int], lost_lock: int) -> None:
    """The cycle's events in the model: the fire logic's, the host's writes, then the disarms."""
    model = card.model
    if ev.get("poison_clear"):
        card.write("risk_status", poison_limited=1)
    if ev.get("fire"):
        model.buckets[ev["fire_flow"]].take(t.bucket_period)
    if ev.get("stop") and ev["stop_reason"] == Reason.POISON_RATE:
        model.poison_limited = True
    if ev.get("poison"):
        model.poisons.take(t.poison_period)
        if t.poison_period and model.poisons.level == 0:
            model.poison_limited = True

    for port in range(2):
        if lost_lock >> port & 1:
            card.due.append(((Reason.DISARM_LINK, card.now), {"flow": port}))
    # A session end after a watchdog expiry or a link loss finds nothing armed.
    if ev.get("flow_end_valid") and not card.due:
        flow = ev["flow_end_flow"]
        entries = model._entries(lambda c: c.flow == flow)
        if entries:
            args = (Reason.DISARM_SESSION, ev["flow_end_ts"], entries)
            card.due.append((args, {"flow": flow}))

    if ev.get("commit"):
        entry, flow = ev["commit_entry"], ev["commit_flow"]
        model.credits[entry] = max(0, model.credits[entry] - 1)
    if ev.get("outstanding_cmd_wr"):
        card.write("outstanding_cmd", flow=ev["outstanding_cmd_flow"],
                   done=ev["outstanding_cmd_done"])  # fmt: skip
    if ev.get("commit"):
        model.outstanding[flow] = min(model.outstanding[flow] + 1, 0xFF)
    if ev.get("credit_cmd_wr"):
        card.write("credit_cmd", entry=ev["credit_cmd_entry"], value=ev["credit_cmd_value"],
                   add=ev["credit_cmd_add"])  # fmt: skip
    if ev.get("kill_wr"):
        card.write("kill", set=ev["kill_set"], clear=ev["kill_clear"], key=ev["kill_key"])
    if ev.get("hb_wr"):
        card.write("hb", kick=ev["hb_kick"])
    if ev.get("hb_timeout_wr"):
        card.write("hb_timeout", value=ev["hb_timeout"])

    for args, kwargs in card.due:
        card.disarm(*args, **kwargs)
    card.due.clear()


def check_readbacks(dut: Any, card: Card, sel: int) -> None:
    model, f = card.model, card.flows
    assert unpack(int(dut.credits.value), 8, N) == model.credits, card.now
    assert int(dut.credit.value) == model.credits[sel % N], card.now
    counts = unpack(int(dut.outstanding_count.value), 8, 16)
    assert counts[:f] == model.outstanding[:f] and not any(counts[f:]), card.now
    assert bool(int(dut.kill_killed.value)) == model.killed, card.now
    assert bool(int(dut.poison_limited.value)) == model.poison_limited, card.now


@cocotb.test()
async def the_unit_follows_the_card_model(dut: Any) -> None:
    flows = int(os.environ["T2T_FLOWS"])
    rng = random.Random(4700 + flows)
    card, t = Card(flows), Traffic(rng, flows)
    for e in range(N):
        card.set_cam(e, t.cam_row())
    await start(dut, card, t)
    model = card.model

    want, sel = int(Reason.NO_CREDIT), 0
    seen = {int(r): 0 for r in (0, *GATE_REASONS)}
    records: list[tuple[int, ...]] = []
    due_cycles: list[int] = []
    rec_cycles: list[int] = []
    lock = LOCKED
    wants = {e: int(Reason.NO_CREDIT) for e in range(N)}  # reasons, of some entries
    pick = random.Random(flows)  # apart, so the traffic stays what it was
    for cycle in range(40000):
        card.now = cycle
        t.settle(card)
        ev = host_events(card, t, cycle) | {"sel": sel}
        if rng.random() < 0.3:  # a trigger: the order goes if the gates let it
            flow = card.cam[sel].flow
            if want:
                ev |= {"stop": 1, "stop_reason": want}
            elif flow < flows:
                ev |= {"fire": 1, "fire_flow": flow}
                t.orders.append((sel, flow))
            seen[want] += 1
        if t.orders and rng.random() < 0.12:  # an order's last beat
            entry, flow = t.orders.pop(rng.randrange(len(t.orders)))
            if rng.random() < 0.6:
                ev |= {"commit": 1, "commit_entry": entry, "commit_flow": flow}
            else:
                ev["poison"] = 1
        for name in PULSES:
            getattr(dut, name).value = ev.get(name, 0)
        for name in VALUES:
            if name in ev:
                getattr(dut, name).value = ev[name]
        drive_levels(dut, card, t)
        dut.block_lock.value = t.lock

        await RisingEdge(dut.clk)
        check_readbacks(dut, card, ev["credit_sel"])
        model._timers(cycle)
        assert bool(int(dut.hb_expired.value)) == model.expired, cycle
        levels = unpack(int(dut.bucket_level.value), 8, 16)
        refilled = [b.refill(cycle, t.bucket_period, t.bucket_burst) for b in model.buckets]
        assert levels[:flows] == refilled[:flows], cycle
        assert levels[flows:] == [t.bucket_burst] * (16 - flows), "unbuilt flows read full"
        assert (int(dut.reason.value), int(dut.allow.value)) == (want, int(not want)), (cycle, sel)
        every = unpack(int(dut.reasons.value), 5, N)
        assert {e: every[e] for e in wants} == wants, cycle
        if int(dut.rec_valid.value):
            reason = int(dut.rec_reason.value)
            records.append((reason, int(dut.rec_entry.value), int(dut.rec_flow.value),
                            int(dut.rec_ts.value)))  # fmt: skip
            rec_cycles.append(cycle)
            assert int(dut.count_up.value) == 1 << reason
        else:
            assert int(dut.count_up.value) == 0
        assert not int(dut.rec_lost.value), cycle

        sel = t.entry()  # the next cycle's entry, whose answer comes from this cycle's state
        want = card.gate(sel)
        some = range(N) if cycle % 97 == 0 else pick.sample(range(N), 3)
        wants = {e: card.gate(e) for e in some}
        logged = len(card.records)
        model_events(card, t, ev, lock & ~t.lock & t.ports)
        lock = t.lock
        for _ in card.records[logged:]:  # one record a cycle, the first 2 cycles after its event
            due_cycles.append(max(cycle + 2, due_cycles[-1] + 1 if due_cycles else 0))
        await FallingEdge(dut.clk)

    model_records = [(r.reason, r.entry, r.flow, r.sof) for r in card.records]
    given = len(records)
    assert records == model_records[:given] and len(model_records) - given <= 2
    assert rec_cycles == due_cycles[:given]
    kinds = {r.reason for r in card.records}
    assert kinds == {Reason.WATCHDOG, Reason.DISARM_LINK, Reason.DISARM_SESSION}, kinds
    assert all(n > 50 for n in seen.values()), seen


@cocotb.test()
async def events_reach_the_readbacks_and_the_gate_in_the_stated_cycles(dut: Any) -> None:
    flows = int(os.environ["T2T_FLOWS"])
    card, t = Card(flows), Traffic(random.Random(1), flows)
    t.arm_all, t.bucket_period, t.bucket_burst, t.max_out = 1, 1000, 1, 0
    t.poison_period = 0
    await start(dut, card, t)
    for name, value in (("ctrl_arm_all", 1), ("bucket_period", 1000), ("limits_bucket_burst", 1),
                        ("limits_max_outstanding", 0), ("poison_period", 0),
                        ("header_ok", 1), ("flow_owned", 1), ("cam_valid", 1),
                        ("cam_flow", 0)):  # fmt: skip
        getattr(dut, name).value = value

    async def cycle(**pulses: int) -> None:
        """One cycle with these inputs; returns in the next, its pulses over."""
        for name, value in pulses.items():
            getattr(dut, name).value = value
        await FallingEdge(dut.clk)
        for name in PULSES:
            getattr(dut, name).value = 0

    def reason() -> int:
        return int(dut.reason.value)

    def credits0() -> int:
        return int(dut.credits.value) & 0xFF

    await cycle(credit_cmd_wr=1, credit_cmd_value=2)
    assert credits0() == 2 and reason() == Reason.NO_CREDIT
    await cycle()
    assert reason() == 0

    await cycle(fire=1)
    assert int(dut.bucket_level.value) & 0xFF == 0 and reason() == 0
    await cycle()
    assert reason() == Reason.BUCKET

    await cycle(commit=1)
    assert credits0() == 1 and int(dut.outstanding_count.value) & 0xFF == 1
    await cycle(credit_cmd_wr=1, credit_cmd_value=0)
    await cycle()
    assert reason() == Reason.NO_CREDIT

    await cycle(credit_cmd_wr=1, credit_cmd_value=3, hb_timeout_wr=1, hb_timeout=10)
    for _ in range(8):
        await cycle()
    assert not int(dut.hb_expired.value)
    await cycle()
    assert int(dut.hb_expired.value) and credits0() == 3, "the expiry cycle"
    await cycle()
    assert reason() == Reason.WATCHDOG and credits0() == 0 and not int(dut.rec_valid.value)
    await cycle()
    assert int(dut.rec_valid.value) and int(dut.rec_reason.value) == Reason.WATCHDOG


@pytest.mark.parametrize("flows", [2, 16])
def test_t2t_risk(flows: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T2T_FLOWS", str(flows))
    run("t2t_risk", __file__, {"N": N, "F": flows})
