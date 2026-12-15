"""Putting an image on the block and running it: the bank swap, credits, KILL, re-arming and
the event log. The block is the card's (over PCIe or JTAG), the card model's, or the host
executor's: all three are driven through the same `T2t` driver."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict

from sw.book.market import MarketBook, Update
from sw.hal.t2t import LogRecord, Reason, T2t, Table

from .image import Image

CONTINUOUS = "CONTINUOUS"  # the Order Book State that trading resumes in


class Controller:
    def __init__(self, t2t: T2t) -> None:
        self.t2t = t2t
        self.image: Image | None = None
        self.stats: dict[int, Counter[Reason]] = {}  # per CAM entry, from the log
        self.events: list[LogRecord] = []  # disarm events, from the log

    def apply(self, image: Image) -> None:
        """Make `image` live in one bank swap.

        Credits sit beside the banks, so an entry whose rows change is disarmed before the swap
        and gets its new credits after it; an entry whose rows stay the same keeps the credits
        it has left. Triggers in between find the old image, or the new one, never a mix."""
        t, old = self.t2t, self.image
        kept = {
            i
            for i, e in enumerate(image.entries)
            if old is not None and i < len(old.entries) and old.entries[i] == e
        }
        for i in range(t.cam_entries):
            if i not in kept:
                t.set_credit(i, 0)
        for i in range(t.cam_entries):
            e = image.entries[i] if i < len(image.entries) else None
            t.write_row(Table.CAM, i, e.cam if e else [0, 0])
            if e:
                t.write_row(Table.RULES, i, e.rule)
                t.write_row(Table.TEMPLATES, i, e.template)
        for flow, header in image.headers.items():
            t.write_row(Table.HEADERS, flow, header)
        for flow in range(t.flows):
            t.regs.update("flow_mode", index=flow, confirmed=int(flow in image.confirmed))
        t.swap()
        for i, credits in enumerate(image.credits):
            if i not in kept:
                t.set_credit(i, credits)
        self._globals(image)
        self.image = image

    def _globals(self, image: Image) -> None:
        g, regs = image.ruleset.globals, self.t2t.regs
        regs.update("ctrl", arm_all=int(g.arm_all), deadline_margin=g.deadline_margin)
        regs.write("hb_timeout", g.hb_timeout)
        regs.write("bucket_period", g.bucket_period)
        regs.write("poison_period", g.poison_period)
        regs.update(
            "limits",
            bucket_burst=g.bucket_burst,
            poison_burst=g.poison_burst,
            max_outstanding=g.max_outstanding,
            disarm_ports=g.disarm_ports,
        )

    def globals(self) -> dict[str, object]:
        return asdict(self.image.ruleset.globals) if self.image else {}

    # Arming

    def rearm(self, names: Iterable[str] | None = None) -> None:
        """Give rules (all, if None) their configured credits again."""
        if self.image is None:
            return
        for i, r in enumerate(self.image.ruleset.rules):
            if names is None or r.name in names:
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

    def rule_stats(self) -> list[dict[str, object]]:
        """Per rule: credits left and what its triggers came to."""
        if self.image is None:
            return []
        out = []
        for i, r in enumerate(self.image.ruleset.rules):
            seen = self.stats.get(i, Counter())
            out.append(
                {
                    "name": r.name,
                    "credits": self.t2t.credit(i),
                    "triggers": sum(seen.values()),
                    "committed": seen[Reason.COMMITTED],
                    "poisoned": seen[Reason.POISON_RULE] + seen[Reason.POISON_FCS],
                    "stopped": {k.name: v for k, v in seen.items() if k not in SENT},
                }
            )
        return out


SENT = {Reason.COMMITTED, Reason.POISON_RULE, Reason.POISON_FCS, Reason.BAD_TEMPLATE}
DISARMS = {
    Reason.MOLD_DUPLICATE, Reason.MOLD_GAP, Reason.WATCHDOG, Reason.DISARM_STATE,
    Reason.DISARM_LINK, Reason.DISARM_SESSION,
}  # fmt: skip
