"""Exercise the shared board setup without a device or namespace."""

import os
from dataclasses import replace
from unittest.mock import patch

import pytest

from sw.hal.flows import Field
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic, NicError
from sw.hal.t2t import T2T_BASE, T2t, T2tError
from sw.pktio.board import deltas, prepare
from sw.pktio.feed import feed_entry
from tests.hw.board import preflight


@pytest.mark.parametrize("mirror", [True, False])
def test_prepare(mirror: bool) -> None:
    card = MockNic(flows=16, t2t=True)
    nic = Nic(card)
    t = T2t(card)
    t.set_credit(0, 10)
    t.set_credit(t.cam_entries - 1, 5)
    t.regs.update("ctrl", arm_all=1)
    flows = nic.flows()
    for i in range(flows.count):
        flows.write(i, Field.ENABLE, 1)
        if i % 2:
            flows.give(i)
    card.arrive(0, b"stale")
    nic.set_match(1, 2, feed_entry("239.1.2.3", 42))
    with patch("tests.hw.board.subprocess.check_output", return_value="591\n") as read:
        result = preflight(card, mirror=mirror)
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    assert read.call_args.args[0] == [
        *prefix,
        "ip",
        "netns",
        "exec",
        "exch",
        "cat",
        "/sys/class/net/ens16f0/statistics/tx_packets",
    ]
    assert result == dict(rx_frames=1, rx_drops=0, rx_oversize=0, rx_fcs_errors=0, tx_packets=591)
    assert t.killed and not t.regs.read_field("ctrl", "arm_all")
    assert not any(t.credit(i) for i in range(t.cam_entries))
    assert all(not flows.state(i).fpga and not flows.state(i).enable for i in range(flows.count))
    nic = Nic(card)
    assert not nic.rx_waiting(0)
    assert not any(e.key.enable for e in nic.match_table(1))
    assert nic.match_table(0)[:2] == [
        feed_entry("239.1.1.1", 31001),
        replace(feed_entry("239.1.1.1", 31002), mirror=mirror),
    ]


def test_bad_image_or_link() -> None:
    card = MockNic(flows=2, t2t=True)
    nic = Nic(card)
    read = card.read32
    with (
        patch.object(card, "read32", side_effect=lambda a: 0 if a == T2T_BASE else read(a)),
        pytest.raises(T2tError),
    ):
        prepare(nic, 31002, True)
    card.set_lock(0, False)
    with pytest.raises(NicError, match="lock"):
        prepare(nic, 31002, True)


def test_deltas() -> None:
    assert deltas(
        {"rx_frames": 0xFFFFFFFF, "tx_packets": 1}, {"rx_frames": 3, "tx_packets": 6}
    ) == {"rx_frames": 4, "tx_packets": 5}
