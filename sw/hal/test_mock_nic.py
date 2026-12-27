"""Tests of MockNic's cut host frames: what a hot frame pre-empting a host frame leaves behind."""

from __future__ import annotations

from sw.hal.flows import Field, FlowTag
from sw.hal.test_mock_flows import FLOW, card, frame, order

FIRST, SECOND = order(b"1" * 14), order(b"2" * 14)


def sent(payload: bytes) -> bytes:
    return frame(0, 0, 0, payload)


def test_a_cut_frame_goes_out_bad_and_takes_no_sequence_space() -> None:
    mock, nic = card()
    mock.cut_host = lambda data: data == sent(FIRST)
    nic.send(0, [sent(FIRST), sent(SECOND)], tags=[FlowTag(0, False)] * 2)
    cut, whole = nic.receive(1)
    assert cut.bad and not whole.bad
    assert whole.data == frame(FLOW.seq, FLOW.ack, FLOW.ip_id, SECOND)
    flows = nic.flows()
    assert flows.read(0, Field.SEQ) == (FLOW.seq + len(SECOND)) & 0xFFFFFFFF
    assert flows.read(0, Field.IP_ID) == (FLOW.ip_id + 1) & 0xFFFF
    head, kept = nic.retx_frames()
    assert head == 1 and [f.data for f in kept] == [whole.data]


def test_a_cut_is_counted_on_port_0() -> None:
    mock, nic = card()
    mock.cut_host = lambda _: True
    nic.send(0, [sent(FIRST)])
    assert [nic.counters(p).preemptions for p in (0, 1)] == [1, 0]
    ours, theirs = nic.traffic(0), nic.traffic(1)
    assert ours is not None and theirs is not None
    assert (ours.tx_frames, ours.tx_fcs_errors) == (1, 1)
    assert (theirs.rx_frames, theirs.rx_fcs_errors, theirs.tx_fcs_errors) == (1, 1, 0)


def test_only_port_0_frames_are_cut_and_only_with_preemption_on() -> None:
    mock, nic = card()
    offered: list[bytes] = []

    def cut(data: bytes) -> bool:
        offered.append(data)
        return True

    mock.cut_host = cut
    nic.send(1, [sent(FIRST)])
    nic.set_preempt(False)
    nic.send(0, [sent(SECOND)])
    assert offered == [] and nic.counters(0).preemptions == 0
    assert [f.bad for port in (0, 1) for f in nic.receive(port)] == [False, False]
