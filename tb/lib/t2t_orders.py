"""Host-fired orders on two card flows against the lab exchange: one script for any card.

`run(lab)` logs in two order sessions over port 0 (partitions 0 and 1), hands them to the card's
flows 0 and 1, loads one entry per flow and a third whose template the stamper rejects, and
fires orders until each risk gate has stopped one. The host cancels the card's resting orders
through the card's stamp, so host frames take sequence space on the card's flows too, and each
Order Canceled from the exchange reports an order done. It returns what a card has to agree on. The
same script runs against the NIC model with its ports cabled, and against the RTL in simulation
(`tb/top/test_top_t2t_orders.py`), so the two runs can be compared.

The card's port 0 is cabled to its port 1, and the exchange sits behind port 1 through a
`PortCable`. Every wait is for an outcome (a log record, the exchange's answer), not for a
time, so a card that is slower or faster in cycles takes the same path.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from sw.apps.t2tsession.session import TOKEN, Order, OrderSession, OrderStatus
from sw.flow.port_share import PortShare, route
from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.flows import Field, RetxFrame
from sw.hal.t2t import (
    HEADER_BYTES,
    ROW_WORDS,
    CamEntry,
    LogRecord,
    Reason,
    T2t,
    Table,
    header_words,
    pack_bytes,
)
from sw.pktio.cable import Captured, Direction
from sw.proto import ouch, soupbintcp
from sw.proto.model import Value
from tools.mock_titan.engine import InstrumentSpec
from tools.mock_titan.exchange import Account, Exchange
from tools.mock_titan.lab import Lab

SPECS = [InstrumentSpec(7, "SIMA", partition=0), InstrumentSpec(9, "SIMB", partition=1)]
ACCOUNTS = [Account("CARD01", "pw", 0), Account("CARD02", "pw", 1)]
BOOKS = (7, 9)  # each flow's order book
SLOTS = (3, 4, 5)  # template slots of entries 0, 1 and 2
FLOWS = (0, 1, 1)  # their flows
STEPS = 2000  # lab steps an outcome may take
BIG_PERIOD = 1 << 31  # no bucket refill within a run
PAYLOAD_AT = 14 + 20 + 20  # a session segment's payload, without TCP options


@dataclass(frozen=True)
class Observed:
    """What any card must agree on after the run."""

    outcomes: list[Reason]  # of the fires, in order
    counters: dict[Reason, int]
    credits: list[int]
    outstanding: list[int]
    buckets: list[int]
    killed: bool
    poison_limited: bool
    records: list[LogRecord]  # with sof 0: the cards' clocks differ
    card_frames: list[bytes]  # the card's frames the exchange's NIC received whole
    poisoned: int  # the card's frames it dropped for their FCS
    retx: list[RetxFrame]
    tokens: dict[str, list[str]]  # by account, the Order Tokens the exchange took
    filed: list[list[str]]  # by session, the tokens it filed as the card's own orders
    flows: list[tuple[int, int, int]]  # each flow's SEQ, IP ID and counter at the end
    breaches: int
    bad_frames: int  # the exchange's stack: checksums and the like


def exchange() -> Exchange:
    return Exchange(SPECS, ACCOUNTS)


def enter_order(book: int, price: int, order_type: bytes = b"O") -> bytes:
    values: dict[str, Value] = {
        "order_token": "", "order_book_id": book, "side": "B", "quantity": 1, "price": price,
        "time_in_force": 0, "open_close": 0, "client_account": "", "customer_info": "",
        "exchange_info": "", "display_quantity": 0, "client_category": 1, "reserved_1": "",
    }  # fmt: skip
    message = ouch.encode("enter_order", values)
    return soupbintcp.encode("unsequenced_data", payload=order_type + message[1:])


class Script:
    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        self.t2t = T2t(lab.nic.bus)
        self.sessions: list[OrderSession] = []
        self.shares: list[PortShare] = []  # of port 0, one per session
        self.outcomes: list[Reason] = []
        self.records: list[LogRecord] = []  # read_log hands each record over once

    def read_log(self) -> list[LogRecord]:
        new = self.t2t.read_log()
        self.records += new
        return new

    def route_port(self) -> None:
        ports = self.lab.profile.local_ports[: len(self.shares)]
        for rx in self.lab.nic.receive(0):
            route(rx, zip(self.shares, ports, strict=True))

    def step(self) -> None:
        self.lab.step()
        for s in self.sessions:
            s.poll()

    def log_in(self) -> None:
        p = self.lab.profile
        for flow, account in enumerate(ACCOUNTS):
            share = PortShare(self.lab.nic, self.route_port)
            self.shares.append(share)
            client = TcpClient(
                share, 0, Endpoint(p.card_mac, p.card_ip, p.local_ports[flow]),
                p.exchange_ip, p.session_ports[flow], now=self.lab.now, rto=0.05,
            )  # fmt: skip
            session = OrderSession(client, account.username, account.password, self.lab.now)
            session.login()
            session.hand_off(self.lab.nic.flows(), flow)
            self.sessions.append(session)

    def load(
        self, period: int = BIG_PERIOD, outstanding: int = 2, credits: tuple[int, ...] = (3, 2, 1)
    ) -> None:
        """The templates and entries, and limits tight enough that `run` reaches every gate."""
        t = self.t2t
        frames = [
            self.sessions[0].client.stamped_frame(enter_order(BOOKS[0], 100), TOKEN),
            self.sessions[1].client.stamped_frame(enter_order(BOOKS[1], 200), TOKEN),
            # Flow 1's header, a template whose message type is not an Enter Order: the stamper
            # checks the type before it writes the token, and poisons the frame.
            self.sessions[1].client.stamped_frame(enter_order(BOOKS[1], 201, b"X"), TOKEN),
        ]
        for flow in (0, 1):
            t.write_row(
                Table.HEADERS, flow, header_words(frames[flow][:HEADER_BYTES], len(frames[flow]))
            )
        for entry, (flow, slot) in enumerate(zip(FLOWS, SLOTS, strict=True)):
            tail = frames[entry][HEADER_BYTES:]
            t.write_row(Table.TEMPLATES, slot, pack_bytes(tail, ROW_WORDS[Table.TEMPLATES]))
            t.write_row(Table.CAM, entry, CamEntry(BOOKS[flow], flow, slot).words())
        t.swap()
        t.regs.write("bucket_period", period)
        t.regs.update("limits", bucket_burst=3, poison_burst=1, max_outstanding=outstanding)
        t.regs.update("ctrl", arm_all=1)
        for entry, n in enumerate(credits):
            t.set_credit(entry, n)

    def wait(self, done: Callable[[], bool], what: str) -> None:
        for _ in range(STEPS):
            if done():
                return
            self.step()
        raise TimeoutError(what)

    def fire(self, entry: int) -> Reason:
        """Fire; wait for the outcome's log record and, for an order, the exchange's answer."""
        self.read_log()
        mark = len(self.records)
        session = self.sessions[FLOWS[entry]]
        filed = len(self.card_orders(session))
        self.t2t.fire(entry)
        self.wait(lambda: bool(self.read_log()) or len(self.records) > mark, "an outcome")
        outcome = self.records[mark].reason
        if outcome is Reason.COMMITTED:
            self.wait(lambda: len(self.card_orders(session)) > filed, "the exchange's answer")
        self.outcomes.append(outcome)
        return outcome

    @staticmethod
    def card_orders(session: OrderSession) -> list[Order]:
        return [o for o in session.orders.values() if o.by_trigger]

    def cancel(self, flow: int, n: int) -> None:
        """The host cancels `n` of the flow's resting card orders; each Order Canceled from the
        exchange reports one done."""
        session = self.sessions[flow]
        orders = [o for o in self.card_orders(session) if o.status is OrderStatus.LIVE][:n]
        assert len(orders) == n
        for o in orders:
            session.cancel(o.token)
        self.wait(lambda: all(o.status is OrderStatus.DONE for o in orders), "the cancels")
        self.t2t.report_done(flow, n)

    def end_session(self, partition: int) -> None:
        """The exchange ends a partition's session with SoupBinTCP's End of Session."""
        self.read_log()
        mark = len(self.records)
        for _, session in self.lab.sessions:
            if session.partition == partition:
                session.out += soupbintcp.encode("end_of_session")

        def disarmed() -> bool:
            self.read_log()
            return any(r.reason is Reason.DISARM_SESSION for r in self.records[mark:])

        self.wait(disarmed, "the session's disarm")

    def run(self) -> None:
        t = self.t2t
        self.log_in()
        self.load()
        self.fire(0)  # committed: flow 0 has 1 outstanding, 2 bucket tokens
        self.fire(0)  # committed: 2 outstanding
        self.fire(0)  # OUTSTANDING
        self.cancel(0, 1)
        self.fire(0)  # committed: entry 0's last credit, the bucket's last token
        self.fire(0)  # NO_CREDIT
        t.set_credit(0, 1)
        self.cancel(0, 2)
        self.fire(0)  # BUCKET
        self.fire(1)  # committed on flow 1
        self.fire(2)  # poisoned by the stamper (BAD_TEMPLATE): the limiter's only token
        self.fire(1)  # POISON_RATE
        t.regs.write("risk_status", 1)
        t.regs.write("poison_period", 1)  # the limiter refills at once
        t.kill()
        self.fire(1)  # KILL
        t.unkill()
        t.regs.update("ctrl", arm_all=0)
        self.fire(1)  # DISARMED
        t.regs.update("ctrl", arm_all=1)
        self.end_session(1)  # DISARM_SESSION: flow 1's entries lose their credits
        self.fire(1)  # NO_CREDIT


def observe(script: Script) -> Observed:
    t, lab = script.t2t, script.lab
    nic = lab.nic
    flows = nic.flows()
    from_card = [c for c in lab.captured if c.direction is Direction.FROM_CARD]
    ports = {lab.profile.local_ports[0], lab.profile.local_ports[1]}

    def card_sent(c: Captured) -> bool:  # an Enter Order: in this run only the card sends them
        sport = int.from_bytes(c.frame[34:36], "big")
        return sport in ports and c.frame[PAYLOAD_AT + 2 : PAYLOAD_AT + 4] == b"UO"

    return Observed(
        outcomes=script.outcomes,
        counters=t.counters(),
        credits=[t.credit(e) for e in range(3)],
        outstanding=[t.regs.read("outstanding", index=f) for f in range(2)],
        buckets=[t.bucket_level(f) for f in range(2)],
        killed=t.killed,
        poison_limited=bool(t.regs.read_field("risk_status", "poison_limited")),
        records=[replace(r, sof=0) for r in script.records + script.read_log()],
        card_frames=[c.frame for c in from_card if card_sent(c) and not c.bad_fcs],
        poisoned=sum(c.bad_fcs for c in from_card),
        retx=nic.retx_frames()[1],
        tokens={a: list(ts) for a, ts in lab.exchange.engine.tokens.items()},
        filed=[sorted(o.token for o in script.card_orders(s)) for s in script.sessions],
        flows=[
            (flows.read(f, Field.SEQ), flows.read(f, Field.IP_ID), flows.read(f, Field.CTR))
            for f in range(2)
        ],
        breaches=lab.exchange.stats.throttle_breaches,
        bad_frames=lab.stack.stats.bad_frames,
    )


def run(lab: Lab) -> Observed:
    script = Script(lab)
    script.run()
    return observe(script)
