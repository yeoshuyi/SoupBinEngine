"""Tests for the TCP client on MockNic, with a cable to a minimal peer on the other port.

The peer accepts only in-order data and checks that every byte it is sent again matches what it
already has. It can drop segments, which the client must resend (at random, or by the rules of a
`Drops` as a cable would), and it can send data, which the client must take and acknowledge. Time
is fake: every look at the clock lets the peer run.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

import pytest

from sw.flow.packet import (
    ACK,
    ARP_REPLY,
    ARP_REQUEST,
    FIN,
    PSH,
    SYN,
    Arp,
    Segment,
    build_arp,
    build_segment,
    parse_arp,
    parse_segment,
)
from sw.flow.tcp import Counter, Endpoint, State, TcpClient, TcpError
from sw.hal.flows import CtrFormat, Field
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.pktio.cable import Direction
from sw.pktio.loss import Drops

CLIENT = Endpoint(b"\x02\x00\x00\x00\x00\x01", "10.0.0.1", 40000)
PEER = Endpoint(b"\x02\x00\x00\x00\x00\x02", "10.9.0.1", 9000)
TOKEN = Counter(CtrFormat.DEC, 14, 4, 3, ord("O"))


def order(token: bytes = bytes(14), kind: bytes = b"O") -> bytes:
    body = kind + token + b"q" * 20
    return (len(body) + 1).to_bytes(2, "big") + b"U" + body


@dataclass
class Peer:
    nic: Nic
    rng: random.Random
    drop: float = 0.0
    isn: int = 0x7FFFFFF0
    rcv_nxt: int = 0
    snd_nxt: int = 0
    stream: bytearray = field(default_factory=bytearray)
    start: int = 0  # the client's first data byte's SEQ
    segments: list[Segment] = field(default_factory=list)
    fin: bool = False
    ip_id: int = 0
    lose: Drops | None = None
    frames: list[bytes] = field(default_factory=list)  # as they arrived, one per segment

    def send(self, flags: int, payload: bytes = b"", window: int = 0xFFFF) -> None:
        s = Segment(
            PEER.mac, CLIENT.mac, PEER.ip, CLIENT.ip, PEER.port, CLIENT.port, self.snd_nxt,
            self.rcv_nxt, flags, payload, self.ip_id,
            window=window,
        )  # fmt: skip
        self.ip_id += 1
        self.snd_nxt = (self.snd_nxt + s.length) % (1 << 32)
        frame = build_segment(s)
        if self.lose is not None and self.lose(Direction.TO_CARD, frame):
            return
        assert self.nic.send(1, [frame.ljust(60, b"\0")]) == 1

    def poll(self) -> None:
        for rx in self.nic.receive(1):
            assert not rx.bad, "nothing poisoned reaches the peer here"
            arp = parse_arp(rx.data)
            if arp is not None:
                if arp.op == ARP_REQUEST and arp.target_ip == PEER.ip:
                    reply = Arp(ARP_REPLY, PEER.mac, PEER.ip, arp.sender_mac, arp.sender_ip)
                    self.nic.send(1, [build_arp(reply)])
                continue
            s = parse_segment(rx.data)  # checks both checksums
            if self.rng.random() < self.drop:
                continue
            if self.lose is not None and self.lose(Direction.FROM_CARD, rx.data):
                continue
            self.segments.append(s)
            self.frames.append(rx.data)
            if s.flags & SYN:
                self.rcv_nxt = self.start = (s.seq + 1) % (1 << 32)
                self.snd_nxt = self.isn
                self.send(SYN | ACK)
                continue
            at = (s.seq - self.start) % (1 << 32)
            have = len(self.stream)
            if at < have:  # sent again: it must match
                overlap = s.payload[: have - at]
                assert bytes(self.stream[at : at + len(overlap)]) == overlap
            if at <= have and at + len(s.payload) > have:
                self.stream += s.payload[have - at :]
            if at + len(s.payload) >= have:
                self.rcv_nxt = (self.start + len(self.stream)) % (1 << 32)
            if s.flags & FIN and at + len(s.payload) == len(self.stream):
                self.rcv_nxt = (self.rcv_nxt + 1) % (1 << 32)
                self.fin = True
                self.send(FIN | ACK)
            elif s.length:
                self.send(ACK)


@dataclass
class Bench:
    mock: MockNic
    nic: Nic
    peer: Peer
    t: float = 0.0

    def now(self) -> float:
        self.t += 0.001
        self.peer.poll()
        return self.t


def bench(drop: float = 0.0, flows: int = 2, seed: int = 1) -> tuple[Bench, TcpClient]:
    mock = MockNic(flows=flows)
    mock.cable = {0: 1, 1: 0}
    nic = Nic(mock)
    b = Bench(mock, nic, Peer(nic, random.Random(seed), drop))
    client = TcpClient(nic, 0, CLIENT, PEER.ip, PEER.port, now=b.now, rto=0.05, isn=0xFFFFFF00)
    return b, client


def test_connect_send_through_loss_and_close() -> None:
    b, client = bench(drop=0.2)
    client.connect()
    assert client.state is State.ESTABLISHED and client.remote_mac == PEER.mac
    data = random.Random(2).randbytes(20000)  # SEQ wraps past 2**32 on the way
    client.send(data)
    client.flush()
    assert bytes(b.peer.stream) == data
    assert client.retransmits > 0
    b.peer.drop = 0.0
    b.peer.send(PSH | ACK, b"hello")
    client._wait(lambda: client.received == bytearray(b"hello"), 1.0, "no data")
    assert client.take() == b"hello" and client.take() == b""
    client.close()
    closed: State = client.state
    assert closed is State.DONE and b.peer.fin


def test_the_card_carries_on_where_the_host_left_off_and_back() -> None:
    b, client = bench()
    flows = b.nic.flows()
    client.connect()
    client.send(b"login" * 10)
    client.flush()
    client.give_to_fpga(flows, 1, TOKEN, 1000)
    for _ in range(5):
        client.send_order(order(b"junk-in-token!"))
    client.send_order(order(kind=b"H"), with_token=False)  # a heartbeat: no token
    # The exchange answers while the card owns the flow: the card's ACK follows.
    b.peer.send(PSH | ACK, b"accepted")
    client._wait(lambda: bool(client.received), 1.0, "no data")
    assert flows.read(1, Field.ACK) == client.rcv_nxt == b.peer.snd_nxt
    token = client.take_back()
    assert token == 1005
    client.send(b"after")
    client.flush()
    stream = bytes(b.peer.stream)
    tokens = [stream.find(order(str(t).rjust(14, "0").encode())) for t in range(1000, 1005)]
    assert all(at > 0 for at in tokens) and tokens == sorted(tokens), "tokens in order"
    assert stream.endswith(order(kind=b"H") + b"after")
    # Every segment the peer saw came in order: SEQ never jumped or repeated.
    data_segments = [s for s in b.peer.segments if s.payload]
    ends = [(s.seq - b.peer.start) % (1 << 32) for s in data_segments]
    assert ends == sorted(ends)
    pure = [s for s in b.peer.segments if not s.payload and not s.flags & (SYN | FIN)]
    assert pure and all(s.flags == ACK for s in pure)


def test_a_connection_with_data_in_flight_is_not_handed_over() -> None:
    b, client = bench()
    client.connect()
    b.peer.drop = 1.0
    client.send(b"x" * 10)
    with pytest.raises(TcpError, match="unacknowledged"):
        client.give_to_fpga(b.nic.flows(), 0, TOKEN, 1)


def test_the_host_cannot_send_on_a_connection_the_card_owns() -> None:
    b, client = bench()
    client.connect()
    client.give_to_fpga(b.nic.flows(), 0, TOKEN, 1)
    with pytest.raises(TcpError, match="card owns"):
        client.send(b"x")
    with pytest.raises(TcpError, match="too short"):
        client.send_order(b"tiny")
    with pytest.raises(TcpError, match="card owns"):
        client.flush()
    client.take_back()
    with pytest.raises(TcpError, match="doesn't own"):
        client.send_order(order())


def test_no_arp_reply_times_out() -> None:
    b, client = bench()
    b.peer.nic = Nic(MockNic())  # the peer listens elsewhere: nobody answers
    with pytest.raises(TcpError, match="ARP"):
        client.connect()


def test_counter_encoding() -> None:
    assert TOKEN.encode(1234) == 0x1234 and TOKEN.decode(0x1234) == 1234
    hexc = Counter(CtrFormat.HEX, 8, 0)
    assert hexc.encode(0xBEEF) == 0xBEEF == hexc.decode(0xBEEF)


def test_a_late_older_ack_does_not_move_back() -> None:
    b, client = bench()
    client.connect()
    client.give_to_fpga(b.nic.flows(), 0, TOKEN, 1)
    client.send_order(order())
    client.send_order(order())
    b.now()  # the peer takes both
    first, second = [s for s in b.peer.segments if s.payload][-2:]
    newest = (second.seq + len(second.payload)) % (1 << 32)
    client._acked(newest)
    client._acked((first.seq + len(first.payload)) % (1 << 32))  # reordered, older
    assert client.snd_una == newest
    client.take_back()
    client.flush()  # nothing outstanding: returns at once


def test_a_token_that_does_not_fit_is_refused() -> None:
    with pytest.raises(ValueError):
        TOKEN.encode(10**14)
    with pytest.raises(ValueError):
        Counter(CtrFormat.BIN, 2, 0).encode(1 << 16)
    with pytest.raises(ValueError):
        TOKEN.encode(-1)


def test_the_stamped_frame_is_what_the_card_sends_before_stamping() -> None:
    _, client = bench()
    with pytest.raises(TcpError, match="MAC is not known"):
        client.stamped_frame(order(), TOKEN)
    client.connect()
    s = parse_segment(client.stamped_frame(order(b"junk-in-token!"), TOKEN))
    assert (s.src_mac, s.dst_mac, s.src_ip, s.dst_ip) == (CLIENT.mac, PEER.mac, CLIENT.ip, PEER.ip)
    assert (s.src_port, s.dst_port, s.flags) == (CLIENT.port, PEER.port, PSH | ACK)
    assert (s.seq, s.ack, s.ip_id) == (0, 0, 0)  # the card's to stamp
    assert s.payload == order()  # the token zeroed, for the card to stamp too
    with pytest.raises(TcpError, match="too short"):
        client.stamped_frame(b"\x00\x05UO", TOKEN)
