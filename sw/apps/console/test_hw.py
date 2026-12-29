"""Exercise hardware mode against a lab hidden behind the PCIe and wire capture interfaces."""

from __future__ import annotations

import threading

import pytest

from sw.apps.console.runtime import (
    ACCOUNTS,
    CARD_HZ,
    SPECS,
    Config,
    ConsoleError,
    ExecutorKind,
    Kill,
    Mode,
    Runtime,
    SetHeartbeat,
)
from sw.apps.console.server import prepare
from sw.apps.console.test_server import TOKEN, call
from sw.apps.console.test_telemetry import telemetry
from sw.apps.console.venue import LabVenue
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.hal.t2t import T2T_BASE, Reason, T2t
from sw.hal.xdma import XdmaBus
from sw.pktio.cable import Direction
from sw.pktio.profile import Profile
from tools.mock_titan.bots import Players, standard_bots
from tools.mock_titan.exchange import Exchange
from tools.mock_titan.lab import T0, Lab
from tools.mock_titan.wire import WireFrame

HW = Config(mode=Mode.HW, executor=ExecutorKind.CARD, exchange="/x", pci_address="test-card")


def fake_hw(monkeypatch: pytest.MonkeyPatch, *, t2t: bool = True) -> None:
    lab: Lab

    def open_card(*args: object, **kwargs: object) -> MockNic:
        nonlocal lab
        lab = Lab(Exchange(list(SPECS), list(ACCOUNTS)), flows=4, t2t=t2t)
        return lab.card

    def venue(path: str, profile: Profile, nic: Nic, depth: int) -> LabVenue:
        assert nic.bus is lab.card
        lab.nic = nic
        players = Players(lab.exchange, standard_bots(list(SPECS), 3), lab.t)
        for spec in SPECS:
            players.set_mid(spec.order_book_id, 1000)
        v = LabVenue(lab, players)

        def tick(t: int) -> None:
            lab.card.cycles = (t - T0) * CARD_HZ // 10**9

        def wire() -> list[WireFrame]:
            frames = [
                WireFrame(i, c.time_ns, c.direction is Direction.TO_CARD, c.frame)
                for i, c in enumerate(lab.captured)
                if not c.bad_fcs
            ]
            lab.captured.clear()
            return frames

        lab.before_step.append(tick)
        monkeypatch.setattr(v, "card", None)
        monkeypatch.setattr(v, "modelled", False)
        monkeypatch.setattr(v, "cable", None)
        monkeypatch.setattr(v, "captured", [])
        monkeypatch.setattr(v, "take_wire", wire)
        monkeypatch.setattr(v, "partner_rx_crc_errors", lambda: (None, "no capture interface"))
        return v

    monkeypatch.setattr(XdmaBus, "open", open_card)
    monkeypatch.setattr("sw.apps.console.runtime.HwVenue", venue)


def test_card_executor_trades_on_the_nic_and_returns_both_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_hw(monkeypatch)
    rt = Runtime(HW)
    try:
        nic = rt.venue.nic
        block = T2t(nic.bus)
        assert rt.host is None and rt.controller.t2t.regs.bus is nic.bus
        assert rt.card().flows_up == {0, 1} and all(s.on_card for s in rt.sessions)
        rt.run(5)
        t = telemetry(rt)
        assert t["executor"] == "card" and not t["modelled"]
        assert t["card"]["trigger"]["flows"] == block.flows == 4
        assert all(f["fpga"] for f in t["flows"])
        assert t["risk"]["arm_all"] and not t["risk"]["watchdog_expired"]
        commits = block.counters()[Reason.COMMITTED]
        assert commits > 0 and t["triggers"]["COMMITTED"] == commits
        assert sum(r.committed for r in rt.controller.rule_stats()) == commits
        assert t["latency"]["fire_ns"]["count"] == commits
        assert t["latency"]["order_out_ns"]["count"] == commits
        assert t["latency"]["wire_tick_to_trade_ns"]["count"] == commits
        assert not t["latency"]["orders"] and t["latency"]["order_ns"]["total"] is None
        rt.submit(Kill())
        rt.submit(SetHeartbeat(False))
        rt.run(0.6)
        risk = telemetry(rt)["risk"]
        assert block.killed and risk["killed"]
        assert block.watchdog_expired and risk["watchdog_expired"]
        assert any(event["reason"] == "WATCHDOG" for event in risk["events"])
    finally:
        rt.close()
    assert not any(s.on_card for s in rt.sessions)
    assert not any(nic.flows().state(i).fpga for i in range(2))


@pytest.mark.parametrize("bar", [False, True])
def test_card_executor_needs_the_trading_image(monkeypatch: pytest.MonkeyPatch, bar: bool) -> None:
    fake_hw(monkeypatch, t2t=False)
    if bar:  # a refused BAR read returns all ones, the model raises a bus error
        read = MockNic.read32
        monkeypatch.setattr(
            MockNic, "read32", lambda self, a: 0xFFFFFFFF if a == T2T_BASE else read(self, a)
        )
    with pytest.raises(ConsoleError, match=r"tick-to-trade block.*make t2t-pcie-bit"):
        Runtime(HW)


def test_card_executor_on_the_command_line_and_after_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_hw(monkeypatch)
    srv, _ = prepare(
        [
            "--hw",
            "--executor",
            "card",
            "--exchange",
            "unix:/x",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--token",
            TOKEN,
        ]
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for executor in ("host", "card"):
            before = srv.console.runtime
            status, body = call(srv, "POST", "/api/reset", {"seed": 9, "executor": executor})
            assert status == 200, body
            assert not any(s.on_card for s in before.sessions)
            snap = srv.console.runtime.snapshot()
            assert (snap.mode, snap.executor) == ("hw", executor)
            assert all(s.on_card == (executor == "card") for s in snap.sessions)
    finally:
        srv.shutdown()
        srv.server_close()
        srv.console.close()


def test_retry_after_a_failed_restart_never_reads_the_closed_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sw.apps.console.server import Console

    fake_hw(monkeypatch)
    console = Console(HW)
    first = console.runtime

    def closed(address: int) -> int:
        raise AssertionError("read after close")

    def close() -> None:
        monkeypatch.setattr(first.venue.nic.bus, "read32", closed)

    monkeypatch.setattr(first.venue, "close", close)
    try:
        fake_hw(monkeypatch, t2t=False)
        with pytest.raises(ConsoleError, match="make t2t-pcie-bit"):
            console.reset(2, ExecutorKind.CARD)
        assert "make t2t-pcie-bit" in first.snapshot().errors[-1]
        console.reset(3, ExecutorKind.HOST)
        assert console.runtime.snapshot().executor == "host"
    finally:
        console.close()
