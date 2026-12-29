"""Binary captures, ring consumption and the command-line converters."""

import csv
import signal
import struct
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sw.hal.mock_nic import MockNic
from sw.hal.t2t import LogRecord, Reason, T2t

from . import log
from .__main__ import main, stopper

HEADER = b"T2TLOG\0\0\x01\0\x40\0\x80\0\0\0"
ORDER = LogRecord(
    Reason.COMMITTED,
    3,
    2,
    True,
    ord("A"),
    0xFEDCBA98,
    2**63 + 5,
    2**60 + 1,
    13,
    28,
    19,
    -1234,
    2**64 - 1,
    0x87654321,
    7,
)
POISON = replace(ORDER, reason=Reason.POISON_FCS, msg_type=ord("C"), confirmed=False)
DISARM = replace(ORDER, reason=Reason.DISARM_LINK, msg_type=0, confirmed=False)


def test_capture_matches_card_words(tmp_path: Path) -> None:
    bus = MockNic(flows=4, t2t=True)
    assert bus.t2t
    bus.t2t._log(ORDER)
    path = tmp_path / "orders.bin"
    log.drain(T2t(bus), path, count=1)
    assert path.read_bytes() == HEADER + struct.pack("<16I", *ORDER.words())
    assert list(log.records(path)) == [ORDER]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (HEADER[:12], "truncated header"),
        (b"badmagic" + HEADER[8:], "magic"),
        (HEADER[:8] + b"\x02" + HEADER[9:], "version"),
        (HEADER[:10] + b"\x20" + HEADER[11:], "record size"),
        (HEADER + bytes(64 + 63), "truncated record"),
    ],
)
def test_invalid_capture(tmp_path: Path, data: bytes, message: str) -> None:
    path = tmp_path / "orders.bin"
    path.write_bytes(data)
    with pytest.raises(ValueError, match=message):
        list(log.records(path))


def test_wrap_drops_and_partial_drain(tmp_path: Path) -> None:
    bus = MockNic(flows=4, t2t=True)
    model = bus.t2t
    assert model
    card = T2t(bus)
    size = card.log_records
    for _ in range(size - 2):
        model._log(ORDER)
    card.read_log()
    expected = [replace(ORDER, sequence=i) for i in range(size)]
    for record in expected:
        model._log(record)
    model._log(POISON)
    path = tmp_path / "orders.bin"
    assert log.drain(card, path, count=5) == log.Stats(5, 1, 1)
    assert list(log.records(path)) == expected[:5]
    assert card.regs.read("log_tail") == size + 3
    log.drain(card, path, count=size - 5)
    assert list(log.records(path)) == expected
    assert card.read_log() == []


def test_bad_append_leaves_ring_intact(tmp_path: Path) -> None:
    bus = MockNic(flows=4, t2t=True)
    assert bus.t2t
    bus.t2t._log(ORDER)
    card = T2t(bus)
    path = tmp_path / "bad.bin"
    path.write_bytes(HEADER + b"short")
    with pytest.raises(ValueError, match="truncated record"):
        log.drain(card, path, count=1)
    path.write_bytes(HEADER[:-1] + b"\x01")
    with pytest.raises(ValueError, match="ring"):
        log.drain(card, path, count=1)
    assert card.read_log() == [ORDER]


def test_cli_capture_and_convert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = MockNic(flows=4, t2t=True)
    assert bus.t2t
    for record in (ORDER, POISON, DISARM):
        bus.t2t._log(record)
    monkeypatch.setattr("sw.apps.t2tlog.__main__.MockNic", lambda **kw: bus)
    path, table, parquet = (str(tmp_path / f"orders.{ext}") for ext in ("bin", "csv", "parquet"))
    assert main(["drain", path, "--mock", "--count", "3", "--duration", "1"]) == 0
    assert "written=3" in capsys.readouterr().out
    assert main(["convert", path, "--csv", table, "--parquet", parquet]) == 0
    expected = [
        {**asdict(r), "reason": r.reason.name, "msg_type": m}
        for r, m in ((ORDER, "A"), (POISON, "C"), (DISARM, ""))
    ]
    with Path(table).open(newline="") as f:
        assert list(csv.DictReader(f)) == [{k: str(v) for k, v in row.items()} for row in expected]
    result = pq.ParquetFile(parquet).read()
    assert result.to_pylist() == expected
    for key in ("sequence", "sof", "quantity"):
        assert result.schema.field(key).type == pa.uint64()
    assert result.schema.field("price").type == pa.int32()


def test_duration_on_empty_card(tmp_path: Path) -> None:
    path = tmp_path / "orders.bin"
    assert main(["drain", str(path), "--mock", "--duration", "0.01"]) == 0
    assert path.read_bytes() == HEADER
    out = tmp_path / "empty.parquet"
    assert main(["convert", str(path), "--parquet", str(out)]) == 0
    assert pq.ParquetFile(out).metadata.num_rows == 0


def test_ctrl_c_finishes_the_poll_and_reports_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = MockNic(flows=4, t2t=True)
    model = bus.t2t
    assert model
    size = T2t(bus).log_records
    for _ in range(size + 1):
        model._log(ORDER)
    read = T2t.read_log

    def interrupt(card: T2t, limit: int | None = None) -> list[LogRecord]:
        model._log(POISON)
        batch = read(card, limit)
        signal.raise_signal(signal.SIGINT)
        return batch

    monkeypatch.setattr(T2t, "read_log", interrupt)
    monkeypatch.setattr("sw.apps.t2tlog.__main__.MockNic", lambda **kw: bus)
    path = tmp_path / "orders.bin"
    previous = signal.getsignal(signal.SIGINT)
    assert main(["drain", str(path), "--mock", "--duration", "1"]) == 0
    assert signal.getsignal(signal.SIGINT) == previous
    assert list(log.records(path)) == [ORDER] * size
    assert f"written={size} dropped_start=1 dropped_end=2" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("option", "address", "backend"),
    [("--pci", "0000:01:00.0", "XdmaBus"), ("--jtag", "test-cable", "JtagBus")],
)
def test_cli_bus_selection(
    tmp_path: Path, option: str, address: str, backend: str, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = MockNic(flows=4, t2t=True)
    assert bus.t2t
    bus.t2t._log(POISON)
    path = str(tmp_path / "capture.bin")
    with patch(f"sw.apps.t2tlog.__main__.{backend}.open") as opener:
        opener.return_value.__enter__.return_value = bus
        assert main(["drain", path, option, address, "--count", "1", "--duration", "1"]) == 0
        opener.assert_called_once_with(address)
        opener.return_value.__exit__.assert_called_once()
    assert main(["show", path]) == 0
    assert "POISON_FCS 1" in capsys.readouterr().out


def test_cli_refuses_invalid_input_before_overwriting_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.bin"
    path.write_bytes(HEADER + bytes(3))
    table = tmp_path / "out.csv"
    table.write_text("previous export")
    assert main(["convert", str(path), "--csv", str(table)]) == 1
    assert "truncated record" in capsys.readouterr().err
    assert table.read_text() == "previous export"


def test_convert_requires_separate_output(tmp_path: Path) -> None:
    path = tmp_path / "orders.bin"
    path.write_bytes(HEADER)
    with pytest.raises(ValueError, match="--csv or --parquet"):
        log.convert(path)
    alias = tmp_path / "alias"
    alias.hardlink_to(path)
    with pytest.raises(ValueError, match="distinct"):
        log.convert(path, csv_path=alias)
    assert path.read_bytes() == HEADER


def test_poll_until_count_writes_only_read_cursor_and_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = MockNic(flows=4, t2t=True)
    model = bus.t2t
    assert model
    card = T2t(bus)
    model._log(ORDER)
    read = card.read_log

    polls = 0

    def poll(limit: int | None) -> list[LogRecord]:
        nonlocal polls
        polls += 1
        if polls == 2:  # the first batch is on disk before the drain returns
            assert path.stat().st_size == len(HEADER) + 64
        batch = read(limit)
        if batch == [ORDER]:
            model._log(POISON)
            model._log(ORDER)
        return batch

    path = tmp_path / "orders.bin"
    monkeypatch.setattr(card, "read_log", poll)
    with patch.object(card.regs, "write", wraps=card.regs.write) as write:
        stats = log.drain(card, path, count=2, duration=1, interval=0)
        assert {call.args[0] for call in write.call_args_list} == {"tbl_addr", "log_tail"}
    assert stats.written == 2
    assert list(log.records(path)) == [ORDER, POISON]
    assert read() == [ORDER]


@pytest.mark.parametrize("option", ["--count", "--interval", "--duration"])
def test_negative_limits_are_rejected(tmp_path: Path, option: str) -> None:
    path = tmp_path / "orders.bin"
    assert main(["drain", str(path), "--mock", option, "-1"]) == 1
    assert not path.exists()


def test_sigint_handler_does_not_take_the_event_lock() -> None:
    stop = Event()
    with stop._cond:  # type: ignore[attr-defined]  # held as inside stop.wait()
        stopper(stop)(signal.SIGINT, None)
        assert not stop.is_set()
    assert stop.wait(5)
