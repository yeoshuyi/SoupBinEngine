"""Opt-in run on a private daemon and TAP, with the same driver, replay and audit."""

import argparse
import os
from contextlib import closing
from pathlib import Path

import pytest

from sw.apps.t2tsession.test_retransmit_netns import TapLab
from sw.pktio.feed import feed_entry
from tests.hw.flow_handoff import FEED_PORT, Run
from tools.mock_titan.netns import NETNS, SKIP_REASON, running_exchange
from tools.seq_audit.test_handoff import feed


@pytest.mark.skipif(not NETNS, reason=SKIP_REASON)
def test_ten_cycles_on_tap(tmp_path: Path) -> None:
    src = tmp_path / "feed.pcap"
    feed(src)
    with running_exchange(tmp_path, "--bots-off", "MM", "NOISE", "SELLER", "TAKER") as ex:
        with closing(ex.control()) as client:
            fd = client.take_tap()
        try:
            lab = TapLab(fd)
            lab.nic.set_match(0, 1, feed_entry(lab.profile.feed_group, FEED_PORT))
            args = argparse.Namespace(
                control=ex.path,
                ns=ex.ns,
                iface=ex.tap,
                cycles=10,
                pps=100,
                feed=src,
                pcap=tmp_path / "wire.pcap",
            )
            Run(lab.nic, print, lab.now).run(args)
        finally:
            os.close(fd)
    print("PASS")
