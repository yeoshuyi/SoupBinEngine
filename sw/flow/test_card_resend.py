"""Tests for the TCP client resending while the card owns the connection, with deterministic
losses between MockNic and the minimal peer of test_tcp."""

from __future__ import annotations

from dataclasses import replace

import pytest

from sw.flow.packet import ACK, PSH, SYN, Segment, build_segment, parse_segment
from sw.flow.tcp import TcpClient, TcpError
from sw.flow.test_tcp import TOKEN, Bench, bench, order
from sw.hal.flows import RETX_MAX, RETX_SLOTS, Field, Flow, FlowError, Flows, Op
from sw.hal.mock_flows import MockFlowTable
from sw.hal.nic import RETX_MINOR
from sw.pktio.cable import Direction
from sw.pktio.loss import Drop, Drops, Match, tcp_payload_has

FLOW, OTHER = 1, 0
ACK_AND_TCP_CHECKSUM = {42, 43, 44, 45, 50, 51}


def handed_off(rto: float = 0.05) -> tuple[Bench, TcpClient]:
    b, client = bench()
    client.connect()
    client.rto = rto
    client.give_to_fpga(b.nic.flows(), FLOW, TOKEN, 1000)
    return b, client


def lose(b: Bench, *matches: Match, direction: Direction = Direction.FROM_CARD) -> Drops:
    b.peer.lose = Drops([Drop(direction, m) for m in matches])
    return b.peer.lose


def packet(mark: str) -> bytes:
    """An order the card sends as it is, told apart by its token."""
    return order(mark.encode().rjust(14, b"0"))


def fire(b: Bench, client: TcpClient, payload: bytes) -> None:
    """A frame from the card's hot path, pre-stamped from its flow's state."""
    f = b.mock.flow_table.flows[FLOW]
    s = parse_segment(client.stamped_frame(payload, TOKEN))
    stamped = replace(s, payload=payload, seq=f.seq, ack=f.ack, ip_id=f.ip_id)
    b.mock.send_hot(FLOW, build_segment(stamped), ctr=False)


def acknowledged(client: TcpClient, b: Bench) -> bool:
    return client.snd_una == b.mock.flow_table.flows[FLOW].seq


def settle(client: TcpClient, b: Bench) -> None:
    client._wait(lambda: acknowledged(client, b), 2.0, "not recovered")


def payloads(b: Bench) -> bytes:
    return bytes(b.peer.stream)


def resent_as_kept(original: bytes, again: bytes) -> bool:
    """Whether `again` is `original` but for the ACK and the TCP checksum."""
    differ = {i for i, (x, y) in enumerate(zip(original, again, strict=True)) if x != y}
    return differ <= ACK_AND_TCP_CHECKSUM


def test_a_lost_card_frame_is_resent_after_the_rto_with_the_current_ack() -> None:
    b, client = handed_off()
    lost = lose(b, tcp_payload_has(b"00000000000001"))
    fire(b, client, packet("1"))
    b.peer.send(PSH | ACK, b"reply")  # moves rcv_nxt past the ACK the frame carries
    head, seq = b.nic.retx_head(), b.mock.flow_table.flows[FLOW].seq
    settle(client, b)
    assert payloads(b).endswith(packet("1")) and client.card_retransmits == 1
    ((_, original),) = lost.dropped
    again = b.peer.frames[-1] if b.peer.segments[-1].payload else b.peer.frames[-2]
    assert resent_as_kept(original, again) and original != again
    assert parse_segment(again).ack == client.rcv_nxt == b.peer.snd_nxt
    assert (b.nic.retx_head(), b.mock.flow_table.flows[FLOW].seq) == (head, seq), "untracked"


def test_three_duplicate_acks_resend_at_once_and_partial_acks_bring_the_rest() -> None:
    b, client = handed_off(rto=1000.0)
    # The peer takes data in order only: losing the first leaves it wanting all four.
    lost = lose(b, tcp_payload_has(b"00000000000001"))
    for mark in "1234":
        client.send_order(packet(mark), with_token=False)
    settle(client, b)
    assert payloads(b).endswith(b"".join(packet(m) for m in "1234"))
    assert client.card_retransmits == 4, "each once, none waited for the RTO"
    ((_, original),) = lost.dropped
    again = next(
        f for f in b.peer.frames[::-1] if parse_segment(f).seq == parse_segment(original).seq
    )
    assert resent_as_kept(original, again)


def test_a_lost_acknowledgement_is_answered_by_a_resend_the_peer_drops() -> None:
    b, client = handed_off()
    b.peer.lose = Drops([Drop(Direction.TO_CARD, lambda f: parse_segment(f).flags == ACK)])
    client.send_order(packet("1"), with_token=False)
    settle(client, b)
    assert client.card_retransmits == 1 and payloads(b).count(packet("1")) == 1


def other_flow_fills_the_ring(b: Bench) -> None:
    flows = b.nic.flows()
    flows.set_up(
        OTHER, Flow(local_ip=1, remote_ip=2, local_port=3, remote_port=4, seq=0, ack=0, ip_id=0)
    )
    flows.give(OTHER)
    s = Segment(bytes(6), bytes(6), "0.0.0.1", "0.0.0.2", 3, 4, 0, 0, PSH | ACK, b"x")
    for _ in range(RETX_SLOTS):
        b.mock.send_hot(OTHER, build_segment(s), ctr=False)
    b.peer.nic.receive(1)  # not the peer's traffic


@pytest.mark.parametrize("newer", [False, True], ids=["nothing after it", "a later frame"])
def test_a_frame_overwritten_before_it_was_read_is_fatal_unless_acknowledged(newer: bool) -> None:
    b, client = handed_off()
    lose(b, tcp_payload_has(b"00000000000001"))
    fire(b, client, packet("1"))
    b.peer.poll()
    other_flow_fills_the_ring(b)
    if newer:
        fire(b, client, packet("2"))
    with pytest.raises(TcpError, match="no longer in the retransmit ring"):
        client._wait(lambda: False, 1.0, "no error")


def test_an_overwritten_frame_the_peer_has_is_harmless() -> None:
    b, client = handed_off()
    fire(b, client, packet("1"))
    b.peer.poll()  # it arrived
    other_flow_fills_the_ring(b)
    settle(client, b)
    for _ in range(200):  # well past the RTO
        client.poll()
    assert client.card_retransmits == 0


def test_a_card_reset_ends_the_connection() -> None:
    b, client = handed_off()
    client.send_order(packet("1"), with_token=False)
    settle(client, b)
    b.mock.flow_table = MockFlowTable(2)  # the ring's count and the flows are gone together
    with pytest.raises(TcpError, match="reset"):
        client.poll()


def test_a_reset_card_that_has_written_past_the_old_count_ends_the_connection() -> None:
    b, client = handed_off()
    client.send_order(packet("1"), with_token=False)
    settle(client, b)
    seen = b.nic.retx_head()
    b.mock.flow_table = MockFlowTable(2)
    other_flow_fills_the_ring(b)
    assert b.nic.retx_head() > seen, "the count alone cannot tell"
    with pytest.raises(TcpError, match="reset"):
        client.poll()


def test_a_flow_table_that_does_not_answer_ends_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b, client = handed_off()
    read = Flows.read

    def stuck(self: Flows, flow: int, field: Field) -> int:
        if field is Field.SEQ:
            raise FlowError("the flow command did not finish")
        return read(self, flow, field)

    other_flow_fills_the_ring(b)  # an overrun: the client asks for the flow's SEQ
    monkeypatch.setattr(Flows, "read", stuck)
    with pytest.raises(TcpError, match="did not finish"):
        client.poll()


def test_a_window_update_is_not_a_duplicate_ack() -> None:
    b, client = handed_off(rto=1000.0)
    lose(b, tcp_payload_has(b"00000000000001"))
    client.send_order(packet("1"), with_token=False)
    b.peer.poll()
    for window in (100, 200, 300, 400):
        b.peer.send(ACK, window=window)
    client.poll()
    assert client.card_retransmits == 0, "each changed the window"
    for _ in range(3):
        b.peer.send(ACK, window=400)
    client.poll()
    assert client.card_retransmits == 1


def test_a_card_without_a_ring_is_not_given_the_connection() -> None:
    b, client = bench()
    client.connect()
    b.nic.version = b.nic.version & ~0xFFFF | RETX_MINOR - 1
    with pytest.raises(TcpError, match="no retransmit ring"):
        client.give_to_fpga(b.nic.flows(), FLOW, TOKEN, 1)
    assert not client.owned and b.mock.flow_table.owned(FLOW) is None


def test_a_frame_the_ring_could_not_keep_is_refused() -> None:
    b, client = handed_off()
    fits = RETX_MAX - 54
    with pytest.raises(TcpError, match="over 248"):
        client.send_order(bytes(fits + 1), with_token=False)
    assert b.nic.retx_head() == 0
    client.send_order(bytes(fits), with_token=False)
    assert b.nic.retx_head() == 1


def test_the_cards_ack_is_written_only_when_it_moves(monkeypatch: pytest.MonkeyPatch) -> None:
    b, client = handed_off()
    written: list[int] = []
    command = b.mock.flow_table.command

    def spy(op: int, flow: int, fld: int, value: int) -> tuple[bool, int]:
        if op == Op.WRITE and fld == Field.ACK:
            written.append(value)
        return command(op, flow, fld, value)

    monkeypatch.setattr(b.mock.flow_table, "command", spy)
    start = b.peer.snd_nxt
    for _ in range(3):  # one reply, sent three times
        b.peer.snd_nxt = start
        b.peer.send(PSH | ACK, b"reply")
        client.poll()
    assert written == [client.rcv_nxt] and client.take() == b"reply"


@pytest.mark.parametrize("on_card", [False, True])
def test_the_new_tail_of_an_overlapping_segment_is_taken(on_card: bool) -> None:
    b, client = bench()
    client.connect()
    if on_card:
        client.give_to_fpga(b.nic.flows(), FLOW, TOKEN, 1)
    start = b.peer.snd_nxt
    b.peer.send(PSH | ACK, b"hello")
    client.poll()
    b.peer.snd_nxt = start  # resent, merged with what followed
    b.peer.send(PSH | ACK, b"helloworld")
    client.poll()
    b.peer.snd_nxt = start + 100  # past a gap: not taken
    b.peer.send(PSH | ACK, b"later")
    client.poll()
    assert client.take() == b"helloworld" and client.rcv_nxt == start + 10


def test_a_repeated_syn_ack_is_not_taken_as_data() -> None:
    b, client = bench()
    client.connect()
    rcv_nxt = client.rcv_nxt
    b.peer.snd_nxt = b.peer.isn
    b.peer.send(SYN | ACK)
    client.poll()
    assert client.rcv_nxt == rcv_nxt and client.take() == b""
