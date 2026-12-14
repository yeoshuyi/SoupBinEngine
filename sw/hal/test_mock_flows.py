"""Tests for MockNic's order port: the stamper model against frames scapy builds with the values the
card should write, and the flows' bookkeeping through the driver."""

from __future__ import annotations

import random

import pytest
from scapy.layers.inet import IP, TCP
from scapy.layers.l2 import Ether

from sw.hal.flows import CtrFormat, Field, Flow, FlowTag, ctr_cfg
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic

CFG = ctr_cfg(CtrFormat.DEC, 14, 4, 3, ord("O"))
FLOW = Flow(
    0x0A000001, 0x0A090001, 40000, 9000, 0xFFFFFF00, 0x12345678, 0xFFFE, 0x99999999999998, CFG
)


def frame(
    seq: int, ack: int, ip_id: int, payload: bytes, flags: str = "PA", sport: int = 40000
) -> bytes:
    return bytes(
        Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02")
        / IP(src="10.0.0.1", dst="10.9.0.1", id=ip_id)
        / TCP(sport=sport, dport=9000, seq=seq, ack=ack, flags=flags, window=4096)
        / payload
    )


def order(token: bytes) -> bytes:
    body = b"O" + token + b"x" * 30
    return (len(body) + 1).to_bytes(2, "big") + b"U" + body


def card() -> tuple[MockNic, Nic]:
    mock = MockNic(flows=2)
    mock.cable = {0: 1, 1: 0}
    nic = Nic(mock)
    nic.flows().set_up(0, FLOW)
    nic.flows().give(0)
    return mock, nic


def test_host_frames_are_stamped_as_scapy_builds_them() -> None:
    _, nic = card()
    zero = order(bytes(14))
    nic.send(0, [frame(0, 0, 0, zero), frame(0, 0, 0, zero, "FA")], tags=[FlowTag(0, True)] * 2)
    got = nic.receive(1)
    first = frame(FLOW.seq, FLOW.ack, FLOW.ip_id, order(b"99999999999998"))
    # SEQ wraps past 2**32, the IP ID past 0xFFFF, the token to 99999999999999.
    second = frame(
        (FLOW.seq + len(zero)) & 0xFFFFFFFF, FLOW.ack, 0xFFFF, order(b"99999999999999"), "FA"
    )
    assert [(f.data, f.bad) for f in got] == [(first, False), (second, False)]
    back = nic.flows().take_back(0)
    assert back.seq == (FLOW.seq + 2 * len(zero) + 1) & 0xFFFFFFFF  # FIN takes one
    assert back.ip_id == 0 and back.ctr == 0, "the token wrapped to zeros"
    assert nic.flows().state(0).wrapped


@pytest.mark.parametrize("fault", ["stranger", "options", "type"])
def test_frames_failing_the_checks_go_out_poisoned_and_advance_nothing(fault: str) -> None:
    _, nic = card()
    data = frame(0, 0, 0, order(bytes(14)), sport=40001 if fault == "stranger" else 40000)
    if fault == "options":
        pkt = Ether(data)
        pkt[IP].options = b"\x01\x01\x01\x00"
        del pkt[IP].ihl, pkt[IP].len, pkt[IP].chksum, pkt[TCP].chksum
        data = bytes(pkt)
    if fault == "type":
        data = frame(0, 0, 0, order(bytes(14)).replace(b"UO", b"UX"))
    nic.send(0, [data], tags=[FlowTag(0, True)])
    assert [f.bad for f in nic.receive(1)] == [True]
    assert nic.flows().read(0, Field.SEQ) == FLOW.seq


def test_untagged_and_host_owned_frames_pass_untouched() -> None:
    _, nic = card()
    data = frame(5, 6, 7, order(bytes(14)))
    nic.send(0, [data, data], tags=[None, FlowTag(1, True)])  # flow 1 is the host's
    assert [f.data for f in nic.receive(1)] == [data, data]
    assert nic.flows().read(0, Field.SEQ) == FLOW.seq


def test_hot_frames_advance_their_flow_unless_poisoned() -> None:
    mock, nic = card()
    rng = random.Random(1)
    seq = FLOW.seq
    for _ in range(10):
        payload = order(bytes(14)) + rng.randbytes(rng.randrange(20))
        poison = rng.random() < 0.3
        mock.send_hot(0, frame(seq, FLOW.ack, 0, payload), ctr=False, poison=poison)
        if not poison:
            seq = (seq + len(payload)) & 0xFFFFFFFF
    assert nic.flows().read(0, Field.SEQ) == seq
    assert len(nic.receive(1)) == 10


def test_a_mock_without_flows_has_none() -> None:
    assert Nic(MockNic()).flows().count == 0
