"""Loss recovery on card-owned connections against the lab exchange: one script for any card.

`run(lab)` logs in the two order sessions of tb/lib/t2t_orders.py, hands them to the card's flows,
and loses the first copy of chosen frames at the cable: a fired order, one of four fired back to
back, a host order, and the exchange's answer to a fired order. It returns what a card has to
agree on after the recovery. The same script can run against the NIC model
(`tb/lib/test_t2t_retx.py`) and against the RTL in simulation.

Every wait is for an outcome, not for a time. How often anything was resent depends on how fast
the card is, so it is not part of what is returned.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sw.apps.t2tsession.session import HOST_TOKENS, OrderSession, OrderStatus, token_text
from sw.flow.packet import parse_segment
from sw.hal.flows import Field, RetxFrame
from sw.hal.t2t import Reason
from sw.pktio.cable import Direction
from sw.pktio.loss import Drop, Drops, tcp_payload_has
from sw.proto import soupbintcp
from tb.lib.t2t_orders import ACCOUNTS, BOOKS, FLOWS, Script
from tools.mock_titan.exchange import ServerSession
from tools.mock_titan.lab import Lab

HEARTBEAT = soupbintcp.encode("client_heartbeat")
PLENTY = 255  # for every limit: no risk gate is what these runs are about


@dataclass(frozen=True)
class RetxObserved:
    """What any card must agree on after the run. Heartbeats are left out: when they are sent
    depends on the card's speed."""

    tokens: dict[str, list[str]]  # by account, the Order Tokens the exchange took
    statuses: list[dict[str, OrderStatus]]  # by session
    replies: list[list[tuple[str, str]]]  # by session, each reply's name and token
    ring: list[list[tuple[bool, bytes]]]  # by flow: from the hot path, and the payload
    stream: list[list[bytes]]  # by flow, the packets the exchange took since the hand-off
    lost: int  # frames the cable dropped
    duplicate_tokens: int
    malformed: int
    bad_frames: int


def packets(stream: bytes) -> list[bytes]:
    """The SoupBinTCP packets of a stream that holds whole ones."""
    out = []
    while stream:
        end = 2 + int.from_bytes(stream[:2], "big")
        out.append(stream[:end])
        stream = stream[end:]
    return out


class RetxScript(Script):
    """Also keeps what the card's ring showed and what the exchange took."""

    def __init__(self, lab: Lab) -> None:
        super().__init__(lab)
        self.ring: list[RetxFrame] = []
        self.ring_at = 0
        self.taken = [bytearray(), bytearray()]  # by partition, since the hand-off

    def start(self) -> None:
        self.log_in()
        self.load(period=0, outstanding=PLENTY, credits=(PLENTY, PLENTY, 1))  # 0: no bucket
        for _, server in self.lab.sessions:
            self._record(server)

    def _record(self, server: ServerSession) -> None:
        receive = server.receive

        def recorded(now_ns: int, data: bytes) -> None:
            self.taken[server.partition] += data
            receive(now_ns, data)

        server.receive = recorded  # type: ignore[method-assign]

    def step(self) -> None:
        super().step()
        self.read_ring()

    def read_ring(self) -> None:
        self.ring_at, frames = self.lab.nic.retx_frames(self.ring_at)
        self.ring += frames

    def ring_payloads(self, flow: int) -> list[bytes]:
        return [parse_segment(f.data).payload for f in self.ring if f.flow == flow]

    def lose(self, *rules: Drop, rate: float = 0.0) -> Drops:
        drops = Drops(rules, rate)
        self.lab.cable.drop = drops
        return drops

    def fire_now(self, entry: int) -> str:
        """Fire, and wait for the card to commit the order but not for the exchange's answer;
        returns its token."""
        session = self.sessions[FLOWS[entry]]
        token = token_text(session.client.card_token())
        # The order before may have only just committed, and BUSY lasts a cycle past that: a model's
        # clock moves with the lab's steps, not with register reads.
        self.step()
        self.read_log()
        mark = len(self.records)
        self.t2t.fire(entry)
        self.wait(lambda: bool(self.read_log()) or len(self.records) > mark, "an outcome")
        assert self.records[mark].reason is Reason.COMMITTED, self.records[mark].reason
        return token

    def enter(self, flow: int, price: int = 100) -> str:
        """A day order of the host's on the card, which rests; returns its token."""
        return self.sessions[flow].enter(BOOKS[flow], "B", 1, price).token

    def answered(self, session: OrderSession, *tokens: str) -> None:
        def done() -> bool:
            orders = [session.orders.get(t) for t in tokens]
            return all(o is not None and o.status is not OrderStatus.SENT for o in orders)

        self.wait(done, f"answers for {tokens}")

    def acknowledged(self) -> None:
        """Everything either flow sent is acknowledged."""
        flows = self.lab.nic.flows()

        def done() -> bool:
            return all(s.client.snd_una == flows.read(f, Field.SEQ) for f, s in self._on_card())

        self.wait(done, "the acknowledgements")

    def _on_card(self) -> Sequence[tuple[int, OrderSession]]:
        return [(f, s) for f, s in enumerate(self.sessions) if s.on_card]


def enter_order_of(token: str) -> bytes:
    """What only the Enter Order with `token` has in its payload."""
    return b"UO" + token.encode()


def lost_once(direction: Direction, needle: bytes) -> Drop:
    return Drop(direction, tcp_payload_has(needle))


def run(lab: Lab) -> RetxObserved:
    script = RetxScript(lab)
    script.start()
    first, second = script.sessions
    host = token_text(second.token_base + HOST_TOKENS)
    drops = script.lose(
        lost_once(Direction.FROM_CARD, enter_order_of(token_text(2))),
        lost_once(Direction.FROM_CARD, enter_order_of(token_text(4))),
        lost_once(Direction.FROM_CARD, enter_order_of(host)),
        lost_once(Direction.TO_CARD, token_text(1).encode()),  # flow 1's Accepted
    )
    # Flow 1's first answer is the one to lose: fire it before flow 0 uses the same token.
    replied = script.fire_now(1)
    script.answered(second, replied)
    for _ in range(2):  # the second is lost
        token = script.fire_now(0)
        script.answered(first, token)
    behind = [script.fire_now(0) for _ in range(4)]  # the second of these is lost
    script.answered(first, *behind)
    assert script.enter(1) == host
    script.answered(second, host)
    script.acknowledged()
    return observe(script, drops)


def observe(script: RetxScript, drops: Drops) -> RetxObserved:
    lab = script.lab
    script.read_ring()
    return RetxObserved(
        tokens={a: sorted(ts) for a, ts in lab.exchange.engine.tokens.items()},
        statuses=[{t: o.status for t, o in s.orders.items()} for s in script.sessions],
        replies=[[(r.name, r.text("order_token")) for r in s.replies] for s in script.sessions],
        ring=[
            [
                (f.hot, parse_segment(f.data).payload)
                for f in script.ring
                if f.flow == flow and parse_segment(f.data).payload != HEARTBEAT
            ]
            for flow in range(len(ACCOUNTS))
        ],
        stream=[[p for p in packets(bytes(t)) if p != HEARTBEAT] for t in script.taken],
        lost=len(drops.dropped),
        duplicate_tokens=lab.exchange.stats.duplicate_tokens,
        malformed=lab.exchange.stats.malformed,
        bad_frames=lab.stack.stats.bad_frames,
    )
