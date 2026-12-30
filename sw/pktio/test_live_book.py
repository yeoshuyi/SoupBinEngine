"""Exercise both ports of the replay driver (file input and a simulated wire)."""

import os
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic, RxFrame
from sw.pktio import pcap
from sw.pktio.feed_check import PcapBook
from tests.hw import bench_live_book, live_book
from tools.synth_titan_feed.feed import Config, build, records


@pytest.fixture
def path(tmp_path: Path) -> Path:
    config = Config(events=2000, duplicates=3, reorders=3, port=31002)
    path = tmp_path / "short.pcap"
    pcap.write(path, records(build(config), config))
    return path


@pytest.mark.parametrize("overflow", [False, True])
def test_mock(path: Path, overflow: bool) -> None:
    log = path.with_suffix(".log")
    args = ["--pcap", str(path), "--mock", "--log", str(log)]
    if overflow:
        args.append("--force-overflow")
    with (
        patch("tests.hw.board.tx_packets", side_effect=AssertionError),
        patch("tests.hw.live_book.XdmaBus.open", side_effect=AssertionError),
    ):
        assert live_book.main(args) == int(overflow)
    text = log.read_text()
    assert text.splitlines()[-1] == ("FAIL" if overflow else "MOCK PASS")
    assert "rx_drops=1" in text if overflow else "checkpoints=10" in text
    assert "CARD02" in text


def test_sweep(path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert live_book.main(["--pcap", str(path), "--mock", "--sweep", "1000,2000,top"]) == 0
    text = capsys.readouterr().out
    assert text.splitlines()[-1] == "SWEEP DONE"
    assert "R_max=top" in text and "reader_cpu" in text and "sender" in text


def test_bench(path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bench_live_book.main(["--pcap", str(path), "--profile"])
    text = capsys.readouterr().out
    assert "before:" in text and "after:" in text and text.count("frames/s") == 2


def test_worker_reuses_reference(path: Path) -> None:
    ref = PcapBook(path, "239.1.1.1", 31002)
    with closing(live_book.BookWorker(ref)) as worker:
        for data in ref.frames[:-1]:
            worker.push(RxFrame(data, 0, False, 0))
        assert worker.finish().errors
        for data in ref.frames:
            worker.push(RxFrame(data, 0, False, 0))
        result = worker.finish()
        assert not result.errors and result.messages == ref.messages
        assert result.checkpoints == 10 and result.digest == ref.digest


def test_send(path: Path) -> None:
    from unittest.mock import Mock

    poll = Mock()
    with patch("tests.hw.live_book.subprocess.Popen") as start:
        proc = start.return_value.__enter__.return_value
        proc.returncode = 0
        proc.poll.side_effect = [None, 0, 0]
        assert live_book.send(path, "1200", 42, poll) == ""
        poll.assert_called_once()
        command = start.call_args.args[0]
        prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
        assert command[: len(prefix) + 4] == [*prefix, "ip", "netns", "exec", "exch"]
        assert "tools.pcap_replay" in command and command[-2:] == ["--pps", "1200"]
        proc.poll.side_effect = [1, 1]
        proc.returncode = 1
        with pytest.raises(RuntimeError, match="replay exited"):
            live_book.send(path, "top", 42, poll)


def test_accounting() -> None:
    delta = dict(tx_packets=102, rx_frames=102, rx_oversize=0, rx_fcs_errors=0, rx_drops=0)
    assert live_book.accounting_errors(delta, 100, 100) == []
    assert live_book.accounting_errors(delta, 100, None) == []
    # Other traffic drained around the snapshots doesn't matter; the feed count does.
    assert live_book.accounting_errors(delta, 100, 99) == ["host saw 99 feed frames of 100"]
    assert live_book.accounting_errors({**delta, "rx_frames": 101}, 100, 100)
    assert live_book.accounting_errors({**delta, "tx_packets": 99, "rx_frames": 99}, 100, None)
    for key in live_book.ACCOUNTED:
        assert live_book.accounting_errors({**delta, key: 1}, 100, 100) == [f"{key} rose by 1"]


def test_sender_only_and_bad_rates(path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--pcap", str(path), "--mock"]
    assert live_book.main([*args, "--sender-only"]) == 0
    text = capsys.readouterr().out
    assert "CARD02" not in text and text.splitlines()[-1] == "SENDER DONE"
    for sweep in ("0", "top,1", "2000,1000", "1000,1000", "none"):
        with pytest.raises(SystemExit):
            live_book.main([*args, "--sweep", sweep])


def test_sweep_drops(path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = live_book.replay

    def replay(
        source: Path,
        ref: PcapBook,
        rate: str,
        reader: live_book.Reader,
        overflow: bool,
        log: Callable[[str], None],
    ) -> tuple[dict[str, int], float]:
        return original(source, ref, rate, reader, reader.worker is not None and rate == "top", log)

    with patch.object(live_book, "replay", replay):
        assert live_book.main(["--pcap", str(path), "--mock", "--sweep", "1000,top"]) == 0
    assert "R_max=1000 next_step_drops=1" in capsys.readouterr().out


def test_missing_session(path: Path) -> None:
    with patch.object(live_book.Reader, "listed", return_value=False):
        assert live_book.main(["--pcap", str(path), "--mock"]) == 1


def test_settle() -> None:
    reader = live_book.Reader(Nic(MockNic()), None, None)
    now = 0.0

    def poll() -> None:
        nonlocal now
        now += 0.25
        if now <= 0.5 or now > 1:
            reader.other += 1

    with patch.object(reader.session, "now", lambda: now), patch.object(reader, "poll", poll):
        reader.settle(quiet=0.5, limit=2)
        assert now == 1
        with pytest.raises(RuntimeError, match="still receiving after 2 s"):
            reader.settle(quiet=0.5, limit=2)
        assert now == 3


def test_dead_worker(path: Path) -> None:
    ref = PcapBook(path, "239.1.1.1", 31002)
    with closing(live_book.BookWorker(ref)) as worker:
        worker.process.terminate()
        worker.process.join(timeout=5)
        message = rf"is_alive\(\)=False exitcode={worker.process.exitcode}"
        with pytest.raises(RuntimeError, match=message):
            worker.push(RxFrame(ref.frames[0], 0, False, 0))
        with pytest.raises(RuntimeError, match=message):
            worker.finish()


def test_worker_traceback(path: Path) -> None:
    ref = PcapBook(path, "239.1.1.1", 31002)
    ref.frames[0] = b""  # an exact match that fails to decode in the child
    with closing(live_book.BookWorker(ref)) as worker:
        worker.push(RxFrame(b"", 0, False, 0))
        with pytest.raises(RuntimeError, match="exitcode=1") as exc:
            worker.finish()
        assert "Traceback" in str(exc.value) and "MoldError" in str(exc.value)


def test_board_needs_explicit_rate_and_full_capture(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--pcap", str(path)]
    with patch("tests.hw.live_book.XdmaBus.open", side_effect=AssertionError) as opened:
        with pytest.raises(SystemExit):
            live_book.main(args)
        assert live_book.main([*args, "--pps", "top"]) == 1
        opened.assert_not_called()
    text = capsys.readouterr().out
    assert "1,000,000 delivered messages" in text and text.splitlines()[-1] == "FAIL"
