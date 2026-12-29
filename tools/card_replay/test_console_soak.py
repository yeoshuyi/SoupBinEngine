"""The soak's safety checks on the in-process exchange and card model."""

import shutil
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sw.apps.console.runtime import Config, Runtime
from sw.apps.console.venue import LabVenue
from sw.hal.t2t import ALL_ENTRIES, Reason
from tests.hw import console_soak as soak


def test_arguments(tmp_path: Path) -> None:
    host = soak.parse_args(["--", "--allow-host", "itch"])
    assert (host.mode, host.executor, host.console) == ("hw", "host", ["--allow-host", "itch"])
    default = soak.Soak(host)
    default.verdict()
    assert default.lines[-1].endswith(
        "PASS: the console on the card over PCIe with the host executor"
    )
    model = soak.parse_args(["--mode", "netns", "--executor", "model"])
    assert model.journal.parent == Path("/var/tmp/console_soak")
    assert model.tolerance == model.offset == 0
    for args in ([], ["--offset", "2"], ["--tolerance", "-1"]):
        with pytest.raises(SystemExit):
            soak.parse_args(["--executor", "card", *args])
    measured = soak.parse_args(["--executor", "card", "--tolerance", "1"])
    assert measured.offset is None  # the replay takes the run's median
    card = soak.parse_args(
        [
            "--executor",
            "card",
            "--tolerance",
            "3",
            "--offset",
            "-2",
            "--journal",
            str(tmp_path),
        ]
    )
    assert (card.tolerance, card.offset, card.journal) == (3, -2, tmp_path)
    for invalid in (
        ["--executor", "model"],
        ["--mode", "netns", "--executor", "model", "--offset", "1"],
        ["--mode", "netns", "--executor", "model", "--tolerance", "1"],
        ["--link-pull"],
    ):
        with pytest.raises(SystemExit):
            soak.parse_args(invalid)


def test_phases_and_exact_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = soak.parse_args(["--mode", "netns", "--executor", "model", "--journal", str(tmp_path)])
    rt = Runtime(Config(seed=3))

    def sleep(seconds: float) -> None:
        snap = rt.snapshot()
        end = snap.t_ns + int(seconds * 1e9)
        while snap.t_ns < end:
            next_snap = rt.wait_snapshot(snap.version, timeout=5)
            assert next_snap.version > snap.version
            snap = next_snap

    monkeypatch.setattr(
        soak, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: rt.snapshot().t_ns / 1e9)
    )
    run = soak.Soak(args)
    assert isinstance(rt.venue, LabVenue)
    stack = rt.venue.lab.stack
    send = stack.send_multicast
    dropped = 0
    dropping = False

    def multicast(group: str, dst_port: int, src_port: int, payload: bytes) -> None:
        nonlocal dropped
        if dropping and dst_port == rt.venue.profile.feed_udp_port:
            dropped += 1
        else:
            send(group, dst_port, src_port, payload)

    def nft(script: str) -> str:
        nonlocal dropping
        if script.startswith("create"):
            assert f"udp dport {rt.venue.profile.feed_udp_port}" in script
            dropping = True
        elif script.startswith("delete"):
            dropping = False
        else:
            assert script.startswith("list")
        return f"counter packets {dropped} bytes 100 drop"

    monkeypatch.setattr(stack, "send_multicast", multicast)
    monkeypatch.setattr(soak, "nft", nft)
    monkeypatch.setattr(soak, "KILL_HOLD_S", 1.0)
    rt.start(speed=4)
    try:
        run.start_recording(rt)
        sleep(1)
        run.watchdog_check(rt)
        assert not rt.snapshot().watchdog_expired
        assert [(e.reason, e.entry) for e in rt.controller.events if e.entry == ALL_ENTRIES] == [
            (Reason.WATCHDOG, ALL_ENTRIES)
        ]
        for _ in range(100):
            if rt.counters[Reason.COMMITTED] > run.recovered_at:
                break
            sleep(0.1)
        assert rt.counters[Reason.COMMITTED] > run.recovered_at
        run.kill_check(rt)
        assert rt.snapshot().killed and rt.counters[Reason.KILL] > 0
        held = rt.counters[Reason.COMMITTED]
        run.gap_check(rt)
        assert dropped > 0 and not dropping
        assert rt.counters[Reason.MOLD_GAP] == 1
        run.unkill_check(rt)
        assert rt.counters[Reason.COMMITTED] == held
        assert not rt.controller.t2t.killed
        run.end_recording(rt)
        rt.stop()
        # The lab delivers fills directly. Only the daemon reports a poll cursor overrun.
        stats = rt.venue.stats()
        monkeypatch.setattr(rt.venue, "stats", lambda: {**stats, "fills_lost": 0})
        run.final_checks(rt, 1, set(), [rt.capture.total])
        run.compare()
        assert run.failed == 0
        assert any("replay agrees" in line for line in run.lines)
        assert any("not applicable" in line for line in run.lines)
        rt.controller.events.append(rt.controller.events[-1])
        run.check_disarms(rt)
        assert run.failed == 1
        (tmp_path / "end.bin").write_bytes(b"")
        run.compare()
        assert run.failed == 2 and "replay FAIL" in run.lines[-1]
    finally:
        rt.close()


@pytest.mark.parametrize(
    "argv",
    [["--mode", "netns", "--executor", "model"], ["--executor", "card", "--tolerance", "2"]],
)
def test_short_run_fails_watchdog(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    run = soak.Soak(soak.parse_args([*argv, "--seconds", "0"]))
    rt = Mock()
    rt.venue.nic.version = 1
    rt.snapshot.return_value.errors = ()
    rt.snapshot.return_value.killed = True
    monkeypatch.setattr(soak, "SAMPLE_S", 0)
    for phase in (
        "start_recording",
        "kill_check",
        "book_checks",
        "gap_check",
        "unkill_check",
        "end_recording",
        "final_checks",
    ):
        monkeypatch.setattr(run, phase, Mock())
    run._soak(rt)
    assert run.failed == 1
    assert any("FAIL  WATCHDOG" in line for line in run.lines)


def test_drop_cleanup_and_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []

    def broken(script: str) -> str:
        commands.append(script)
        if script.startswith("list"):
            raise RuntimeError("failed to read counter")
        return ""

    monkeypatch.setattr(soak, "nft", broken)
    with pytest.raises(RuntimeError, match="counter"):
        soak.drop_feed(9000)
    assert commands[-1].startswith("delete table")

    def missing(script: str) -> str:
        raise FileNotFoundError("nft absent")

    monkeypatch.setattr(soak, "nft", missing)
    run = soak.Soak(soak.parse_args(["--mode", "netns", "--executor", "model"]))
    rt = Runtime()
    try:
        run.gap_check(rt)
        assert run.failed == 1 and "FAIL  feed gap: skipped: nft absent" in run.lines[-1]
    finally:
        rt.close()


def test_sigterm_cleans_up_drop_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    previous = signal.getsignal(signal.SIGTERM)
    commands = []

    def nft(script: str) -> str:
        commands.append(script)
        if script.startswith("list"):
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler) and handler is not previous
            handler(signal.SIGTERM, None)
        return ""

    monkeypatch.setattr(soak, "nft", nft)
    monkeypatch.setattr(soak.Soak, "run", lambda self: soak.drop_feed(9000))
    with pytest.raises(SystemExit) as exc:
        soak.main([])
    assert exc.value.code == 128 + signal.SIGTERM
    assert commands[-1].startswith("delete table")
    assert signal.getsignal(signal.SIGTERM) is previous


def test_netns_selects_both_partner_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []

    def output(command: list[str], **kwargs: object) -> str:
        commands.append(command)
        return "rx_crc_errors: 0"

    def run(self: soak.Soak) -> int:
        soak.nft("list tables")
        return soak.crc_errors()

    monkeypatch.setattr(soak, "EXCH", soak.EXCH.copy())
    monkeypatch.setattr(Path, "exists", lambda path: path == Path("/run/netns/exch2"))
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(subprocess, "check_output", output)
    monkeypatch.setattr(soak.Soak, "run", run)
    assert soak.main(["--netns", "exch2"]) == 0
    prefix = ["ip", "netns", "exec", "exch2"]
    assert commands == [[*prefix, "nft", "-f", "-"], [*prefix, "ethtool", "-S", "ens16f0"]]


def test_partner_crc_errors_and_link_pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    counts = iter([17, 20])

    def ethtool(command: list[str], **kwargs: object) -> str:
        assert command == [*soak.EXCH, "ethtool", "-S", "ens16f0"]
        return f"     rx_errors: 30\n     rx_crc_errors: {next(counts)}\n"

    monkeypatch.setattr(subprocess, "check_output", ethtool)
    args = soak.parse_args(
        [
            "--executor",
            "card",
            "--tolerance",
            "3",
            "--offset",
            "-2",
            "--journal",
            str(tmp_path),
            "--link-pull",
        ]
    )
    run = soak.Soak(args)
    rt = Runtime()
    card = rt.venue.card
    assert card is not None

    def pull(prompt: str) -> str:
        card.set_lock(0, prompt.startswith("Reconnect"))
        return ""

    monkeypatch.setattr("builtins.input", pull)
    rt.start()
    try:
        rt.counters[Reason.POISON_RULE] = 5
        run.start_recording(rt)
        rt.counters[Reason.POISON_RULE] += 1
        rt.counters[Reason.POISON_FCS] += 2
        rt.counters[Reason.POISON_RATE] += 1
        run.end_recording(rt)
        assert "rx_crc_errors delta 3" in run.lines[-1]
        run.link_check(rt)
        run.check_disarms(rt)
        assert run.failed == 0
    finally:
        rt.close()
