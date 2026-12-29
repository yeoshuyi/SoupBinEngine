"""cocotb tests for t2t_trigger on its t2t_inflight: message slots, CAM matches, gate vectors and
verdicts are driven as the front end, the CAM and the risk block give them, and the decisions are
checked against the card model's functions (sw/hal/mock_t2t.py).

The time base is the model's: a frame's sof is 2 cycles before the early view shows block 0, and a
byte at frame offset b shows in block (b + 4 * shift) // 8 (shift 1 for a frame starting in lane
4). The test's stand-in for the risk block clears an entry's credit 1 cycle after a disarm event
and shows NO_CREDIT 2 cycles after it, as arm_credit and risk_gate do."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cocotb
import pytest
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from sw.hal.mock_t2t import (
    CONFIRMED_DELAY,
    FCS,
    FIRE_DELAY,
    GATES,
    GO_DELAY,
    ORDER_BOOK_STATE,
    VERDICT_DELAY,
    beat,
    busy_end,
    hot_tx_end,
    order_end,
    poison_at,
)
from sw.hal.t2t import MAX_FRAME, TAPS, Reason, Rule
from tb.runner import run

ENTRIES = 64
EARLY = 2  # from sof to the cycle of the early view's block 0
# order frames long enough to poison after a short packet's verdict, len mod 8 of 5, 1, 3, 4 and 0
LENGTHS = (109, 113, 171, 180, MAX_FRAME)
# Outside the card's risk gates: the trigger's own, checked at decision.
LINE_GATES = (Reason.RULE_MISS, Reason.BUSY, Reason.DEADLINE)
HARD = (Reason.KILL, Reason.WATCHDOG, Reason.DISARMED)
PULSES = (
    "cam_valid", "cam_kind", "cam_word", "msg_type", "msg_idx", "match", "hit_idx", "hit_flow",
    "hit_slot", "rule_row", "rec_valid", "rec_type", "rec_idx", "rec_side", "rec_quantity",
    "rec_price", "rec_has_quantity", "rec_has_price", "mold_valid", "fcs_valid", "fcs_bad",
    "fire_wr", "host_take", "emit_last", "hot_tx_end", "hot_tx_poisoned",
)  # fmt: skip
RECORD = ("confirmed", "type", "obid", "seq", "fire", "order_end", "verdict", "price", "quantity")


@dataclass
class Msg:
    kind: str  # A E C D P, or O
    at: int = 64  # the frame offset of the type byte
    book: int = 0x1000
    side: str = "B"
    price: int = 100
    quantity: int = 10
    cut: bool = False  # the frame ends before its fields: no record
    cam_at: int | None = None  # an O message's late compare: its cycle
    rec_at: int | None = None  # a record the front end gives late, or early: its cycle

    @property
    def obid_end(self) -> int:
        offset = 5 if self.kind == "O" else TAPS[ord(self.kind)].order_book_id
        return self.at + offset + 4

    @property
    def last(self) -> int:
        """The last byte of the rule fields, as MockT2t._message takes it."""
        tap = TAPS[ord(self.kind)]
        last = self.at + tap.side
        for offset, size in ((tap.quantity, 8), (tap.price, 4)):
            if offset is not None:
                last = max(last, self.at + offset + size - 1)
        return last

    @property
    def end(self) -> int:
        return self.obid_end if self.kind == "O" else self.last + 1

    def fields(self) -> tuple[int, int]:
        """price and quantity as the record holds them: 0 where the type has none."""
        tap = TAPS[ord(self.kind)]
        price = self.price if tap.price is not None else 0
        return price & 0xFFFFFFFF, self.quantity if tap.quantity is not None else 0


@dataclass
class Frame:
    sof: int
    msgs: list[Msg]
    seq: int
    shift: int
    bad: bool

    @property
    def total_len(self) -> int:
        return max(m.end for m in self.msgs) - 14

    @property
    def verdict(self) -> int:
        return beat(14 + self.total_len + FCS - 1) + VERDICT_DELAY

    @property
    def fcs_at(self) -> int:
        """The latest cycle of fcs_valid: the poison register makes the verdict usable 1 later."""
        return self.sof + self.verdict - 1

    def cycle(self, byte: int) -> int:
        return self.sof + EARLY + beat(byte + 4 * self.shift)

    def cam(self, m: Msg) -> int:
        return self.cycle(m.obid_end - 1) if m.cam_at is None else m.cam_at

    def rec(self, m: Msg) -> int:
        return self.cycle(m.last) + 1 if m.rec_at is None else m.rec_at

    def decision(self, m: Msg, confirmed: bool) -> int:
        """The absolute cycle of the decision that precedes the logged fire."""
        if confirmed:
            return self.sof + beat(m.last + 4 * self.shift) + CONFIRMED_DELAY - GO_DELAY
        return self.sof + beat(m.obid_end - 1 + 4 * self.shift) + FIRE_DELAY - GO_DELAY


@dataclass
class Cfg:
    books: dict[int, int] = field(default_factory=lambda: {5: 0x1000})  # entry: Order Book ID
    flows: dict[int, int] = field(default_factory=dict)  # entry: flow, else entry % 16
    rules: dict[int, Rule] = field(default_factory=dict)
    lengths: list[int] = field(default_factory=lambda: [171] * 16)
    confirmed: int = 0  # flow_confirmed
    margin: int = 0
    risk: dict[int, Reason] = field(default_factory=dict)  # entry: risk_gate's reason

    def flow(self, entry: int) -> int:
        return self.flows.get(entry, entry % 16)

    def conf(self, entry: int) -> bool:
        return bool(self.confirmed >> self.flow(entry) & 1)

    def rule(self, entry: int) -> Rule:
        return self.rules.get(entry, Rule())

    def matches(self, m: Msg) -> list[int]:
        """The CAM's entries: the book, and for a tapped message a rule that takes its type."""
        return sorted(
            e
            for e, book in self.books.items()
            if book == m.book
            and (m.kind == "O" or self.rule(e).type_mask >> TAPS[ord(m.kind)].bit & 1)
        )


def reference(
    cfg: Cfg,
    frame: Frame,
    m: Msg,
    now: int,
    busy_until: int,
    cleared: bool = False,
) -> Reason | None:
    """The first gate in GATES that stops the lowest matching entry's order at cycle `now`, as
    MockT2t._attempt decides it; None if it goes."""
    entry = cfg.matches(m)[0]
    conf, fire = cfg.conf(entry), now + GO_DELAY - frame.sof
    length = cfg.lengths[cfg.flow(entry)]
    risk = cfg.risk.get(entry)
    stops = {g: g == risk for g in GATES if g not in LINE_GATES}
    stops[Reason.NO_CREDIT] |= cleared
    stops[Reason.RULE_MISS] = conf and not cfg.rule(entry).passes(ord(m.side), *_optional(m))
    stops[Reason.BUSY] = now <= busy_until
    stops[Reason.DEADLINE] = frame.verdict + cfg.margin > poison_at(fire, length)
    return next((g for g in GATES if stops[g]), None)


def _optional(m: Msg) -> tuple[int | None, int | None]:
    tap = TAPS[ord(m.kind)]
    return (
        m.quantity if tap.quantity is not None else None,
        m.price if tap.price is not None else None,
    )


def row_int(rule: Rule) -> int:
    return sum(w << 32 * i for i, w in enumerate(rule.words()))


class Bench:
    """One cycle at a time. Inputs come from what the frames and the tests have scheduled; the
    emitter and the order port answer a go as the model times them."""

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.now = 0
        self.cfg = Cfg()
        self.sched: dict[int, dict[str, int]] = {}
        self.levels: dict[int, dict[str, int]] = {}
        self.frames: list[Frame] = []
        self.cleared: dict[int, int] = {}  # entry: the cycle of its disarm event
        self.commits: list[tuple[int, int]] = []  # cycle, entry
        self.takes: dict[int, dict[str, int]] = {}
        self.stops: dict[int, tuple[Reason, int, int]] = {}
        self.decides: list[int] = []
        self.rules_fails: list[int] = []
        self.trecs: dict[int, dict[str, int]] = {}
        self.ends: list[tuple[int, Reason, int]] = []
        self.host_fires: list[int] = []
        self.states: list[tuple[int, int, int]] = []
        self.ords: dict[int, dict[str, int]] = {}
        self.poisoned = 0

    async def start(self, **cfg: Any) -> None:
        dut = self.dut
        self.cfg = Cfg(**cfg)
        Clock(dut.clk, 6.2, unit="ns").start()
        for name in (*PULSES, "pkt_seq", "pkt_ts", "ip_total_len", "now", "host_line"):
            getattr(dut, name).value = 0
        dut.rst.value = 1
        await ClockCycles(dut.clk, 3)
        await FallingEdge(dut.clk)
        dut.rst.value = 0
        self.settings()
        await self.run(4)

    async def restart(self, **cfg: Any) -> None:
        """A new case on the same clock: the DUT reset, the bench cleared, the clock kept."""
        dut = self.dut
        self.cfg = Cfg(**cfg)
        self.sched.clear()
        self.levels.clear()
        self.frames.clear()
        self.cleared.clear()
        self.commits.clear()
        for log in (self.takes, self.stops, self.trecs, self.ords):
            log.clear()
        for items in (self.decides, self.rules_fails, self.ends, self.host_fires, self.states):
            items.clear()
        dut.rst.value = 1
        await self.run(2)
        dut.rst.value = 0
        self.settings()
        await self.run(4)

    def settings(self) -> None:
        dut, cfg = self.dut, self.cfg
        dut.live_flow.value = sum(cfg.flow(e) << 4 * e for e in range(ENTRIES))
        dut.flow_len.value = sum(v << 32 * f for f, v in enumerate(cfg.lengths))
        dut.flow_confirmed.value = cfg.confirmed
        dut.deadline_margin.value = cfg.margin

    def at(self, cycle: int, **inputs: int) -> None:
        assert cycle >= self.now, "scheduled in the past"
        self.sched.setdefault(cycle, {}).update(inputs)

    def frame(
        self,
        msgs: Iterable[Msg],
        sof: int | None = None,
        seq: int = 1000,
        shift: int = 0,
        bad: bool = False,
    ) -> Frame:
        cfg = self.cfg
        f = Frame(self.now + 1 if sof is None else sof, list(msgs), seq, shift, bad)
        self.frames.append(f)
        # the headers are there as late as the front end has them: 9 cycles after block 0, 10 on
        # lane 4, 1 before the first Order Book ID's match
        self.levels[f.sof + EARLY + 9 + shift] = {
            "pkt_ts": f.sof, "pkt_seq": f.seq, "ip_total_len": f.total_len,
        }  # fmt: skip
        for idx, m in enumerate(f.msgs):
            cam = f.cam(m)
            kind = 1 << 5 if m.kind == "O" else 1 << TAPS[ord(m.kind)].bit
            type_byte = ORDER_BOOK_STATE if m.kind == "O" else ord(m.kind)
            self.at(cam, cam_valid=1, cam_kind=kind, cam_word=m.book, msg_type=type_byte,
                    msg_idx=idx)  # fmt: skip
            hits = cfg.matches(m)
            if hits:
                low = hits[0]
                # the row is there only with the match: anything else would take no message
                self.at(cam + 1, match=sum(1 << e for e in hits), hit_idx=low,
                        hit_flow=cfg.flow(low), hit_slot=low ^ 0x2A,
                        rule_row=row_int(cfg.rule(low)))  # fmt: skip
            if m.kind != "O" and not m.cut:
                tap = TAPS[ord(m.kind)]
                price, quantity = m.fields()
                self.at(f.rec(m), rec_valid=1, rec_type=ord(m.kind), rec_idx=idx,
                        rec_side=ord(m.side), rec_quantity=quantity, rec_price=price,
                        rec_has_quantity=int(tap.quantity is not None),
                        rec_has_price=int(tap.price is not None))  # fmt: skip
        self.at(f.fcs_at, fcs_valid=1, fcs_bad=int(f.bad))
        return f

    def disarm(self, cycle: int, entries: Iterable[int]) -> None:
        for e in entries:
            self.cleared.setdefault(e, cycle)

    def _risk(self) -> tuple[int, int]:
        reasons = credits = 0
        for e in range(ENTRIES):
            reason = self.cfg.risk.get(e, 0)
            credit = 0 if reason == Reason.NO_CREDIT else 3
            credit -= sum(1 for at, entry in self.commits if entry == e and self.now > at)
            since = self.cleared.get(e)
            if since is not None and self.now > since:
                credit = 0
                if self.now > since + 1 and reason not in HARD:
                    reason = Reason.NO_CREDIT
            reasons |= int(reason) << 5 * e
            credits |= credit << 8 * e
        return reasons, credits

    async def cycle(self) -> None:
        dut = self.dut
        inputs = dict.fromkeys(PULSES, 0) | {"rule_row": row_int(Rule(type_mask=0))}
        inputs |= self.sched.pop(self.now, {})
        for name, value in (inputs | self.levels.pop(self.now, {})).items():
            getattr(dut, name).value = value
        dut.now.value = self.now
        dut.reasons.value, dut.credits.value = self._risk()
        await ReadOnly()
        if not int(dut.rst.value):
            self._watch(inputs)
        await FallingEdge(dut.clk)
        self.now += 1

    def out(self, name: str) -> int:
        return int(getattr(self.dut, name).value)

    def _watch(self, inputs: dict[str, int]) -> None:
        out, now = self.out, self.now
        if out("decide"):
            self.decides.append(now)
        assert not (out("take") and out("stop")), now
        assert bool(out("take") or out("stop")) == bool(out("decide")), now
        if out("take"):
            sof = out("sof")
            assert all(f.fcs_at < now for f in self.frames if f.sof < sof), now
            self.takes[now] = {n: out(n) for n in ("entry", "flow", "line", "sof")}
        assert bool(out("go")) == (now - 1 in self.takes), now
        if out("go"):
            order = self.takes[now - 1]
            assert out("go_flow") == order["flow"]
            order.update(slot=out("slot"), len=out("len"))
            self.at(poison_at(now, out("len")), emit_last=1)
            self.at(hot_tx_end(now, out("len"), False), hot_tx_end=1)
        if out("stop"):
            self.stops[now] = (Reason(out("stop_reason")), out("entry"), out("flow"))
        if inputs["emit_last"]:
            self.poisoned = out("tx_poison")
            for cycle, later in self.sched.items():
                if later.get("hot_tx_end") and cycle > now:
                    later["hot_tx_poisoned"] = self.poisoned
        if out("rules_fail"):
            self.rules_fails.append(now)
        if out("trec_valid"):
            trec = ("reason", "entry", "flow", "credit", "sof", *RECORD)
            self.trecs[now] = {n: out(f"trec_{n}") for n in trec}
        self.ords[now] = {n: out(f"ord_{n}") for n in RECORD}
        if out("commit"):
            self.commits.append((now, out("end_entry")))
        if out("commit") or out("poison"):
            self.ends.append((now, Reason(out("end_reason")), out("end_entry")))
        if out("host_fire"):
            self.host_fires.append(now)
        if out("state_valid"):
            self.states.append((now, out("state_obid"), out("state_seq")))
            entries = [e for e in range(ENTRIES) if out("match") >> e & 1]
            self.disarm(now, entries)

    async def run(self, cycles: int) -> None:
        for _ in range(cycles):
            await self.cycle()

    async def to(self, cycle: int) -> None:
        await self.run(cycle - self.now)

    async def finish(self) -> None:
        """Runs past everything scheduled and the order in flight."""
        while self.sched:
            await self.cycle()
        await self.run(4)


def record(cfg: Cfg, f: Frame, m: Msg, now: int) -> dict[str, int]:
    """The log fields MockT2t gives the message's order or stop, decided at cycle `now`."""
    entry = cfg.matches(m)[0]
    fire = now + GO_DELAY - f.sof
    price, quantity = m.fields()
    return {
        "confirmed": int(cfg.conf(entry)),
        "type": ord(m.kind),
        "obid": m.book,
        "seq": f.seq + f.msgs.index(m),
        "fire": fire,
        "order_end": order_end(fire, cfg.lengths[cfg.flow(entry)]),
        "verdict": f.verdict,
        "price": price,
        "quantity": quantity,
    }


@cocotb.test()
async def book_id_holds_between_valid_words(dut: Any) -> None:
    """An empty receive FIFO can change cam_word while its next word is being written."""
    bench = Bench(dut)
    await bench.start()
    for book in (0x12345678, 0xABCDEF01):
        cam = bench.now
        bench.at(cam, cam_valid=1, cam_kind=1 << 5, cam_word=book)
        bench.at(cam + 1, cam_word=book ^ 0xFFFFFFFF)
        await bench.run(2)
        assert bench.states[-1] == (cam + 1, book, 0)
        assert not bench.out("state_valid")
        assert bench.out("state_obid") == book


@cocotb.test()
async def go_comes_at_the_models_fire_cycle_in_both_modes(dut: Any) -> None:
    """Every tapped type at every alignment, both start lanes and both modes: the go cycle is the
    model's fire, one after take (the match cycle or one after the field record). The
    record follows one cycle after the later of take and the field record."""
    bench = Bench(dut)
    await bench.start()
    for confirmed in (0, 1):
        for kind in "AECDP":
            for offset in range(8):
                shift = offset & 1
                length = LENGTHS[offset % len(LENGTHS)]
                await bench.restart(confirmed=confirmed << 5, lengths=[length] * 16)
                m = Msg(kind, at=64 + offset, price=-7, quantity=(1 << 40) + 3)
                f = bench.frame([m], shift=shift)
                cam, rec, decision = f.cam(m), f.rec(m), f.decision(m, bool(confirmed))
                await bench.finish()
                why = (confirmed, kind, offset)
                assert decision == (rec + 1 if confirmed else cam + 1), why
                assert list(bench.takes) == [decision], why
                assert not bench.stops and not bench.rules_fails, why
                line = order_end(GO_DELAY, length)
                want = dict(entry=5, flow=5, slot=5 ^ 0x2A, len=length, line=line, sof=f.sof)
                assert bench.takes[decision] == want, why
                assert bench.ords[max(decision, rec) + 1] == record(bench.cfg, f, m, decision), why
                assert [(r, e) for _, r, e in bench.ends] == [(Reason.COMMITTED, 5)], why


@cocotb.test()
async def the_lowest_entry_wins_with_its_own_flow_and_mode(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()
    books = {63: 7, 9: 7, 40: 7}
    for confirmed in (0, 1 << 9):
        await bench.restart(books=books, confirmed=confirmed)
        m = Msg("A", book=7)
        f = bench.frame([m])
        decision = f.decision(m, bool(confirmed))
        await bench.finish()
        assert [(c, g["entry"], g["flow"]) for c, g in bench.takes.items()] == [(decision, 9, 9)]
    # a message no entry takes, and one whose entries' rules don't take its type
    await bench.restart(books=books, rules={e: Rule(type_mask=1) for e in books})
    bench.frame([Msg("A", book=8), Msg("D", at=130, book=7)])
    await bench.finish()
    assert not bench.decides and not bench.stops


async def one_message(
    bench: Bench, stops: set[Reason], confirmed: int
) -> tuple[Frame, Msg, int, Reason | None]:
    """One frame with every condition in `stops` true, run to its end. Returns the decision's
    cycle and the reference's answer."""
    risk = next((g for g in GATES if g in stops and g not in LINE_GATES), None)
    cfg: dict[str, Any] = dict(confirmed=confirmed << 5, risk={5: risk} if risk else {})
    cfg["margin"] = 255 if Reason.DEADLINE in stops else 0
    if Reason.RULE_MISS in stops:
        cfg["rules"] = {5: Rule(price_min=101)}
    await bench.restart(**cfg)
    busy_until = -1
    if Reason.BUSY in stops:
        bench.at(bench.now, host_take=1, host_line=60)
        busy_until = bench.now + 60
    m = Msg("A")
    f = bench.frame([m])
    now = f.decision(m, bool(confirmed))
    want = reference(bench.cfg, f, m, now, busy_until)
    await bench.finish()
    return f, m, now, want


@cocotb.test()
async def the_first_gate_in_the_models_order_stops(dut: Any) -> None:
    """With the gates from GATES[k] on all true, the reason is GATES[k], in both modes; the rules
    stop only a confirmed flow. Each stop's record has the model's fields, 1 cycle after the later
    of the stop and the field record."""
    bench = Bench(dut)
    await bench.start()
    seen = set()
    for confirmed in (0, 1):
        for k in range(len(GATES)):
            f, m, now, want = await one_message(bench, set(GATES[k:]), confirmed)
            why = (confirmed, GATES[k])
            assert want == (GATES[k] if confirmed or GATES[k] != Reason.RULE_MISS else Reason.BUSY)
            assert bench.stops == {now: (want, 5, 5)}, why
            assert not bench.takes, why
            credit = 0 if want == Reason.NO_CREDIT else 3
            got = dict(bench.trecs)
            assert list(got) == [max(now, f.rec(m)) + 1], why
            expect = dict(reason=want, entry=5, flow=5, credit=credit, sof=f.sof)
            assert got[max(now, f.rec(m)) + 1] == expect | record(bench.cfg, f, m, now), why
            seen.add(want)
    assert seen == set(GATES)


@cocotb.test()
async def a_rule_that_fails_stops_a_confirmed_flow_only(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()
    rules = (
        Rule(price_min=101),
        Rule(price_max=99),
        Rule(quantity_min=11),
        Rule(quantity_max=9),
        Rule(side_mask=2),
        Rule(price_min=100, price_max=100, quantity_min=10, quantity_max=10, side_mask=1),
    )
    for rule in rules:
        for kind in "AD":
            for confirmed in (0, 1):
                await bench.restart(confirmed=confirmed << 5, rules={5: rule})
                m = Msg(kind)
                f = bench.frame([m])
                now = f.decision(m, bool(confirmed))
                passes = rule.passes(ord(m.side), *_optional(m))
                await bench.finish()
                why = (rule, kind, confirmed)
                if confirmed and not passes:
                    assert bench.stops == {now: (Reason.RULE_MISS, 5, 5)}, why
                    assert not bench.takes and not bench.rules_fails, why
                    continue
                assert list(bench.takes) == [now], why
                assert bench.rules_fails == ([] if passes else [f.rec(m) + 1]), why
                outcome = Reason.COMMITTED if passes else Reason.POISON_RULE
                assert [r for _, r, _ in bench.ends] == [outcome], why


@cocotb.test()
async def the_deadline_is_the_models_to_the_cycle(dut: Any) -> None:
    """With the margin 1 below, at and 1 above poison_at - verdict, the order goes, goes and stops,
    for several order lengths in both modes. Each flow has its own check: the others' lengths are
    not the hit's."""
    bench = Bench(dut)
    await bench.start()
    for confirmed in (0, 1):
        for length, flow in ((171, 0), (172, 1), (177, 5), (MAX_FRAME, 9), (300, 15)):
            for delta in (-1, 0, 1):
                lengths = [49] * 16
                lengths[flow] = length
                await bench.restart(flows={5: flow}, confirmed=confirmed << flow, lengths=lengths)
                m = Msg("A")
                probe = Frame(bench.now + 1, [m], 0, 0, False)
                decision = probe.decision(m, bool(confirmed)) - probe.sof
                slack = poison_at(decision + GO_DELAY, length) - probe.verdict
                assert slack >= 1
                bench.cfg.margin = slack + delta
                bench.settings()
                f = bench.frame([m])
                want = reference(bench.cfg, f, m, f.sof + decision, -1)
                await bench.finish()
                assert (want == Reason.DEADLINE) == (delta == 1)
                if want is None:
                    assert list(bench.takes) == [f.sof + decision], (confirmed, length, delta)
                else:
                    assert bench.stops == {f.sof + decision: (want, 5, flow)}, (
                        confirmed,
                        length,
                        delta,
                    )


@cocotb.test()
async def busy_stops_to_the_models_last_cycle(dut: Any) -> None:
    """A trigger's order in flight stops the next trigger up to busy_end, and no longer, for every
    length class; a second message's rules never poison the order in flight."""
    bench = Bench(dut)
    await bench.start()
    for length in (MAX_FRAME, 171, 177, 180, 200):
        for after in (0, 1):
            await bench.restart(lengths=[length] * 16, books={5: 0x1000, 6: 0x2000})
            first, second = Msg("A"), Msg("A", book=0x2000)
            f1 = bench.frame([first])
            take = f1.decision(first, False)
            until = f1.sof + busy_end(take + GO_DELAY - f1.sof, length, False)
            sof2 = until + after - (Frame(0, [second], 0, 0, False).decision(second, False))
            assert sof2 > f1.fcs_at
            bench.cfg.rules = {6: Rule(price_min=101)}
            f2 = bench.frame([second], sof=sof2)
            now = f2.decision(second, False)
            assert now == until + after
            want = reference(bench.cfg, f2, second, now, until)
            assert want == (None if after else Reason.BUSY)
            await bench.finish()
            if after:
                assert list(bench.takes) == [take, now], length
                assert [r for _, r, _ in bench.ends] == [Reason.COMMITTED, Reason.POISON_RULE]
            else:
                assert list(bench.takes) == [take] and bench.stops[now][0] == Reason.BUSY, length
                assert not bench.rules_fails, "the stopped message's rules are not the order's"
                assert [r for _, r, _ in bench.ends] == [Reason.COMMITTED]
                assert bench.trecs[f2.rec(second) + 1]["price"] == second.price
                # the sent order's record is as it was
                assert bench.ords[bench.now - 1] == record(bench.cfg, f1, first, take)


@cocotb.test()
async def a_stop_at_the_committing_cycle_records_the_credit_the_model_does(dut: Any) -> None:
    """A second trigger on the entry of the order in flight, decided around the cycle of its
    commit (hot_tx_end, E). MockT2t takes the commit of cycle E before it logs a RULE_MISS or
    BUSY stop at E, and after it stops at a risk gate there. The record follows the stop (D) or
    waits for the field record (A)."""
    bench = Bench(dut)
    await bench.start()
    length, rules = MAX_FRAME, {5: Rule(side_mask=1)}
    cases = (
        (0, None, Reason.BUSY),
        (1, None, Reason.RULE_MISS),
        (0, Reason.BUCKET, Reason.BUCKET),
        (1, Reason.BUCKET, Reason.BUCKET),
    )
    for confirmed, risk, reason in cases:
        for kind in "AD":
            for after in (-1, 0, 1, 2):
                await bench.restart(confirmed=confirmed << 5, lengths=[length] * 16, rules=rules)
                first = Msg(kind)
                second = Msg(kind, side="S" if reason == Reason.RULE_MISS else "B")
                f1 = bench.frame([first])
                take = f1.decision(first, bool(confirmed))
                end = f1.sof + hot_tx_end(take + GO_DELAY - f1.sof, length, False)
                probe = Frame(0, [second], 0, 0, False)
                sof2 = end + after - probe.decision(second, bool(confirmed))
                assert sof2 > f1.fcs_at
                f2 = bench.frame([second], sof=sof2)
                now = f2.decision(second, bool(confirmed))
                await bench.to(take + 1)
                bench.cfg.risk = {5: risk} if risk else {}
                await bench.finish()
                why = (reason, kind, after)
                assert bench.commits[0] == (end, 5), why
                # the line is free 2 cycles after E
                if reason == Reason.BUSY and after > 1:
                    assert list(bench.takes) == [take, now], why
                    continue
                assert bench.stops == {now: (reason, 5, 5)}, why
                counted = after >= (1 if risk else 0)  # the commit is in the model's credit
                assert [t["credit"] for t in bench.trecs.values()] == [3 - counted], why


@cocotb.test()
async def a_mode_write_at_the_match_gives_one_decision(dut: Any) -> None:
    """flow_mode written in the match cycle, both ways. MockT2t takes a frame's settings as the
    frame arrives, so the order is decided as the old mode has it, once."""
    bench = Bench(dut)
    await bench.start()
    rule = Rule(price_min=101)  # fails: the two modes end differently
    for old in (0, 1):
        await bench.restart(confirmed=old << 5, rules={5: rule})
        m = Msg("A")
        f = bench.frame([m])
        now = f.decision(m, bool(old))
        bench.at(f.cam(m) + 1, flow_confirmed=(old ^ 1) << 5)
        await bench.finish()
        assert bench.decides == [now], old
        if old:
            assert bench.stops == {now: (Reason.RULE_MISS, 5, 5)} and not bench.takes
            assert not bench.rules_fails and not bench.ends
        else:
            assert list(bench.takes) == [now] and not bench.stops
            assert bench.rules_fails == [f.rec(m) + 1]
            assert [r for _, r, _ in bench.ends] == [Reason.POISON_RULE]


@cocotb.test()
async def a_mold_event_stops_every_entry_until_the_gate_shows_it(dut: Any) -> None:
    """A gap or duplicate at cycle c: a hit at c or c + 1 stops here as NO_CREDIT, a later one by
    the gate. A hard stop still ranks first. A hit before it goes."""
    bench = Bench(dut)
    await bench.start()
    for confirmed in (0, 1):
        for risk in (None, Reason.KILL, Reason.WATCHDOG, Reason.DISARMED, Reason.NOT_OWNED):
            for d in (-1, 0, 1, 2, 3):
                await bench.restart(confirmed=confirmed << 5, risk={5: risk} if risk else {})
                m = Msg("A")
                probe = Frame(bench.now + 1, [m], 0, 0, False)
                now = probe.decision(m, bool(confirmed))
                f = bench.frame([m])
                bench.at(now - d, mold_valid=1)
                bench.disarm(now - d, range(ENTRIES))
                want = reference(bench.cfg, f, m, now, -1, cleared=d >= 0)
                await bench.finish()
                why = (confirmed, risk, d)
                if want is None:
                    assert list(bench.takes) == [now], why
                else:
                    assert bench.stops == {now: (want, 5, 5)}, why
                    credit = 0 if d >= 0 or want == Reason.NO_CREDIT else 3
                    assert [t["credit"] for t in bench.trecs.values()] == [credit], why


@cocotb.test()
async def an_order_behind_its_books_state_message_stops_as_no_credit(dut: Any) -> None:
    """A 9-byte O then an A on the same book, the O's compare 1 or 2 cycles before the A's, both
    start lanes and both modes: the model disarms in message order, so the A is NO_CREDIT. An
    entry on another book goes on."""
    bench = Bench(dut)
    await bench.start()
    for confirmed in (0, 1):
        for shift in (0, 1):
            for d in (1, 2):
                for other in (False, True):
                    await bench.restart(confirmed=confirmed * 0xFFFF, books={5: 0x1000, 6: 0x2000})
                    order = Msg("A", at=75, book=0x2000 if other else 0x1000)
                    probe = Frame(bench.now + 1, [order], 0, shift, False)
                    early = probe.cam(order) - d
                    state = Msg("O", at=64, cam_at=early)
                    f = bench.frame([state, order], shift=shift)
                    now = f.decision(order, bool(confirmed))
                    want = reference(bench.cfg, f, order, now, -1, cleared=not other)
                    await bench.finish()
                    why = (confirmed, shift, d, other)
                    assert bench.states == [(early + 1, 0x1000, f.seq)], why
                    if other:
                        assert want is None and list(bench.takes) == [now], why
                    else:
                        assert want == Reason.NO_CREDIT, why
                        assert bench.stops == {now: (want, 5, 5)}, why


@cocotb.test()
async def a_host_fire_meeting_a_trigger_decision_waits(dut: Any) -> None:
    """A fire written with a take or stop comes out a cycle later. After a take it finds
    the trigger's order as BUSY."""
    bench = Bench(dut)
    await bench.start()
    for confirmed in (0, 1):
        for kill in (False, True):
            await bench.restart(confirmed=confirmed << 5, risk={5: Reason.KILL} if kill else {})
            m = Msg("A")
            probe = Frame(bench.now + 1, [m], 0, 0, False)
            now = probe.decision(m, bool(confirmed))
            bench.frame([m])
            bench.at(now, fire_wr=1)
            await bench.to(now + 1)
            assert bench.decides == [now] and not bench.host_fires
            assert list(bench.stops if kill else bench.takes) == [now]
            await bench.run(1)
            assert bench.host_fires == [now + 1]
            assert bench.out("busy") == (not kill)
            await bench.finish()


@cocotb.test()
async def the_order_is_poisoned_by_its_own_rules_and_verdict(dut: Any) -> None:
    """rules_fail comes 1 cycle after the field record, no later than the verdict, whether the
    record is with the hit or after it. A bad FCS poisons. A message cut short has no record: its
    order was not checked, so it fails with the verdict."""
    bench = Bench(dut)
    await bench.start()
    cases = (("A", 65, False), ("D", 65, True), ("P", 67, True), ("C", 65, False))
    for kind, at, rec_at_hit in cases:
        for rule, bad, cut in (
            (Rule(), False, False),
            (Rule(side_mask=2), False, False),
            (Rule(side_mask=2), True, False),
            (Rule(), True, False),
            (Rule(), False, True),
        ):
            await bench.restart(rules={5: rule})
            m = Msg(kind, at=at, cut=cut)
            f = bench.frame([m], bad=bad)
            if rec_at_hit:
                assert f.rec(m) == f.cam(m) + 1
            await bench.finish()
            why = (kind, rule.side_mask, bad, cut)
            fails = not rule.passes(ord(m.side), *_optional(m)) or cut
            when = f.fcs_at if cut else f.rec(m) + 1
            assert bench.rules_fails == ([when] if fails else []), why
            assert not fails or when <= f.fcs_at, why
            outcome = (
                Reason.POISON_RULE if fails else Reason.POISON_FCS if bad else Reason.COMMITTED
            )
            assert [r for _, r, _ in bench.ends] == [outcome], why
    # a confirmed hit cut short is never decided, and leaves nothing behind
    await bench.restart(confirmed=0xFFFF)
    bench.frame([Msg("A", cut=True)])
    await bench.finish()
    assert not bench.decides and not bench.trecs
    # a stopped trigger cut short still gets its record, with the verdict
    await bench.restart(risk={5: Reason.BUCKET})
    f = bench.frame([Msg("A", cut=True)])
    await bench.finish()
    assert [(c, t["reason"], t["price"]) for c, t in bench.trecs.items()] == [
        (f.fcs_at + 1, Reason.BUCKET, 0)
    ]


@cocotb.test()
async def messages_of_one_packet_are_decided_in_turn(dut: Any) -> None:
    """Each message of a packet has its own record; the first to go leaves the others BUSY."""
    bench = Bench(dut)
    await bench.start()
    for confirmed in (0, 1):
        await bench.restart(
            confirmed=confirmed * 0xFFFF,
            books={5: 0x1000, 6: 0x2000, 7: 0x3000},
            risk={5: Reason.NOT_OWNED},
        )
        msgs = [Msg("A", price=1), Msg("E", at=100, book=0x2000), Msg("P", at=128, book=0x3000)]
        f = bench.frame(msgs, seq=1 << 40)
        decisions = [f.decision(m, bool(confirmed)) for m in msgs]
        await bench.finish()
        assert list(bench.takes) == [decisions[1]]
        assert bench.stops == {
            decisions[0]: (Reason.NOT_OWNED, 5, 5),
            decisions[2]: (Reason.BUSY, 7, 7),
        }
        for m, now, reason, entry in (
            (msgs[0], decisions[0], Reason.NOT_OWNED, 5),
            (msgs[2], decisions[2], Reason.BUSY, 7),
        ):
            want = dict(reason=reason, entry=entry, flow=entry, credit=3, sof=f.sof)
            assert bench.trecs[max(now, f.rec(m)) + 1] == want | record(bench.cfg, f, m, now)
        assert bench.ords[bench.now - 1] == record(bench.cfg, f, msgs[1], decisions[1])


@cocotb.test()
async def a_speculative_hit_on_a_confirmed_decision_waits_a_cycle(dut: Any) -> None:
    """A confirmed message's decision and the next message's speculative hit in one cycle (a late
    lane-4 compare): the first is decided, then the second."""
    bench = Bench(dut)
    await bench.start()
    for first_goes in (True, False):
        await bench.restart(
            books={5: 0x1000, 6: 0x2000},
            confirmed=1 << 5,
            rules={5: Rule() if first_goes else Rule(price_min=101)},
        )
        first, second = Msg("A"), Msg("D", at=100, book=0x2000, side="S")
        probe = Frame(bench.now + 1, [first, second], 0, 0, False)
        decision = probe.decision(first, True)
        second.cam_at = decision - 1
        f = bench.frame([first, second])
        await bench.finish()
        assert bench.decides == [decision, decision + 1]
        if first_goes:
            assert list(bench.takes) == [decision]
            assert bench.stops == {decision + 1: (Reason.BUSY, 6, 6)}
            want = dict(reason=Reason.BUSY, entry=6, flow=6, credit=3, sof=f.sof)
            got = bench.trecs[max(decision + 1, f.rec(second)) + 1]
            assert got == want | record(bench.cfg, f, second, decision + 1)
            assert bench.ords[bench.now - 1] == record(bench.cfg, f, first, decision)
        else:
            assert bench.stops == {decision: (Reason.RULE_MISS, 5, 5)}
            assert list(bench.takes) == [decision + 1] and bench.takes[decision + 1]["entry"] == 6
            assert bench.trecs[decision + 1]["price"] == first.price
            assert [r for _, r, _ in bench.ends] == [Reason.COMMITTED]
    # its field record in its match cycle: the miss reaches its own order, on its go, and the
    # first message's record, stopped or sent, keeps its own price and quantity
    for first_goes in (False, True):
        await bench.restart(
            books={5: 0x1000, 6: 0x2000},
            confirmed=1 << 5,
            rules={5: Rule() if first_goes else Rule(price_min=101), 6: Rule(side_mask=1)},
        )
        first = Msg("A")
        second = Msg("D", at=100, book=0x2000, side="S")
        decision = Frame(bench.now + 1, [first, second], 0, 0, False).decision(first, True)
        second.cam_at, second.rec_at = decision - 1, decision
        f = bench.frame([first, second])
        await bench.finish()
        want = record(bench.cfg, f, first, decision)
        assert (want["price"], want["quantity"]) == (first.price, first.quantity)
        if first_goes:
            assert list(bench.takes) == [decision] and not bench.rules_fails
            assert bench.ords[bench.now - 1] == want
            assert bench.stops == {decision + 1: (Reason.BUSY, 6, 6)}
        else:
            stopped = dict(reason=Reason.RULE_MISS, entry=5, flow=5, credit=3, sof=f.sof)
            assert bench.trecs[decision + 1] == stopped | want
            assert list(bench.takes) == [decision + 1] and bench.rules_fails == [decision + 2]
            assert [(r, e) for _, r, e in bench.ends] == [(Reason.POISON_RULE, 6)]


@cocotb.test()
async def a_flow_not_built_is_recorded_with_no_header_row(dut: Any) -> None:
    """The risk gate stops it as NOT_OWNED, and the record's order_end is the model's for a header
    row of length 0, which is what an unbuilt flow has."""
    bench = Bench(dut)
    await bench.start()
    await bench.restart(flows={5: 12}, lengths=[171] * 4 + [0] * 12, risk={5: Reason.NOT_OWNED})
    m = Msg("A")
    f = bench.frame([m])
    now = f.decision(m, False)
    await bench.finish()
    assert bench.stops == {now: (Reason.NOT_OWNED, 5, 12)}
    assert bench.trecs[f.rec(m) + 1]["order_end"] == order_end(now + GO_DELAY - f.sof, 0)


@pytest.mark.parametrize(("flows", "only"), [(16, None), (4, "a_flow_not_built")])
def test_t2t_trigger(flows: int, only: str | None) -> None:
    run(
        "t2t_trigger_inflight",
        __file__,
        parameters={"F": flows},
        extra_sources=[Path(__file__).with_name("t2t_trigger_inflight.sv")],
        test_filter=only,
    )
