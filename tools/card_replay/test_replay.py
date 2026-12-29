"""Faults injected into recordings made with the card model."""

from dataclasses import replace
from pathlib import Path

import pytest

from sw.apps.t2tlog import log
from sw.flow.packet import RST
from sw.hal.mock_t2t import FeedMessage
from sw.hal.t2t import ALL_ENTRIES, LogRecord, Reason, T2t
from sw.hal.test_mock_t2t import Card, add
from sw.hal.test_mock_t2t_risk import inbound
from tools.card_replay.__main__ import main
from tools.card_replay.journal import (
    COUNTS,
    WRITE,
    WRITES,
    Journal,
    read_counts,
    read_writes,
)
from tools.card_replay.replay import Mismatch, replay


class Capture:
    def __init__(self, path: Path, credits: int = 2) -> None:
        self.card = Card(credits=credits)
        self.tap = Journal(path)
        self.control = T2t(self.tap.start(self.card.model))

    def finish(self) -> list[LogRecord]:
        self.tap.on_frames(self.card.nic.receive(0))
        rows = self.card.t2t.read_log()
        self.tap.on_records(rows)
        self.tap.stop(self.card.model)
        return rows


def recorded(path: Path) -> LogRecord:
    capture = Capture(path)
    capture.card.feed(add())
    (row,) = capture.finish()
    return row


def change_records(path: Path, *rows: LogRecord) -> None:
    file = path / "records.bin"
    body = b"".join(log.RECORD.pack(*row.words()) for row in rows)
    file.write_bytes(file.read_bytes()[: log.HEADER.size] + body)


def test_first_difference_and_missing_record(tmp_path: Path) -> None:
    row = recorded(tmp_path)
    change_records(tmp_path, replace(row, price=101, quantity=7))
    with pytest.raises(Mismatch, match=r"record 1 .*price.*101.*100"):
        replay(tmp_path)
    change_records(tmp_path)
    with pytest.raises(Mismatch, match="missing"):
        replay(tmp_path)


@pytest.mark.parametrize("reason", [Reason.LOG_DROP, Reason.FIRED, Reason.KILL])
def test_counters_checked_independently(tmp_path: Path, reason: Reason) -> None:
    recorded(tmp_path)
    file = tmp_path / "end.bin"
    counts = read_counts(file)
    counts[reason] += 1
    file.write_bytes(COUNTS + b"".join(n.to_bytes(4, "little") for n in counts))
    with pytest.raises(Mismatch, match=reason.name):
        replay(tmp_path)


def widen(path: Path, before: int, after: int) -> None:
    file = path / "writes.bin"
    (w,) = read_writes(file)
    file.write_bytes(WRITES + WRITE.pack(w.time_ns, w.address, w.value, True, before, after))


def test_credit_straddles_a_trigger(tmp_path: Path) -> None:
    capture = Capture(tmp_path, credits=0)
    capture.card.feed(add())
    capture.control.set_credit(0, 2)
    capture.card.feed(add())
    assert [r.reason for r in capture.finish()] == [Reason.NO_CREDIT, Reason.COMMITTED]
    widen(tmp_path, 0, 2)
    result = replay(tmp_path)
    assert result.straddles == 1 and result.matched == 2
    widen(tmp_path, 0, 8)
    with pytest.raises(Mismatch, match="9 candidates"):
        replay(tmp_path)


def test_timing_tolerance_and_sequence_space(tmp_path: Path) -> None:
    row = recorded(tmp_path)
    change_records(tmp_path, replace(row, tcp_seq=42, order_end=row.order_end + 2))
    with pytest.raises(Mismatch, match="order_end"):
        replay(tmp_path, tolerance=1)
    result = replay(tmp_path, tolerance=2)
    assert any("order_end" in line and "2/2/2/2" in line for line in result.lines())


def test_deadline_replayed_with_measured_delay(tmp_path: Path) -> None:
    capture = Capture(tmp_path)
    block = capture.card.model.t2t
    assert block is not None
    block.extra_delay = lambda at, deciding: 2
    capture.card.feed(add(), pad=112)
    block.extra_delay = None
    capture.card.feed(add())
    assert [r.reason for r in capture.finish()] == [Reason.COMMITTED] * 2
    with pytest.raises(Mismatch):
        replay(tmp_path, tolerance=1)
    result = replay(tmp_path, tolerance=2)
    assert result.matched == 2 and len(result.boundaries) == 1
    assert "DEADLINE" in result.boundaries[0]


def test_watchdog_dates_the_last_kick(tmp_path: Path) -> None:
    capture = Capture(tmp_path)
    capture.card.feed(add())
    capture.control.regs.write("hb_timeout", 5000)
    capture.card.model.cycles += 100
    capture.control.kick()
    capture.card.feed(add(), idle=1000)
    capture.card.feed(add(), idle=6000)
    rows = capture.finish()
    assert rows[2].reason == Reason.WATCHDOG and rows[2].entry == ALL_ENTRIES
    assert replay(tmp_path).matched == len(rows)
    rows[2] = replace(rows[2], sof=rows[2].sof + 2000)
    change_records(tmp_path, *rows)
    with pytest.raises(Mismatch, match="WATCHDOG"):
        replay(tmp_path)


def test_busy_replays_pending_order_on_its_own_copy(tmp_path: Path) -> None:
    capture = Capture(tmp_path, credits=3)
    block = capture.card.model.t2t
    assert block is not None
    capture.card.feed(add(), settle=0)
    capture.card.model.cycles = block.busy_until - 13
    block.extra_delay = lambda at, deciding: 1
    capture.card.feed(add(), idle=0)
    assert [r.reason for r in capture.finish()] == [Reason.COMMITTED] * 2
    report = replay(tmp_path, tolerance=1)
    assert len(report.boundaries) == 1 and "BUSY" in report.boundaries[0]


def test_gearbox_shift_must_explain_deadline_and_credit(tmp_path: Path) -> None:
    capture = Capture(tmp_path)
    capture.card.feed(add(), pad=104)
    (row,) = capture.finish()
    assert row.reason == Reason.DEADLINE
    changed = replace(row, reason=Reason.COMMITTED, credit=row.credit - 1)
    with pytest.raises(Mismatch, match="reason"):
        change_records(tmp_path, changed)
        replay(tmp_path, tolerance=1)
    change_records(tmp_path, replace(changed, order_end=changed.order_end + 1))
    file = tmp_path / "end.bin"
    counts = read_counts(file)
    counts[Reason.DEADLINE] -= 1
    counts[Reason.COMMITTED] += 1
    counts[Reason.FIRED] += 1
    file.write_bytes(COUNTS + b"".join(n.to_bytes(4, "little") for n in counts))
    assert "resync" in replay(tmp_path, tolerance=1).boundaries[0]
    change_records(tmp_path, replace(changed, order_end=changed.order_end + 1, credit=7))
    with pytest.raises(Mismatch, match="credit"):
        replay(tmp_path, tolerance=1)


def test_straddle_inside_a_packet(tmp_path: Path) -> None:
    capture = Capture(tmp_path, credits=0)
    block = capture.card.model.t2t
    assert block is not None

    def refill(message: FeedMessage) -> None:
        if message.seq == 1:
            capture.control.set_credit(0, 2)

    block.after_message = refill
    capture.card.feed(add(), add())
    assert [r.reason for r in capture.finish()] == [Reason.NO_CREDIT, Reason.COMMITTED]
    widen(tmp_path, 0, 3)
    report = replay(tmp_path)
    assert report.matched == 2 and report.straddles == 1


def test_host_fire_session_disarm_and_gap(tmp_path: Path) -> None:
    capture = Capture(tmp_path, credits=4)
    capture.card.feed(add())
    capture.control.fire(0)
    capture.card.model.cycles += 300
    capture.card.model.arrive(0, inbound(RST))
    capture.card.feed(add(), sequence=9)
    rows = capture.finish()
    assert [r.reason for r in rows] == [
        Reason.COMMITTED,
        Reason.COMMITTED,
        Reason.DISARM_SESSION,
        Reason.MOLD_GAP,
        Reason.NO_CREDIT,
    ]
    assert replay(tmp_path).matched == 5


def test_terminal_watchdog_without_another_frame(tmp_path: Path) -> None:
    capture = Capture(tmp_path)
    capture.card.feed(add())
    capture.control.regs.write("hb_timeout", 500)
    capture.control.kick()
    capture.card.model.cycles += 1000
    assert capture.finish()[-1].reason == Reason.WATCHDOG
    assert replay(tmp_path).matched == 2


def test_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.argv", ["card_replay", str(tmp_path)])
    recorded(tmp_path)
    assert main() == 0
    assert capsys.readouterr().out.endswith("replay PASS\n")
    change_records(tmp_path)
    assert main() == 1
    assert "replay FAIL" in capsys.readouterr().out


def test_measured_offset_keeps_an_exact_zero_sample(tmp_path: Path) -> None:
    capture = Capture(tmp_path, credits=4)
    capture.card.feed(add())
    capture.card.feed(add())
    capture.card.feed(add(obid=62))
    capture.card.feed(add())
    rows = capture.finish()
    shifted = [
        replace(row, sof=row.sof + delta) for row, delta in zip(rows, [0, 3, 4], strict=True)
    ]
    change_records(tmp_path, *shifted)
    report = replay(tmp_path)
    assert report.matched == report.samples == 3 and report.offset == 3


def test_straddle_requires_a_matching_window(tmp_path: Path) -> None:
    capture = Capture(tmp_path)
    capture.control.set_credit(0, 1)
    capture.card.feed(add())
    (row,) = capture.finish()
    widen(tmp_path, 0, 2)
    change_records(tmp_path, replace(row, credit=8))
    with pytest.raises(Mismatch, match=r"straddle .*no match.*credit"):
        replay(tmp_path)


def test_bracketed_host_fire_after_tcp(tmp_path: Path) -> None:
    capture = Capture(tmp_path)
    capture.card.feed(add())
    capture.card.model.arrive(0, inbound(0x10))
    capture.card.model.cycles += 100
    capture.control.fire(0)
    capture.card.feed(add())
    rows = capture.finish()
    assert replay(tmp_path).matched == len(rows)


def test_busy_follows_the_previous_orders_measured_end(tmp_path: Path) -> None:
    capture = Capture(tmp_path, credits=3)
    block = capture.card.model.t2t
    assert block is not None
    capture.card.feed(add(), settle=0)
    capture.card.model.cycles = block.busy_until - 13
    block.busy_until -= 1
    capture.card.feed(add(), idle=0)
    first, second = capture.finish()
    assert first.reason == second.reason == Reason.COMMITTED
    change_records(tmp_path, replace(first, order_end=first.order_end - 1), second)
    report = replay(tmp_path, tolerance=1)
    assert len(report.boundaries) == 1 and "resync" in report.boundaries[0]


def test_duplicate_has_its_own_sof(tmp_path: Path) -> None:
    capture = Capture(tmp_path)
    capture.card.feed(add())
    capture.card.feed(add(), sequence=1)
    first, duplicate = capture.finish()
    assert duplicate.reason == Reason.MOLD_DUPLICATE
    change_records(tmp_path, first, replace(duplicate, sof=duplicate.sof + 1))
    assert replay(tmp_path).matched == 2
