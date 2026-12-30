"""Opt-in run on a private daemon and TAP, with the same driver, replay and audit."""

import argparse
import os
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from sw.apps.t2tsession.test_retransmit_netns import TapLab
from sw.pktio.feed import feed_entry
from tests.hw import flow_handoff as driver
from tools.mock_titan.netns import NETNS, SKIP_REASON, running_exchange
from tools.seq_audit.test_handoff import feed


@pytest.mark.skipif(not NETNS, reason=SKIP_REASON)
def test_ten_cycles_on_tap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "feed.pcap"
    feed(src)
    with running_exchange(tmp_path, "--bots-off", "MM", "NOISE", "SELLER", "TAKER") as ex:
        with closing(ex.control()) as client:
            fd = client.take_tap()
        try:
            lab = TapLab(fd)
            lab.nic.set_match(0, 1, feed_entry(lab.profile.feed_group, driver.FEED_PORT))

            def run_tap(args: argparse.Namespace, log: Callable[[str], None]) -> None:
                driver.Run(lab.nic, log, lab.now).run(args)

            monkeypatch.setattr(driver, "board", run_tap)
            log = tmp_path / "run.log"
            args = [
                "--short", "--cycles", "10", "--pps", "100", "--feed", str(src),
                "--control", ex.path, "--ns", ex.ns, "--iface", ex.tap,
                "--pcap", str(tmp_path / "wire.pcap"), "--log", str(log),
            ]  # fmt: skip
            assert driver.main(args) == 0
            assert log.read_text().splitlines()[-1] == "SHORT PASS"
        finally:
            os.close(fd)
