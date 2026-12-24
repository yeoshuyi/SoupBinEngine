"""The exchange on kernel sockets: the same order sessions and feed as the lab, over real TCP/UDP.

`KernelExchange` runs in one thread around a selector:
- a TCP listener per partition, on the profile's session ports; each connection it accepts becomes
  an order session on that partition;
- a UDP socket that sends the feed to the profile's multicast group, out of the bound address;
- the players, stepped on the wall clock;
- optionally a control channel (`control.ControlServer`) on a Unix socket.

The kernel does TCP (retransmission, windows, teardown), so this module only moves bytes. A
connection that ends, or resets, ends its session as a lost connection, which cancels its orders
as on the cable. A client that stops reading has its connection dropped once `MAX_PENDING` bytes
wait for it, so a stuck reader cannot grow the daemon without bound.
"""

from __future__ import annotations

import ipaddress
import selectors
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from sw.pktio.profile import Profile
from tools.mock_titan.bots import Players
from tools.mock_titan.exchange import Exchange, ServerSession

MS = 1_000_000
MAX_PENDING = 4 << 20  # bytes queued for one client before it is dropped
RECV = 65536
LINGER_NS = 5_000_000_000  # a closed session's last bytes wait this long for a reader
FEED_TTL = 1  # the feed stays on the link


@dataclass
class _Conn:
    sock: socket.socket
    partition: int
    session: ServerSession
    out: bytearray = field(default_factory=bytearray)
    ended: bool = False  # the peer closed or reset: flush nothing more
    closed_ns: int | None = None  # when the session closed; its last bytes get LINGER_NS


class KernelExchange:
    def __init__(
        self,
        exchange: Exchange,
        profile: Profile,
        bind: str,
        players: Players | None = None,
        feed_to: tuple[str, int] | None = None,
        session_ports: tuple[int, ...] | None = None,
        clock: Callable[[], int] = time.time_ns,
    ) -> None:
        """`bind` is the address the listeners and the feed use. `feed_to` overrides where the feed
        goes (the profile's group and port), e.g. for a unicast test on loopback. `session_ports`
        overrides the profile's, and port 0 there binds an ephemeral port: `ports` holds the
        ones bound."""
        self.exchange = exchange
        self.profile = profile
        self.players = players
        self.clock = clock
        self.sel = selectors.DefaultSelector()
        self.conns: list[_Conn] = []
        self.ports: list[int] = []
        self.feed_packets = 0
        self.dropped_slow = 0
        self.feed_errors = 0  # packets the kernel would not send, e.g. with the link down
        self._listeners: list[socket.socket] = []
        for partition, port in enumerate(session_ports or profile.session_ports):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((bind, port))
            s.listen(8)
            s.setblocking(False)
            self.sel.register(s, selectors.EVENT_READ, ("listen", partition))
            self._listeners.append(s)
            self.ports.append(s.getsockname()[1])
        self.feed_to = feed_to or (profile.feed_group, profile.feed_udp_port)
        self.feed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.feed.bind((bind, 0))
        if ipaddress.IPv4Address(self.feed_to[0]).is_multicast:
            self.feed.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, FEED_TTL)
            self.feed.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(bind))
        self.exchange.start(clock())

    def serve_once(self, timeout: float = MS / 1e9) -> None:
        """Wait up to `timeout` seconds for sockets, move what came, then run a tick."""
        for key, _ in self.sel.select(timeout):
            kind, what = key.data
            if kind == "listen":
                self._accept(key.fileobj, what)  # type: ignore[arg-type]
            elif kind == "conn":
                self._read(what)
            else:
                what(key.fileobj)  # a handler registered by `watch`
        self.tick()

    def watch(self, sock: socket.socket, handler: Callable[[socket.socket], object]) -> None:
        """Call `handler(sock)` from the loop when `sock` can be read."""
        self.sel.register(sock, selectors.EVENT_READ, ("other", handler))

    def unwatch(self, sock: socket.socket) -> None:
        self.sel.unregister(sock)

    def tick(self) -> None:
        now = self.clock()
        if self.players is not None:
            self.players.step(now)
        for c in self.conns:
            c.session.poll(now)
            c.out += c.session.take()
            if not c.ended:
                self._flush(c)
            if len(c.out) > MAX_PENDING:
                self.dropped_slow += 1
                c.session.close(now, "slow consumer")
                c.ended = True
            if c.session.closed and c.closed_ns is None:
                c.closed_ns = now
            lingered = c.closed_ns is not None and now - c.closed_ns > LINGER_NS
            if c.ended or lingered or (c.session.closed and not c.out):
                self._drop(c, now)
        self.conns = [c for c in self.conns if c.sock.fileno() != -1]
        for packet in self.exchange.publisher.flush():
            try:
                self.feed.sendto(packet.encode(), self.feed_to)
                self.feed_packets += 1
            except OSError:  # a lost packet, which MoldUDP64's sequence numbers show
                self.feed_errors += 1

    def close(self) -> None:
        now = self.clock()
        for c in self.conns:
            self._drop(c, now)
        self.conns = []
        for s in self._listeners:
            self.sel.unregister(s)
            s.close()
        self.feed.close()
        self.sel.close()

    def _accept(self, listener: socket.socket, partition: int) -> None:
        try:
            sock, _ = listener.accept()
        except OSError:  # gone before it was taken, or out of descriptors: the next can come
            return
        sock.setblocking(False)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # an order goes out at once
        c = _Conn(sock, partition, self.exchange.connect(partition, self.clock()))
        self.conns.append(c)
        self.sel.register(sock, selectors.EVENT_READ, ("conn", c))

    def _read(self, c: _Conn) -> None:
        try:
            data = c.sock.recv(RECV)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            c.session.receive(self.clock(), data)
        else:  # the peer closed or reset: its session is lost, as on the cable
            c.ended = True

    def _flush(self, c: _Conn) -> None:
        while c.out:
            try:
                sent = c.sock.send(c.out)
            except BlockingIOError:
                break
            except OSError:
                c.ended = True
                return
            del c.out[:sent]
        events = selectors.EVENT_READ | (selectors.EVENT_WRITE if c.out else 0)
        if self.sel.get_key(c.sock).events != events:
            self.sel.modify(c.sock, events, ("conn", c))

    def _drop(self, c: _Conn, now: int) -> None:
        if not c.session.closed:
            c.session.close(now, "connection lost")
        if c.sock.fileno() != -1:
            self.sel.unregister(c.sock)
            c.sock.close()
