"""Tests of the lab exchange's network stack, driven with frames built by hand."""

from __future__ import annotations

from dataclasses import replace

from sw.flow.packet import (
    ACK,
    ARP_REPLY,
    ARP_REQUEST,
    FIN,
    PSH,
    RST,
    SYN,
    Arp,
    Segment,
    build_arp,
    build_segment,
    parse_arp,
    parse_segment,
)
from sw.pktio import udp
from tools.mock_titan.netstack import NetStack, TcpState

EX_MAC, CARD_MAC = bytes.fromhex("b49691000001"), bytes.fromhex("025342450002")
EX_IP, CARD_IP = "10.10.0.1", "10.10.0.2"
MS = 1_000_000


class Clock:
    def __init__(self) -> None:
        self.t = 0

    def __call__(self) -> int:
        return self.t


def stack() -> tuple[NetStack, Clock]:
    clock = Clock()
    s = NetStack(EX_MAC, EX_IP, clock, rto_ns=50 * MS)
    s.listen(4000)
    return s, clock


def seg(seq: int, ack: int, flags: int, payload: bytes = b"", port: int = 4000) -> bytes:
    return build_segment(
        Segment(CARD_MAC, EX_MAC, CARD_IP, EX_IP, 40000, port, seq, ack, flags, payload)
    )


def segments(s: NetStack) -> list[Segment]:
    return [parse_segment(f) for f in s.take_frames()]


def handshake(s: NetStack, isn: int = 0xFFFFFFF0) -> int:
    """Returns the server's next SEQ."""
    s.receive(seg(isn, 0, SYN))
    (synack,) = segments(s)
    assert synack.flags == SYN | ACK and synack.ack == isn + 1 and synack.dst_mac == CARD_MAC
    s.receive(seg(isn + 1, synack.seq + 1, ACK))
    assert segments(s) == []
    return (synack.seq + 1) % (1 << 32)


def test_arp_is_answered_for_our_address_only() -> None:
    s, _ = stack()
    s.receive(build_arp(Arp(ARP_REQUEST, CARD_MAC, CARD_IP, bytes(6), EX_IP)))
    s.receive(build_arp(Arp(ARP_REQUEST, CARD_MAC, CARD_IP, bytes(6), "10.10.0.9")))
    (reply,) = s.take_frames()
    assert parse_arp(reply) == Arp(ARP_REPLY, EX_MAC, EX_IP, CARD_MAC, CARD_IP)
    assert s.stats.arp_answered == 1


def test_handshake_data_in_order_and_out_of_order() -> None:
    s, _ = stack()
    nxt = handshake(s)
    (conn,) = s.accept()
    assert conn.state is TcpState.ESTABLISHED and s.accept() == []
    rcv = 0xFFFFFFF1  # wraps
    s.receive(seg(rcv, nxt, PSH | ACK, b"hello"))
    (ack,) = segments(s)
    assert ack.ack == (rcv + 5) % (1 << 32) and conn.take() == b"hello"
    s.receive(seg(rcv + 10, nxt, PSH | ACK, b"later"))  # a gap: dropped, ACK says where we are
    (dup,) = segments(s)
    assert dup.ack == (rcv + 5) % (1 << 32) and conn.take() == b"" and s.stats.out_of_order == 1
    s.receive(seg(rcv + 5, nxt, PSH | ACK, b"world"))
    segments(s)
    assert conn.take() == b"world"


def test_sending_with_go_back_n() -> None:
    s, clock = stack()
    nxt = handshake(s)
    (conn,) = s.accept()
    conn.send(b"a" * 3000)  # three segments
    sent = segments(s)
    assert [len(x.payload) for x in sent] == [1400, 1400, 200]
    s.receive(seg(0xFFFFFFF1, nxt + 1400, ACK))  # the first arrived
    clock.t += 49 * MS
    s.poll()
    assert segments(s) == []
    clock.t += 1 * MS
    s.poll()
    again = segments(s)
    assert [x.seq for x in again] == [nxt + 1400, nxt + 2800] and s.stats.retransmits == 2
    s.receive(seg(0xFFFFFFF1, nxt + 3000, ACK))
    clock.t += 100 * MS
    s.poll()
    assert segments(s) == []


def test_bad_frames_strangers_and_multicast() -> None:
    s, _ = stack()
    good = bytearray(seg(0, 0, SYN))
    good[-1 if len(good) > 54 else 50] ^= 0x40  # breaks the TCP checksum
    s.receive(bytes(good))
    assert s.stats.bad_frames == 1 and s.take_frames() == [] and s.accept() == []
    s.receive(seg(5, 9, ACK, b"x"))  # no connection
    (rst,) = segments(s)
    assert rst.flags == RST | ACK and rst.seq == 9 and rst.ack == 6 and s.stats.resets_sent == 1
    s.receive(seg(0, 0, SYN, port=4001))  # a port nobody listens on
    assert segments(s)[0].flags & RST
    feed = udp.build(
        udp.Datagram(CARD_MAC, udp.multicast_mac("239.1.1.1"), CARD_IP, "239.1.1.1", 1, 2, b"x")
    )
    s.receive(feed)
    assert s.take_frames() == []
    s.receive(udp.build(udp.Datagram(CARD_MAC, EX_MAC, CARD_IP, EX_IP, 1, 2, b"x")))
    assert s.stats.udp_in == 1


def test_duplicate_syn_fin_and_close() -> None:
    s, _ = stack()
    s.receive(seg(100, 0, SYN))
    first = segments(s)[0]
    s.receive(seg(100, 0, SYN))  # our SYN-ACK was lost
    assert segments(s)[0] == replace(first, ip_id=first.ip_id + 1)
    s.receive(seg(101, first.seq + 1, ACK))
    (conn,) = s.accept()
    nxt = first.seq + 1
    s.receive(seg(101, nxt, FIN | ACK))
    (ack,) = segments(s)
    assert ack.ack == 102 and conn.peer_fin
    conn.close()
    (fin,) = segments(s)
    assert fin.flags == FIN | ACK
    s.receive(seg(102, nxt + 1, ACK))
    assert conn.state is TcpState.CLOSED and s.connections == {}


def test_multicast_send() -> None:
    s, _ = stack()
    s.send_multicast("239.1.1.1", 31001, 50000, b"feed")
    (frame,) = s.take_frames()
    d = udp.parse(frame)
    assert (d.dst_ip, d.dst_port, d.payload, frame[:6]) == (
        "239.1.1.1",
        31001,
        b"feed",
        udp.multicast_mac("239.1.1.1"),
    )


def test_a_restarted_peer_on_the_same_port_gets_a_new_connection() -> None:
    s, _ = stack()
    handshake(s, isn=100)
    (old,) = s.accept()
    s.receive(seg(5000, 0, SYN))  # the client restarted with a new ISN
    (synack,) = segments(s)
    assert synack.flags == SYN | ACK and synack.ack == 5001
    assert old.state is TcpState.CLOSED and s.accept() == []  # not accepted before the third ACK
    s.receive(seg(5001, synack.seq + 1, ACK))
    (new,) = s.accept()
    assert new is not old and new.state is TcpState.ESTABLISHED


def test_other_hosts_frames_and_unacceptable_segments() -> None:
    s, _ = stack()
    nxt = handshake(s, isn=100)
    other = bytearray(seg(101, nxt, PSH | ACK, b"x"))
    other[0:6] = bytes.fromhex("020000000099")
    before = s.stats.segments_in
    s.receive(bytes(other))
    assert s.take_frames() == [] and s.stats.segments_in == before
    s.receive(seg(100, nxt, ACK))  # a keepalive below the window gets an ACK of where we are
    (ack,) = segments(s)
    assert ack.ack == 101 and s.stats.out_of_order == 0
