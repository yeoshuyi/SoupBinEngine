"""Putting an image on the block and running it: the bank swap, credits, KILL, re-arming and
the event log. The block is the card's (over PCIe or JTAG), the card model's, or the host
executor's: all three are driven through the same `T2t` driver."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from sw.book.market import MarketBook, Update
from sw.hal.t2t import CamEntry, LogRecord, Reason, T2t, T2tError, Table, cam_conflicts
from sw.hal.t2t import Rule as RuleRow

from .image import Image, global_words

CONTINUOUS = "CONTINUOUS"  # the Order Book State that trading resumes in


@dataclass(frozen=True)
class RuleStats:
    name: str
    credits: int  # left on the block
    triggers: int  # every outcome logged for the rule
    committed: int
    poisoned: int
    stopped: tuple[tuple[str, int], ...]  # the gates that held its triggers, by reason name


class Controller:
    def __init__(self, t2t: T2t) -> None:
        self.t2t = t2t
        self.image: Image | None = None
        self.stats: dict[int, Counter[Reason]] = {}  # per CAM entry, from the log
        self.events: list[LogRecord] = []  # disarm events, from the log

    def apply(self, image: Image, keep_spent: bool = False) -> None:
        """Make `image` live in one bank swap.

        With `keep_spent`, a changed rule that has the name of one in the live image starts
        with its credits less what that rule has already spent: a strategy moving a limit does
        not hand back orders the card sent. Each entry's credit is read just before it is
        disarmed, so orders in flight count as spent. Only an order fired between those two
        accesses escapes the count.

        Credits sit beside the banks, so an entry whose rows change is disarmed before the swap
        and gets its new credits after it; an entry whose rows, credits and mode stay the same
        keeps the credits it has left. Triggers in between find the old image, or the new one,
        never a mix. Anything that cannot be written fails before the first write."""
        t, old = self.t2t, self.image
        capacity = min(t.cam_entries, t.slots)
        if len(image.entries) > capacity:
            raise T2tError(f"{len(image.entries)} rules; this block holds {capacity}")
        if any(flow >= t.flows for flow in image.headers):
            raise T2tError(f"a rule's flow is beyond this block's {t.flows} flows")
        cam = [CamEntry.from_words(e.cam) for e in image.entries]
        types = [RuleRow.from_words(e.rule).type_mask for e in image.entries]
        cam_conflicts(cam, types, t.cam_entries)  # before any rule is disarmed
        writes = global_words(image.ruleset.globals)
        kept = {
            i
            for i, (e, r) in enumerate(zip(image.entries, image.ruleset.rules, strict=True))
            if old is not None
            and i < len(old.entries)
            and old.entries[i] == e
            and (old.ruleset.rules[i].credits, old.ruleset.rules[i].mode) == (r.credits, r.mode)
        }
        left: dict[int, int] = {}  # credits an entry had as it was disarmed
        for i in range(t.cam_entries):
            if i not in kept:
                if keep_spent:
                    left[i] = t.credit(i)  # read and disarmed back to back
                t.set_credit(i, 0)
        spent: dict[int, int] = {}
        if keep_spent and old is not None:
            before = {r.name: (j, r.credits) for j, r in enumerate(old.ruleset.rules)}
            for i, r in enumerate(image.ruleset.rules):
                if i not in kept and r.name in before:
                    j, configured = before[r.name]
                    now = left[j] if j in left else t.credit(j)
                    spent[i] = max(0, configured - now)
        t.write_cam(cam, types)
        for i, e in enumerate(image.entries):
            t.write_row(Table.RULES, i, e.rule)
            t.write_row(Table.TEMPLATES, i, e.template)
        for flow, header in image.headers.items():
            t.write_row(Table.HEADERS, flow, header)
        for flow in range(t.flows):
            t.regs.update("flow_mode", index=flow, confirmed=int(flow in image.confirmed))
        t.swap()
        for i, credits in enumerate(image.credits):
            if i not in kept:
                t.set_credit(i, max(0, credits - spent.get(i, 0)))
        for name, value in writes:
            if t.regs.read(name) != value:  # a hb_timeout write restarts the watchdog's count
                t.regs.write(name, value)
        self.image = image

    # Arming

    def rearm(self, names: Iterable[str] | None = None) -> None:
        """Give rules (all, if None) their configured credits again."""
        if self.image is None:
            return
        wanted = None if names is None else set(names)
        for i, r in enumerate(self.image.ruleset.rules):
            if wanted is None or r.name in wanted:
                self.t2t.set_credit(i, r.credits)

    def disarm_all(self) -> None:
        for i in range(self.t2t.cam_entries):
            self.t2t.set_credit(i, 0)

    def on_update(self, update: Update, market: MarketBook) -> None:
        """A market update from the host book: a book back in continuous trading re-arms its
        rules that ask for it (the card disarmed them on the state change)."""
        if self.image is None or update.kind != "state":
            return
        instrument = market.instruments.get(update.order_book_id)
        if instrument is None or instrument.state != CONTINUOUS:
            return
        self.rearm(
            r.name
            for r in self.image.ruleset.rules
            if r.rearm and r.order_book_id == update.order_book_id
        )

    # Watching

    def kill(self) -> None:
        self.t2t.kill()

    def unkill(self) -> None:
        self.t2t.unkill()

    def drain(self) -> list[LogRecord]:
        """Read the log ring, tally each entry's outcomes and keep the disarm events."""
        records = self.t2t.read_log()
        for r in records:
            if r.entry < self.t2t.cam_entries and r.reason not in DISARMS:
                self.stats.setdefault(r.entry, Counter())[r.reason] += 1
            else:
                self.events.append(r)
        return records

    def rule_stats(self) -> list[RuleStats]:
        """Per rule: credits left and what its triggers came to."""
        if self.image is None:
            return []
        out = []
        for i, r in enumerate(self.image.ruleset.rules):
            seen = self.stats.get(i, Counter())
            out.append(
                RuleStats(
                    r.name,
                    self.t2t.credit(i),
                    sum(seen.values()),
                    seen[Reason.COMMITTED],
                    seen[Reason.POISON_RULE] + seen[Reason.POISON_FCS],
                    tuple(sorted((k.name, v) for k, v in seen.items() if k not in SENT)),
                )
            )
        return out


SENT = {Reason.COMMITTED, Reason.POISON_RULE, Reason.POISON_FCS}
DISARMS = {
    Reason.MOLD_DUPLICATE, Reason.MOLD_GAP, Reason.WATCHDOG, Reason.DISARM_STATE,
    Reason.DISARM_LINK, Reason.DISARM_SESSION,
}  # fmt: skip
