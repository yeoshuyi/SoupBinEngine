"""Tests for the TCP client resending while the card owns the connection, with deterministic
losses between MockNic and the minimal peer of test_tcp."""

from __future__ import annotations

from dataclasses import replace

import pytest

from sw.flow.card_sent import CUT_TRIES, SETTLE_S
from sw.flow.packet import ACK, PSH, SYN, Segment, build_segment, parse_segment
from sw.flow.tcp import State, TcpClient, TcpError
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


def fire(b: Bench, client: TcpClient, payload: bytes, ctr: bool = False) -> None:
    """A frame from the card's hot path, pre-stamped from its flow's state."""
    f = b.mock.flow_table.flows[FLOW]
    s = parse_segment(client.stamped_frame(payload, TOKEN))
    stamped = replace(s, payload=payload, seq=f.seq, ack=f.ack, ip_id=f.ip_id)
    b.mock.send_hot(FLOW, build_segment(stamped), ctr=ctr)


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


def release_later(b: Bench, client: TcpClient, seconds: float) -> None:
    """The transmit ring of port 0 is taken `seconds` from now, by the client's clock."""
    due, clock = b.t + seconds, client.now

    def now() -> float:
        t = clock()
        if t >= due and b.mock.hold_tx[0]:
            b.mock.release_tx(0)
        return t

    client.now = now


def test_take_back_waits_for_a_frame_still_on_its_way_to_the_stamper() -> None:
    b, client = handed_off()
    seq = b.mock.flow_table.flows[FLOW].seq
    b.mock.hold_tx[0] = True
    client.send_order(packet("1"), with_token=False)
    release_later(b, client, 0.1)
    client.take_back()
    if b.mock.hold_tx[0]:
        b.mock.release_tx(0)  # if take_back did not wait, the frame leaves only now
    b.peer.poll()
    sent = next(s for s in b.peer.segments if s.payload == packet("1"))
    assert sent.seq == seq, "stamped before the flow went back to the host"


def cut(b: Bench, mark: str, times: int = 1) -> None:
    """A hot frame cuts the first `times` copies of packet(mark)."""
    left = [times]

    def hit(frame: bytes) -> bool:
        if not left[0] or packet(mark) not in frame:
            return False
        left[0] -= 1
        return True

    b.nic.set_preempt(True)
    b.mock.cut_host = hit


def run_for(b: Bench, client: TcpClient, seconds: float) -> None:
    end = b.t + seconds
    while b.t < end:
        client.poll()


def good_frames_only(b: Bench) -> None:
    """The peer's NIC drops bad frames, as a real one does."""
    receive = b.peer.nic.receive
    b.peer.nic.receive = lambda port: [f for f in receive(port) if not f.bad]  # type: ignore


def cut_bench() -> tuple[Bench, TcpClient]:
    b, client = handed_off(rto=1000.0)
    good_frames_only(b)
    return b, client


def test_a_cut_host_frame_is_sent_again_through_the_stamp() -> None:
    b, client = cut_bench()
    cut(b, "1")
    client.send_order(packet("1"), with_token=False)
    client.send_order(packet("2"), with_token=False)
    settle(client, b)
    assert payloads(b).endswith(packet("2") + packet("1")), "with a new SEQ, behind the other"
    assert client.cut_resends == 1 and client.take_cut_resends() == [packet("1")]
    assert client.take_cut_resends() == [] and client.card_retransmits == 0


def test_a_cut_last_frame_is_found_once_it_has_settled() -> None:
    b, client = cut_bench()
    cut(b, "1")
    start = b.t
    client.send_order(packet("1"), with_token=False)
    client._wait(lambda: client.cut_resends == 1, 1.0, "not found")
    assert b.t - start >= SETTLE_S
    settle(client, b)
    assert payloads(b).endswith(packet("1"))


def test_a_frame_still_in_the_transmit_ring_is_not_taken_for_cut() -> None:
    b, client = cut_bench()
    b.mock.hold_tx[0] = True
    client.send_order(packet("1"), with_token=False)
    run_for(b, client, 10 * SETTLE_S)
    assert client.cut_resends == 0
    b.mock.release_tx(0)
    settle(client, b)
    assert payloads(b).count(packet("1")) == 1 and client.cut_resends == 0


def test_a_frame_cut_every_time_is_given_up() -> None:
    b, client = cut_bench()
    cut(b, "1", times=1000)
    client.send_order(packet("1"), with_token=False)
    run_for(b, client, 20 * SETTLE_S)
    assert client.take_abandoned() == [packet("1")] and client.take_abandoned() == []
    assert client.cut_resends == CUT_TRIES
    assert b.nic.counters(0).preemptions == CUT_TRIES + 1 and b.nic.retx_head() == 0


def test_an_order_whose_token_the_card_wrote_is_matched_in_the_ring() -> None:
    b, client = cut_bench()
    client.send_order(packet("9"))  # the card writes the token over it
    settle(client, b)
    run_for(b, client, 3 * SETTLE_S)
    assert client.cut_resends == 0, "the ring's copy, its token written, is the frame"


def test_take_back_leaves_the_host_to_resend_what_the_card_sent() -> None:
    b, client = handed_off()
    lose(b, tcp_payload_has(b"00000000000001"))
    fire(b, client, packet("1"))
    client.take_back()
    client.flush()
    assert payloads(b).endswith(packet("1"))
    assert client.retransmits == 1 and client.card_retransmits == 0


def test_take_back_sends_a_cut_frame_from_the_host() -> None:
    b, client = cut_bench()
    cut(b, "1")
    client.send_order(packet("1"), with_token=False)
    head = b.nic.retx_head()
    client.take_back()
    assert client.cut_resends == 1 and client.take_cut_resends() == [packet("1")]
    client.flush()
    assert payloads(b).endswith(packet("1")) and b.nic.retx_head() == head, "not stamped"


def test_take_back_gives_up_a_cut_order_only_the_card_could_write() -> None:
    b, client = cut_bench()
    b.nic.set_preempt(True)
    b.mock.cut_host = lambda _: True
    client.send_order(packet("9"))
    client.take_back()
    assert client.take_abandoned() == [order(bytes(14))] and client.cut_resends == 0


def test_a_hole_still_counts_after_the_take_back() -> None:
    b, client = handed_off()
    lose(b, tcp_payload_has(b"00000000000001"))
    fire(b, client, packet("1"))
    b.peer.poll()
    other_flow_fills_the_ring(b)
    client.take_back()
    with pytest.raises(TcpError, match="no longer in the retransmit ring"):
        client._wait(lambda: False, 1.0, "no error")


def test_a_take_back_from_a_reset_card_fails_and_lets_the_connection_go() -> None:
    b, client = handed_off()
    b.mock.flow_table = MockFlowTable(2)
    with pytest.raises(TcpError, match="reset"):
        client.take_back()
    assert not client.owned and client.state is State.LOST
    with pytest.raises(TcpError, match="not lost"):
        client.send(b"x")
    b.peer.poll()
    heard = len(b.peer.segments)
    b.peer.send(PSH | ACK, b"reply")
    client.poll()
    b.peer.poll()
    assert client.take() == b"" and len(b.peer.segments) == heard, "not even an ACK"


def test_a_card_that_does_not_take_the_queued_frames_keeps_the_flow() -> None:
    b, client = handed_off()
    b.mock.hold_tx[0] = True
    client.send_order(packet("1"), with_token=False)
    with pytest.raises(TcpError, match="did not take"):
        client.take_back()
    assert client.owned and b.mock.flow_table.owned(FLOW) is not None


def test_an_overwritten_host_frame_that_fills_the_hole_is_not_resent() -> None:
    b, client = cut_bench()
    client.send_order(packet("1"), with_token=False)
    b.peer.poll()
    other_flow_fills_the_ring(b)
    settle(client, b)
    run_for(b, client, 3 * SETTLE_S)
    assert client.cut_resends == 0 and payloads(b).count(packet("1")) == 1


def test_a_cut_frame_beside_an_overwritten_one_ends_the_connection() -> None:
    b, client = cut_bench()
    cut(b, "1")
    client.send_order(packet("1"), with_token=False)
    client.send_order(packet("2"), with_token=False)
    b.peer.poll()
    other_flow_fills_the_ring(b)
    for _ in range(2):  # and it stays ended
        with pytest.raises(TcpError, match="unknown"):
            client.poll()
    assert client.cut_resends == 0 and client.take_abandoned() == []
    with pytest.raises(TcpError, match="unknown"):  # nothing more could be checked or resent
        client.send_order(packet("3"), with_token=False)
    assert packet("3") not in payloads(b)


def test_a_cut_frame_beside_an_overwritten_fired_order_ends_the_connection() -> None:
    b, client = cut_bench()
    cut(b, "1")
    client.send_order(packet("1"), with_token=False)
    fire(b, client, packet("2"), ctr=True)  # as long as the cut frame, and it takes a token
    b.peer.poll()
    other_flow_fills_the_ring(b)
    with pytest.raises(TcpError, match="unknown"):
        client.poll()


def full_ring(b: Bench, monkeypatch: pytest.MonkeyPatch, marker: bytes) -> None:
    """The transmit ring takes no frame that has `marker` in it, until monkeypatch.undo()."""
    send = b.nic.send

    def refuse(port: int, frames: list[bytes], **kwargs: object) -> int:
        return 0 if marker in frames[0] else send(port, frames, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(b.nic, "send", refuse)


def both_cut(monkeypatch: pytest.MonkeyPatch) -> tuple[Bench, TcpClient]:
    b, client = cut_bench()
    b.nic.set_preempt(True)
    left = [2]

    def hit(frame: bytes) -> bool:
        left[0] -= 1
        return left[0] >= 0

    b.mock.cut_host = hit
    client.send_order(packet("1"), with_token=False)
    client.send_order(packet("2"), with_token=False)
    full_ring(b, monkeypatch, packet("1")[-24:])
    return b, client


def test_cut_frames_a_full_transmit_ring_refused_are_sent_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b, client = both_cut(monkeypatch)
    with pytest.raises(TcpError, match="stayed full"):
        run_for(b, client, 1.0)
    monkeypatch.undo()
    run_for(b, client, 5 * SETTLE_S)
    settle(client, b)
    assert payloads(b).endswith(packet("1") + packet("2")) and client.cut_resends == 2


def test_cut_frames_a_full_transmit_ring_refused_at_the_take_back_are_sent_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b, client = both_cut(monkeypatch)
    client.rto = 0.05
    client.take_back()
    assert client.cut_resends == 2
    monkeypatch.undo()
    client.flush()
    assert payloads(b).endswith(packet("1") + packet("2"))


def test_the_settle_time_starts_once_the_card_is_seen_to_have_taken_the_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b, client = cut_bench()
    cut(b, "1")
    seen: list[float] = []
    done = b.nic.tx_done

    def slow(port: int, mark: int) -> bool:
        b.t += 10 * SETTLE_S  # a slow bus
        seen.append(b.t)
        return done(port, mark)

    monkeypatch.setattr(b.nic, "tx_done", slow)
    client.send_order(packet("1"), with_token=False)
    client._wait(lambda: client.cut_resends == 1, 1.0, "not found")
    assert b.t - seen[0] >= SETTLE_S
