"""The replay tool: pacing, the tcpreplay command line, the raw sender's timing, the command line
interface, and (with `SOUPBIN_NETNS=1`) a byte-exact replay across a veth pair from a namespace."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from sw.pktio import pcap
from tools.mock_titan.netns import NETNS, SCRIPT, SKIP_REASON, link_exists, sudo
from tools.pcap_replay import __main__ as cli
from tools.pcap_replay import replay
from tools.pcap_replay.replay import Pace, looped, schedule, send_paced, tcpreplay_command
from tools.synth_titan_feed.feed import Config, build, records

T0 = 1_000_000_000_000


def recs(*times: int) -> list[pcap.Record]:
    return [pcap.Record(T0 + t, bytes([i % 256]) * 60) for i, t in enumerate(times)]


def test_the_schedule_keeps_the_capture_spacing_divided_by_the_multiplier() -> None:
    times = [T0, T0 + 1000, T0 + 5000]
    assert schedule(times, Pace()) == [0.0, 1e-6, 5e-6]
    assert schedule(times, Pace(multiplier=2.0)) == [0.0, 0.5e-6, 2.5e-6]
    assert schedule(times, Pace(topspeed=True)) == [0.0, 0.0, 0.0]
    assert schedule(times, Pace(pps=1000)) == [0.0, 0.001, 0.002]
    assert schedule([], Pace()) == []


def test_a_frame_stamped_before_the_first_is_due_at_once() -> None:
    assert schedule([T0 + 10, T0], Pace()) == [0.0, 0.0]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"multiplier": 0.0},
        {"pps": -1.0},
        {"topspeed": True, "pps": 10.0},
        {"topspeed": True, "multiplier": 2.0},
        {"pps": 10.0, "multiplier": 2.0},
    ],
)
def test_a_pace_takes_one_rate(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        Pace(**kwargs)  # type: ignore[arg-type]


def test_each_loop_starts_one_mean_gap_after_the_last_ended() -> None:
    got = [r.time_ns - T0 for r in looped(recs(0, 10, 20), 2)]
    assert got == [0, 10, 20, 30, 40, 50]
    assert [r.frame for r in looped(recs(0, 10), 3)] == [b"\0" * 60, b"\1" * 60] * 3
    assert [r.time_ns - T0 for r in looped(recs(7), 2)] == [7, 7]
    with pytest.raises(ValueError):
        list(looped(recs(0), 0))


def test_the_tcpreplay_command_runs_in_the_namespace() -> None:
    f = Path("/data/feed.pcap")
    assert tcpreplay_command(f, "ens16f0", Pace()) == [
        "sudo", "-n", "ip", "netns", "exec", "exch",
        "tcpreplay", "--intf1=ens16f0", "/data/feed.pcap",
    ]  # fmt: skip
    assert tcpreplay_command(f, "eth1", Pace(topspeed=True), netns=None) == [
        "tcpreplay", "--intf1=eth1", "--topspeed", "/data/feed.pcap",
    ]  # fmt: skip
    assert "--pps=2500" in tcpreplay_command(f, "x", Pace(pps=2500), netns=None)
    cmd = tcpreplay_command(f, "x", Pace(multiplier=0.5), loops=3, netns=None)
    assert cmd[2:4] == ["--multiplier=0.5", "--loop=3"]


class FakeClock:
    """Time that moves 1 us per read and jumps on a sleep, which oversleeps by 50 us."""

    def __init__(self) -> None:
        self.t = 100.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        self.t += 1e-6
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s + 50e-6


class Recorder:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.sent: list[tuple[float, bytes]] = []

    def send(self, frame: bytes, /) -> int:
        self.sent.append((self.clock.t, frame))
        return len(frame)


def test_the_raw_sender_sends_no_frame_early_and_in_order() -> None:
    clock = FakeClock()
    out = Recorder(clock)
    rs = recs(0, 3_000_000, 3_010_000, 10_000_000)  # 0, 3 ms, 3.01 ms, 10 ms
    report = send_paced(rs, out, Pace(), clock.now, clock.sleep)
    start = out.sent[0][0]
    due = schedule([r.time_ns for r in rs], Pace())
    assert [f for _, f in out.sent] == [r.frame for r in rs]
    for (at, _), d in zip(out.sent, due, strict=True):
        assert d <= at - start + 2e-6 < d + 0.001, (at - start, d)
    assert len(clock.sleeps) == 2, "no sleep for a wait shorter than the slack"
    assert (report.frames, report.octets, report.late) == (4, 240, 0)


def test_a_frame_sent_past_the_slack_is_counted_late() -> None:
    clock = FakeClock()

    class Slow(Recorder):
        def send(self, frame: bytes, /) -> int:
            self.clock.t += 0.005
            return super().send(frame)

    report = send_paced(recs(0, 1000, 2000), Slow(clock), Pace(), clock.now, clock.sleep)
    assert report.late == 2


def test_nothing_is_late_at_top_speed() -> None:
    clock = FakeClock()
    report = send_paced(recs(*range(0, 3000, 1)), Recorder(clock), Pace(topspeed=True),
                        clock.now, clock.sleep)  # fmt: skip
    assert (report.frames, report.late) == (3000, 0)


def test_a_short_send_is_an_error() -> None:
    class Short:
        def send(self, frame: bytes, /) -> int:
            return len(frame) - 1

    with pytest.raises(OSError):
        send_paced(recs(0), Short(), Pace(topspeed=True))


def test_the_report_line() -> None:
    line = replay.Report(10, 1_250_000, 1.0, 1).line()
    assert line == "pcap_replay: 10 frames, 1250000 bytes in 1.000 s (10.0 Mb/s), 1 late"


def test_auto_picks_tcpreplay_when_installed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "have_tcpreplay", lambda: True)
    assert cli.main(["f.pcap", "--topspeed", "--dry-run"]) == 0
    assert capsys.readouterr().out.split() == [
        "sudo", "-n", "ip", "netns", "exec", "exch",
        "tcpreplay", "--intf1=ens16f0", "--topspeed", "f.pcap",
    ]  # fmt: skip


def test_auto_falls_back_to_the_raw_sender_run_in_the_namespace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "have_tcpreplay", lambda: False)
    assert cli.main(["f.pcap", "--pps", "100", "--loop", "2", "--netns", "lab", "--dry-run"]) == 0
    words = capsys.readouterr().out.split()
    assert words[:6] == ["sudo", "-n", "ip", "netns", "exec", "lab"]
    i = words.index("tools.pcap_replay")
    assert words[i + 1] == str(Path("f.pcap").resolve())
    assert words[i + 2 :] == [
        "--iface", "ens16f0", "--netns", "--backend", "raw", "--pps", "100", "--loop", "2",
    ]  # fmt: skip


def test_the_raw_command_passes_an_empty_namespace_as_one_argument() -> None:
    args = cli.parser().parse_args(["f.pcap", "--netns", "lab", "--multiplier", "4"])
    cmd = cli.raw_command(args)
    assert cmd[cmd.index("--netns") + 1] == ""
    assert cmd[cmd.index("--multiplier") + 1] == "4"
    assert cli.parser().parse_args(cmd[cmd.index("tools.pcap_replay") + 1 :]).netns == ""


def test_a_missing_tcpreplay_is_a_clear_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(*_: object, **__: object) -> None:
        raise FileNotFoundError("tcpreplay")

    monkeypatch.setattr("subprocess.run", missing)
    assert cli.main(["f.pcap", "--backend", "tcpreplay", "--netns", ""]) == 127
    assert "tcpreplay is not installed" in capsys.readouterr().err


def test_the_rates_are_exclusive() -> None:
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["f.pcap", "--topspeed", "--pps", "10"])


# ---------------------------------------------------------------------- in a namespace


def _until(done: Callable[[], bool], what: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not done():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


@pytest.mark.skipif(not NETNS, reason=SKIP_REASON)
@pytest.mark.parametrize("backend", ["raw", "tcpreplay"])
def test_a_replay_from_the_namespace_arrives_byte_exact(tmp_path: Path, backend: str) -> None:
    if backend == "tcpreplay" and not replay.have_tcpreplay():
        pytest.skip("tcpreplay is not installed")
    config = Config(seed=41, events=300)
    rs = list(records(build(config), config))
    src = tmp_path / "feed.pcap"
    pcap.write(src, rs)
    tag = f"{os.getpid() % 100000}"
    ns, ex_end, card_end = f"exch-r{tag}", f"srx{tag}", f"src{tag}"
    got_path = tmp_path / "got.pcap"
    dump: subprocess.Popen[str] | None = None
    sudo("ip", "link", "add", ex_end, "type", "veth", "peer", "name", card_end)
    try:
        sudo("ip", "link", "set", card_end, "up")
        sudo(SCRIPT, "up", ex_end, "--ns", ns, "--addr", "10.99.9.1/24")
        dump = subprocess.Popen(
            ["sudo", "-n", "tcpdump", "-Z", "root", "-i", card_end, "-U", "-c", str(len(rs)), "-w",
             str(got_path), f"udp dst port {config.port}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )  # fmt: skip
        assert dump.stderr is not None
        assert "listening on" in dump.stderr.readline()
        out = subprocess.run(
            [sys.executable, "-m", "tools.pcap_replay", str(src), "--iface", ex_end,
             "--netns", ns, "--backend", backend, "--multiplier", "20"],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        assert out.returncode == 0, out.stdout + out.stderr
        assert dump.wait(10) == 0
        dump = None
        if backend == "raw":
            assert out.stdout.startswith(f"pcap_replay: {len(rs)} frames"), out.stdout
        got = [r.frame for r in pcap.read(got_path)]
        assert got == [r.frame for r in rs]
    finally:
        if dump is not None:
            dump.terminate()
            dump.wait(5)
        sudo(SCRIPT, "down", "--ns", ns, check=False)
        sudo("ip", "link", "del", card_end, check=False)
    _until(lambda: not link_exists(card_end), "the pair to go")
