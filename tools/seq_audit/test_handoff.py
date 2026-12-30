"""Run the board script against the in-process exchange with a model clock."""

from __future__ import annotations

import gc
import sys
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest

from sw.apps.console.runtime import ACCOUNTS, SPECS
from sw.hal.t2t import Reason, T2t
from sw.hal.xdma import XdmaBus
from sw.pktio import pcap
from sw.pktio.feed import feed_entry
from sw.proto import soupbintcp
from tb.lib.test_t2t_orders import run_card_clock
from tests.hw import flow_handoff as driver
from tools.mock_titan.control import Tally
from tools.mock_titan.exchange import Exchange
from tools.mock_titan.lab import Lab
from tools.seq_audit import capture
from tools.seq_audit.test_peer import PROC
from tools.synth_titan_feed.feed import Config, build, records


def feed(path: Path) -> list[pcap.Record]:
    config = Config(events=300, port=driver.FEED_PORT)
    frames = list(records(build(config), config))
    pcap.write(path, frames)
    return frames


def test_ten_cycles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, dst, log = (tmp_path / name for name in ("feed.pcap", "wire.pcap", "run.log"))
    frames = feed(src)
    ex = Exchange(list(SPECS), list(ACCOUNTS))
    tally = Tally(list(ex.accounts))
    ex.listeners.append(tally)
    lab = Lab(ex, t2t=True)
    run_card_clock(lab, lab.card)
    lab.nic.set_match(0, 1, feed_entry(lab.profile.feed_group, driver.FEED_PORT))

    class Model(driver.Run):
        def cycle(self) -> None:
            super().cycle()
            if len(self.marks) == 20:
                # Leave a stamped heartbeat on the wire until the next lab clock tick.
                self.sessions[1].client.send_order(
                    soupbintcp.encode("client_heartbeat"), with_token=False
                )

    preflight = Mock(return_value={})
    monkeypatch.setitem(sys.modules, "tests.hw.board", SimpleNamespace(preflight=preflight))
    monkeypatch.setattr(XdmaBus, "open", Mock(return_value=nullcontext(lab.card)))
    monkeypatch.setattr(driver, "Run", lambda nic, log: Model(nic, log, lab.now, lambda: lab.t))
    process = MagicMock()
    process.poll.return_value = None
    popen = Mock(return_value=nullcontext(process))
    monkeypatch.setattr(
        driver,
        "subprocess",
        SimpleNamespace(
            run=Mock(return_value=SimpleNamespace(stdout=PROC)), Popen=popen, DEVNULL=-3
        ),
    )

    def inject(now: int) -> None:
        if popen.called and not process.send_signal.called and now % 10_000_000 == 0:
            assert not gc.isenabled()
            lab.card.arrive(0, frames[now // 10_000_000 % len(frames)].frame)

    lab.before_step.append(inject)

    def call(cmd: str, **kwargs: int) -> dict[str, Any]:
        if cmd == "status":
            return {
                "stats": asdict(ex.stats),
                "sessions": [{"username": s.username, "state": s.state.value} for s in ex.sessions],
                "participants": [{"name": user, "orders": n} for user, n in tally.orders.items()],
            }
        assert cmd == "poll"
        start = kwargs.get("frames", 0)
        head = len(lab.captured)
        end = min(head, start + 25)
        return {
            "frames_head": head,
            "frames_next": end,
            "frames_lost": 0,
            "fills_head": 0,
            "capture_errors": 0,
            "capture_truncated": 0,
            "frames": [
                (n, f.time_ns, False, f.frame.hex())
                for n, f in enumerate(lab.captured[start:end], start)
            ],
        }

    client = Mock()
    client.call.side_effect = call
    for module in (capture, driver):
        monkeypatch.setattr(module, "ControlClient", Mock(return_value=client))
    argv = ["--feed", str(src), "--pps", "100", "--pcap", str(dst), "--log", str(log)]
    assert driver.main([*argv, "--short"]) == 0
    assert gc.isenabled()
    preflight.assert_called_once_with(lab.card, feed_udp_port=31002, mirror=True)
    assert "--loop=0" in popen.call_args.args[0] and "--pps=100" in popen.call_args.args[0]
    process.send_signal.assert_called_once()
    lines = log.read_text()
    assert lines.splitlines()[-1] == "SHORT PASS" and "cycles=10" in lines
    assert "boundaries=20 SEQ/IP ID errors=0" in lines
    assert "replay_frames=0" not in lines
    assert lines.count("gaps=0 resends=0 changed=0") == 2
    assert tally.orders == {"CARD01": 30, "CARD02": 0}
    assert len(list(pcap.read(dst))) > 100
    assert not any(lab.nic.flows().state(i).fpga for i in range(2))
    block = T2t(lab.card)
    assert block.killed and block.credit(0) == 0 and not block.outstanding(0)
    assert block.counters()[Reason.COMMITTED] == 10


def test_daemon_rejects_bad_totals_and_closed_session() -> None:
    before: dict[str, Any] = {
        "stats": dict.fromkeys(driver.ERRORS, 3),
        "participants": [{"name": a.username, "orders": 99} for a in ACCOUNTS],
    }
    after = {
        **before,
        "sessions": [{"username": a.username, "state": "open"} for a in ACCOUNTS],
    }
    driver.check_daemon(before, after, 0)
    with pytest.raises(RuntimeError, match="accepted"):
        driver.check_daemon(before, after, 1)
    with pytest.raises(RuntimeError, match="logged in"):
        driver.check_daemon(before, dict(after, sessions=[]), 0)
    for key in driver.ERRORS:
        with pytest.raises(RuntimeError, match=key):
            driver.check_daemon(before, dict(after, stats={**before["stats"], key: 4}), 0)


def test_failure_log_and_invalid_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, log = tmp_path / "src", tmp_path / "log"
    src.touch()
    monkeypatch.setattr(driver, "board", Mock(side_effect=RuntimeError("broken")))
    argv = ["--feed", str(src), "--pps", "100", "--log", str(log)]
    assert driver.main(argv) == 1
    assert log.read_text().endswith("broken\nFAIL\n")
    with pytest.raises(SystemExit):
        driver.main([*argv, "--pcap", str(src)])
    with pytest.raises(SystemExit):
        driver.main([*argv, "--short", "--cycles", "0"])
    with pytest.raises(SystemExit):
        driver.main([*argv, "--cycles", "199"])
    monkeypatch.setattr(driver, "board", Mock())
    assert driver.main([*argv, "--cycles", "200"]) == 0
    assert log.read_text() == "PASS\n"


@pytest.mark.parametrize("error", ["frames_lost", "capture_truncated", "capture_errors"])
def test_capture_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str) -> None:
    start = {"frames_head": 100, "fills_head": 1, "capture_truncated": 0, "capture_errors": 1}
    client = Mock()
    client.call.side_effect = [start, {**start, "frames_lost": 0, error: 2}]
    monkeypatch.setattr(capture, "ControlClient", Mock(return_value=client))
    with (
        pytest.raises(RuntimeError, match="capture"),
        capture.capture("unused", tmp_path / "broken.pcap"),
    ):
        pass
    assert client.call.call_args.kwargs["frames"] == 100


def test_stop_unwinds() -> None:
    with pytest.raises(InterruptedError, match="signal"):
        driver.terminate(15, None)


def test_replay_ends_early(monkeypatch: pytest.MonkeyPatch) -> None:
    process = MagicMock()
    process.poll.return_value = process.returncode = 1
    monkeypatch.setattr(
        driver,
        "subprocess",
        SimpleNamespace(Popen=Mock(return_value=nullcontext(process)), DEVNULL=-3),
    )
    with (
        pytest.raises(RuntimeError, match="ended early"),
        driver.replay(Path("unused"), "fake", "private", 100),
    ):
        pass
    process.send_signal.assert_not_called()
