"""The lab in one process: the NIC model's port 0 cabled to the exchange running on frames.

`Lab` owns the model time, in nanoseconds. Each `step()` runs a millisecond of the exchange's
side:
- the cable moves frames both ways;
- new TCP connections become order sessions on the partition of the port they reached;
- session bytes move between TCP and SoupBinTCP;
- the feed is published to its multicast group;
- the timers run.

`now()` is a clock for host code (seconds, as `TcpClient` takes them). Each look at it lets the
exchange's side run a step, so host code that waits on its clock lets the lab run meanwhile.
"""

from __future__ import annotations

from collections.abc import Callable

from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.pktio.cable import Cable, Captured, Pump
from sw.pktio.profile import Profile, apply_port_roles
from tools.mock_titan.exchange import Exchange, ServerSession
from tools.mock_titan.netstack import Connection, NetStack, TcpState

EXCHANGE_MAC = bytes.fromhex("b49691000001")
T0 = 1_798_675_200 * 1_000_000_000  # 2027-01-01
MS = 1_000_000
FEED_SRC_PORT = 50000


class Lab:
    card: MockNic  # the card model, when the lab makes its own card

    def __init__(
        self,
        exchange: Exchange,
        profile: Profile | None = None,
        flows: int = 2,
        step_ns: int = MS,
        t2t: bool = False,
        nic: Nic | None = None,
        cable: Callable[[NetStack, Callable[[], int], list[Callable[[Captured], None]]], Pump]
        | None = None,
    ) -> None:
        """`exchange` is started here, at the lab's start time. `t2t` gives the card model its
        tick-to-trade block. A lab may instead be given a card, `nic`, with a `cable` that joins
        it to the exchange's stack (made from the stack, the clock and the capture sinks), such
        as a card in simulation behind a sw.pktio.port_cable.PortCable."""
        self.profile = profile or Profile()
        self.t = T0
        self.step_ns = step_ns
        if (nic is None) != (cable is None):
            raise ValueError("a lab given a card needs the cable to it, and only then")
        if nic is None:
            self.card = MockNic(flows=flows, t2t=t2t)
            nic = Nic(self.card)
        self.nic = nic
        apply_port_roles(self.nic, self.profile)
        self.exchange = exchange
        self.exchange.start(self.t)
        self.stack = NetStack(
            EXCHANGE_MAC, self.profile.exchange_ip, lambda: self.t, rto_ns=50 * MS
        )
        for port in self.profile.session_ports:
            self.stack.listen(port)
        self.captured: list[Captured] = []
        sinks: list[Callable[[Captured], None]] = [self.captured.append]
        self.cable: Pump
        if cable is None:
            self.cable = Cable(self.card, 0, self.stack, lambda: self.t, sinks)
        else:
            self.cable = cable(self.stack, lambda: self.t, sinks)
        self.sessions: list[tuple[Connection, ServerSession]] = []
        self.before_step: list[Callable[[int], None]] = []  # e.g. the players

    def step(self) -> None:
        self.t += self.step_ns
        for hook in self.before_step:
            hook(self.t)
        self.cable.pump()
        for conn in self.stack.accept():
            partition = self.profile.session_ports.index(conn.local_port)
            self.sessions.append((conn, self.exchange.connect(partition, self.t)))
        for conn, session in self.sessions:
            data = conn.take()
            if data:
                session.receive(self.t, data)
            session.poll(self.t)
            if conn.state is TcpState.CLOSED:  # the connection is gone: so is its session
                session.close(self.t, "connection lost")
            out = session.take()
            if conn.state is TcpState.ESTABLISHED and not conn.our_fin:
                if out:
                    conn.send(out)
                if session.closed or conn.peer_fin:
                    conn.close()
        self.sessions = [(c, s) for c, s in self.sessions if c.state is not TcpState.CLOSED]
        for packet in self.exchange.publisher.flush():
            self.stack.send_multicast(
                self.profile.feed_group, self.profile.feed_udp_port, FEED_SRC_PORT, packet.encode()
            )
        self.stack.poll()
        self.cable.pump()

    def now(self) -> float:
        self.step()
        return self.t / 1e9

    def run(self, seconds: float) -> None:
        end = self.t + int(seconds * 1e9)
        while self.t < end:
            self.step()
