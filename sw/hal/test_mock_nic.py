"""Tests of MockNic's cut host frames: what a hot frame pre-empting a host frame leaves behind."""

from __future__ import annotations

from copy import deepcopy

from sw.hal.flows import Field, FlowTag
from sw.hal.nic import Nic
from sw.hal.t2t import Reason, T2t
from sw.hal.test_mock_flows import FLOW, card, frame, order
from sw.hal.test_mock_t2t import SETTLE, Card, add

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


def test_copy_owns_its_clock_links_flows_and_pending_commit() -> None:
    original = Card(credits=2)
    original.feed(add(), settle=0)
    trial = deepcopy(original.model)
    block = trial.t2t
    assert block is not None and block.pending
    trial.cycles += SETTLE
    assert T2t(trial).credit(0) == 1
    assert original.t2t.credit(0) == 2
    Nic(trial).flows().take_back(0)
    T2t(trial).fire(0)
    assert [r.reason for r in T2t(trial).read_log()] == [Reason.COMMITTED, Reason.NOT_OWNED]
    assert original.model.flow_table.owned(0) is not None
    trial.set_lock(0, False)
    assert not block.locked[0] and original.model.block_lock[0]
    original.model.cycles += SETTLE
    assert original.t2t.credit(0) == 1
