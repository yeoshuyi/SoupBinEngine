"""Card-side recording at the console's step boundary."""

from collections import Counter
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest

from sw.apps.console.runtime import (
    CARD_HZ,
    AddTap,
    Config,
    ConsoleError,
    ExecutorKind,
    RemoveTap,
    Runtime,
)
from sw.apps.t2tlog import log
from sw.hal.flows import Field, Flow
from sw.hal.mock_nic import MockNic
from sw.hal.nic import WINDOW_BYTES, Nic, Ring, RxFrame, window
from sw.hal.regmaps.nic import BLOCK as NIC
from sw.hal.regmaps.t2t import BLOCK as T2T
from sw.hal.t2t import ROW_WORDS, T2T_BASE, Reason, T2t, Table
from sw.hal.test_mock_t2t import Card, add
from tools.card_replay.journal import (
    Journal,
    RecordingBus,
    read_counts,
    read_frames,
    read_snapshot,
    read_writes,
    take_snapshot,
    write_snapshot,
)
from tools.card_replay.replay import replay, seed


def test_twenty_seconds_on_the_model(tmp_path: Path) -> None:
    rt = Runtime(Config(seed=12))  # no decisions during login and the first quotes
    assert not rt.counters
    nic, t = rt.venue.nic, rt.controller.t2t
    bus = nic.bus
    start = nic.regs.read("rx_frames")
    add = rt.submit(AddTap(Journal(tmp_path)))
    rt.run(20)
    add.wait()
    assert nic.regs.bus is nic.bus is t.regs.bus and nic.bus is not bus
    counts = rt.counters.copy()
    received = nic.regs.read("rx_frames") - start
    end = t.counters()
    remove = rt.submit(RemoveTap())
    rt.step()
    remove.wait()
    assert nic.regs.bus is nic.bus is t.regs.bus is bus
    assert not rt.errors
    rt.close()

    records = list(log.records(tmp_path / "records.bin"))
    assert counts[Reason.COMMITTED] > 0
    assert Counter(r.reason for r in records) == counts
    assert read_counts(tmp_path / "end.bin")[: len(Reason)] == list(end.values())
    frames = list(read_frames(tmp_path / "frames.bin"))
    assert len(frames) == received > 0
    assert {f.data[23] for f in frames} >= {6, 17}
    assert all(f.port == 0 and f.ts_sof for f in frames)
    writes = list(read_writes(tmp_path / "writes.bin"))
    assert all(w.before == w.after for w in writes)
    flow = {"flow_cmd", "flow_value_lo", "flow_value_hi", "flow_go"}
    assert {w.address for w in writes if w.address < T2T_BASE} == {
        NIC.register(name).offset for name in flow
    }
    live = {w.address for w in writes if w.before is not None}
    assert NIC.register("flow_go").offset in live
    assert {T2T_BASE + T2T.register(n).offset for n in ("hb", "bank", "credit_cmd")} <= live
    assert T2T_BASE + T2T.register("tbl_wdata").offset not in live
    assert len({w.before for w in writes}) > 10
    report = replay(tmp_path)
    assert report.matched == len(records)
    assert report.frames == len(frames) and report.straddles == 0
    assert report.offset == 0 and not report.boundaries


def test_older_model_journal_without_snapshot_cycle(tmp_path: Path) -> None:
    card = Card()
    tap = Journal(tmp_path)
    bus = tap.start(card.model)
    card.feed(add())
    T2t(bus).kick()
    tap.stop(card.model)
    path = tmp_path / "snapshot.bin"
    state = read_snapshot(path)
    path.unlink()
    write_snapshot(path, replace(state, cycle=None))
    assert read_snapshot(path).cycle is None
    assert replay(tmp_path).matched == 1


@pytest.mark.parametrize("kick", [False, True])
def test_watchdog_expires_before_any_model_write(tmp_path: Path, kick: bool) -> None:
    card = MockNic(flows=1, t2t=True)
    card.cycles = 1234
    T2t(card).regs.write("hb_timeout", 100)
    tap = Journal(tmp_path)
    bus = tap.start(card)
    card.cycles += 200
    if kick:
        T2t(bus).kick()
    tap.stop(card)
    (expiry,) = log.records(tmp_path / "records.bin")
    assert expiry.reason == Reason.WATCHDOG and expiry.sof == 1334
    assert replay(tmp_path).matched == 1


def test_model_snapshot_fits_between_kicks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    card = MockNic(flows=2, t2t=True)
    t = T2t(card)
    t.regs.write("hb_timeout", Config().watchdog_ms * CARD_HZ // 1000)
    t.kick()
    # The wall-clock venue catches the card up after the owner finishes the snapshot.
    # Charge 80 us per simulated table word without depending on the test host's speed.
    elapsed = 0
    read = card.read32

    def timed_read(address: int) -> int:
        nonlocal elapsed
        if address == T2T_BASE + T2T.register("tbl_rdata").offset:
            elapsed += 80 * CARD_HZ // 1_000_000
        return read(address)

    monkeypatch.setattr(card, "read32", timed_read)
    tap = Journal(tmp_path)
    bus = tap.start(card)
    try:
        card.cycles += elapsed
        T2t(bus).kick()
        assert not t.read_log()
    finally:
        tap.stop(card)


def test_snapshot_matches_card_and_preserves_selectors(tmp_path: Path) -> None:
    card = MockNic(flows=2, t2t=True)
    model = card.t2t
    assert model is not None
    t, nic = T2t(card), Nic(card)
    flows = nic.flows()
    flows.set_up(1, Flow(1, 2, 3, 4, 5, 6, 7, 1 << 60, 1 << 46))
    flows.give(1)
    nic.regs.write("mask_ip", 0x1234, 7)
    for bank in range(2):
        for table in model.banks[bank]:
            t.write_row(table, t.rows(table) - 1, [bank + 1] * ROW_WORDS[table])
        if bank == 0:
            t.swap()
    t.regs.write("flow_mode", 1, 15)
    t.regs.write("limits", 7)
    t.regs.write("credit_sel", 23)
    t.kill()
    t.regs.write("hb_timeout", 100)
    card.cycles = 101
    t.set_credit(63, 99)
    model.mold_next = 2**40 + 19
    model.poison_limited = True
    model.outstanding[1] = 3
    model.counts[31] = 17
    cursor = model.cursor
    cmd = nic.regs.read("flow_cmd")
    path = tmp_path / "snapshot.bin"
    state = take_snapshot(card)
    # A bus wrapper forces the same register readback used on hardware.
    hardware = take_snapshot(RecordingBus(card, BytesIO()))
    assert hardware == replace(state, cycle=None)
    write_snapshot(path, state)
    saved = read_snapshot(path)
    assert saved.cycle == card.cycles
    assert saved == state
    assert saved.banks == model.banks and saved.active == model.active == 1
    assert state.banks[0][Table.CAM][0] is not model.banks[0][Table.CAM][0]
    assert saved.credits == model.credits and saved.credits[-1] == 99
    assert saved.t2t["count"] == model.counts and saved.t2t["count"][Reason.WATCHDOG] == 1
    assert saved.t2t["outstanding"] == model.outstanding
    assert saved.t2t["bucket_level"] == [7] * 16
    assert saved.t2t["flow_mode"][-1] == 1
    assert saved.t2t["kill"] == saved.t2t["hb"] == [1 << 8]
    assert saved.t2t["risk_status"] == [1]
    assert saved.mold_next == model.mold_next
    assert saved.nic["mask_ip"][7] == 0x1234
    assert saved.flows[1] == dict(
        zip(Field, [1, 2, 3 << 16 | 4, 5, 6, 7, 1 << 60, 1 << 46, 3], strict=True)
    )
    assert model.cursor == cursor and t.regs.read("credit_sel") == 23
    assert not model.range_error and nic.regs.read("flow_cmd") == cmd
    restored = take_snapshot(seed(saved, card.cycles))
    assert restored.banks == saved.banks and restored.flows == saved.flows
    assert restored.credits == saved.credits and restored.nic["mask_ip"] == saved.nic["mask_ip"]
    for name, values in saved.t2t.items():
        if name not in ("log_tail", "log_head", "tbl_rdata"):
            assert restored.t2t[name] == values, name


class MovingFeed(MockNic):
    """Advance the feed during a table readback or a live write."""

    def write32(self, address: int, value: int) -> None:
        super().write32(address, value)
        assert self.t2t is not None
        if (
            address == T2T_BASE + T2T.register("credit_sel").offset
            and value == 42
            and self.t2t.mold_next == 0
        ):
            self.t2t.mold_next = 1
            self.t2t.credits[0] = 11
        if address == T2T_BASE + T2T.register("hb").offset:
            self.t2t.mold_next += 1


def test_snapshot_retries_and_writes_keep_their_brackets(tmp_path: Path) -> None:
    card = MovingFeed(flows=1, t2t=True)
    state = take_snapshot(card)
    assert state.mold_next == 1 and state.credits[0] == 11
    path = tmp_path / "writes.bin"
    with path.open("wb") as stream:
        bus = RecordingBus(card, stream)
        bus.write_words(window(0, Ring.TX_DATA), [1, 2])
        bus.write32(NIC.register("scratch").offset, 12)
        bus.write_words(NIC.register("match_ctrl").address(7), [1, 17])
        bus.write32(NIC.register("mask_l4").address(7), 12)
        t = T2t(bus)
        t.regs.write("credit_sel", 1)
        t.kick()
        t.regs.write("log_tail", 0)
        assert bus.read_words(NIC.register("match_ctrl").address(7), 2) == [1, 17]
    writes = list(read_writes(path))
    assert [(w.before, w.after) for w in writes] == [(1, 1)] * 3 + [
        (None, None),
        (1, 2),
        (None, None),
    ]
    assert [w.value for w in writes] == [1, 17, 12, 1, 1, 0]
    assert all(w.time_ns > 0 and w.address < T2T_BASE + WINDOW_BYTES for w in writes)


def test_pending_records_are_already_in_the_snapshot(tmp_path: Path) -> None:
    rt = Runtime()
    card = rt.venue.card
    assert card is not None
    t = rt.controller.t2t
    t.kill()
    t.fire(0)
    queued = RxFrame(bytes(60), 0, True, card.cycles)
    card.arrive(0, queued.data, bad=True)
    add = rt.submit(AddTap(Journal(tmp_path)))
    rt.step()
    add.wait()
    stamp = card.cycles
    card.arrive(0, bytes(64), bad=True)
    t.fire(0)
    rt.step()
    rt.close()
    assert [r.reason for r in log.records(tmp_path / "records.bin")] == [Reason.KILL]
    frames = list(read_frames(tmp_path / "frames.bin"))
    assert queued not in frames
    assert RxFrame(bytes(64), 0, True, stamp) in frames
    assert rt.counters[Reason.KILL] == 2


def test_stop_captures_the_last_feed_decision(tmp_path: Path) -> None:
    card = Card()
    tap = Journal(tmp_path)
    tap.start(card.model)
    card.feed(add())
    tap.stop(card.model)
    report = replay(tmp_path)
    assert report.frames == report.matched == 1


@pytest.mark.parametrize("moving", [False, True])
def test_stop_retries_a_moving_counter_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moving: bool
) -> None:
    card = Card()
    tap = Journal(tmp_path)
    tap.start(card.model)
    read = card.model.read32
    attempts = 0

    def read_during_feed(address: int) -> int:
        nonlocal attempts
        value = read(address)
        if address == T2T_BASE + T2T.register("count").address(31):
            attempts += 1
            if moving or attempts == 1:
                card.feed(add())
        return value

    monkeypatch.setattr(card.model, "read32", read_during_feed)
    if moving:
        with pytest.raises(RuntimeError, match="final counter read"):
            tap.stop(card.model)
        assert attempts == 3 and not (tmp_path / "end.bin").exists()
    else:
        tap.stop(card.model)
        assert attempts == 2 and replay(tmp_path).matched == 1


@pytest.mark.parametrize("close", [False, True])
def test_final_drain_stops_at_the_counter_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close: bool
) -> None:
    rt = Runtime(Config(seed=12))
    card = rt.venue.card
    assert card is not None
    ticket = rt.submit(AddTap(Journal(tmp_path)))
    rt.step()
    ticket.wait()
    t = rt.controller.t2t
    t.kill()
    t.fire(0)
    card.arrive(0, bytes(60), bad=True)
    receive = rt.venue.nic.receive

    def arrive_during_drain(port: int) -> list[RxFrame]:
        monkeypatch.setattr(rt.venue.nic, "receive", receive)
        t.fire(0)
        card.arrive(0, bytes(61), bad=True)
        return receive(port)

    monkeypatch.setattr(rt.venue.nic, "receive", arrive_during_drain)
    if not close:
        remove = rt.submit(RemoveTap())
        rt.step()
        remove.wait()
    rt.close()
    assert rt.counters[Reason.KILL] == 2
    assert [r.reason for r in log.records(tmp_path / "records.bin")] == [Reason.KILL]
    assert [f.data for f in read_frames(tmp_path / "frames.bin") if f.bad] == [bytes(60)]
    assert replay(tmp_path).matched == 1


def test_owner_refuses_incompatible_taps(tmp_path: Path) -> None:
    rt = Runtime(Config(executor=ExecutorKind.HOST))
    add = rt.submit(AddTap(Journal(tmp_path)))
    rt.step()
    with pytest.raises(ConsoleError):
        add.wait()
    rt.close()
    rt = Runtime()
    rt.start()
    try:
        rt.submit(AddTap(Journal(tmp_path))).wait()
        with pytest.raises(ConsoleError):
            rt.submit(AddTap(Journal(tmp_path))).wait()
        rt.submit(RemoveTap()).wait()
        with pytest.raises(ConsoleError):
            rt.submit(RemoveTap()).wait()
        with pytest.raises(FileExistsError):
            rt.submit(AddTap(Journal(tmp_path))).wait()
        assert rt.venue.nic.bus is rt.venue.card
    finally:
        rt.close()


def test_snapshot_stops_retrying_when_feed_moves() -> None:
    card = MovingFeed(flows=1, t2t=True)
    with pytest.raises(RuntimeError, match="feed moved"):
        take_snapshot(card, attempts=1)


def test_a_partial_capture_cannot_pass_as_complete(tmp_path: Path) -> None:
    card = MockNic(flows=1, t2t=True)
    tap = Journal(tmp_path)
    bus = tap.start(card)
    T2t(bus).kick()
    tap.on_frames([RxFrame(b"short", 0, False, 0)])
    tap.stop(card)
    frames = tmp_path / "frames.bin"
    writes = tmp_path / "writes.bin"
    snapshot = tmp_path / "snapshot.bin"
    counts = tmp_path / "end.bin"
    for path in (frames, writes, snapshot, counts):
        path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError, match="truncated"):
        list(read_frames(frames))
    with pytest.raises(ValueError, match="truncated"):
        list(read_writes(writes))
    with pytest.raises(ValueError, match="truncated"):
        read_snapshot(snapshot)
    with pytest.raises(ValueError, match="truncated"):
        read_counts(counts)
    with pytest.raises(ValueError, match="header"):
        list(read_frames(writes))


def test_failed_final_write_leaves_the_console_on_its_original_bus(tmp_path: Path) -> None:
    rt = Runtime()
    add = rt.submit(AddTap(Journal(tmp_path)))
    rt.step()
    add.wait()
    end = tmp_path / "end.bin"
    end.write_bytes(b"keep")
    remove = rt.submit(RemoveTap())
    rt.step()
    with pytest.raises(FileExistsError):
        remove.wait()
    assert end.read_bytes() == b"keep"
    nic = rt.venue.nic
    assert nic.bus is nic.regs.bus is rt.controller.t2t.regs.bus is rt.venue.card
    rt.close()
