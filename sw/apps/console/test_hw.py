"""Exercise hardware mode against a lab hidden behind the PCIe and wire capture interfaces."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import replace
from unittest.mock import Mock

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
from sw.apps.t2tsession.session import OrderSession
from sw.hal.flows import Flow, Flows
from sw.hal.mock_nic import MockNic
from sw.hal.nic import Nic
from sw.hal.t2t import T2T_BASE, Reason, T2t
from sw.hal.xdma import XdmaBus
from sw.pktio.cable import Direction
from sw.pktio.profile import Profile
from sw.proto.moldudp64 import Packet
from tools.mock_titan.bots import Players, standard_bots
from tools.mock_titan.exchange import Exchange
from tools.mock_titan.lab import T0, Lab
from tools.mock_titan.wire import WireFrame

HW = Config(mode=Mode.HW, executor=ExecutorKind.CARD, exchange="/x", pci_address="test-card")


def fake_hw(monkeypatch: pytest.MonkeyPatch, *, t2t: bool = True) -> MockNic:
    lab = Lab(Exchange(list(SPECS), list(ACCOUNTS)), flows=4, t2t=t2t)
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

    def replay() -> Iterator[Packet]:
        publisher = lab.exchange.publisher
        sent = publisher.next_sequence - 1
        if sent:
            yield Packet(publisher.session, 1, tuple(publisher.history[:sent]))

    def venue(path: str, profile: Profile, nic: Nic, depth: int) -> LabVenue:
        assert nic.bus is lab.card
        lab.nic = v.nic = nic
        return v

    lab.before_step.append(tick)
    monkeypatch.setattr(v, "card", None)
    monkeypatch.setattr(v, "modelled", False)
    monkeypatch.setattr(v, "cable", None)
    monkeypatch.setattr(v, "captured", [])
    monkeypatch.setattr(v, "take_wire", wire)
    monkeypatch.setattr(v, "partner_rx_crc_errors", lambda: (None, "no capture interface"))
    monkeypatch.setattr(v, "replay", replay)
    monkeypatch.setattr(v, "close", getattr(lab.card, "close", v.close))
    monkeypatch.setattr(XdmaBus, "open", lambda *args, **kwargs: lab.card)
    monkeypatch.setattr("sw.apps.console.runtime.HwVenue", venue)
    return lab.card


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


def test_restart_disarms_the_same_card_and_leaves_its_old_log_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = fake_hw(monkeypatch)
    first = Runtime(HW)
    block = first.controller.t2t
    try:
        block.set_credit(0, 3)
        block.fire(0)
    finally:
        first.close()
    assert block.credit(0) > 0
    head = block.regs.read("log_head")
    assert head != block.regs.read("log_tail")
    commits = block.counters()[Reason.COMMITTED]
    assert commits > 0
    assert card.t2t is not None
    card.t2t.counts[Reason.FIRED] = 0xFFFFFFFF  # the next fire wraps the counter

    hand_off = OrderSession.hand_off

    def check_card(session: OrderSession, flows: Flows, flow: int) -> None:
        assert all(block.credit(i) == 0 for i in range(block.cam_entries))
        assert block.regs.read("log_tail") == head
        hand_off(session, flows, flow)

    monkeypatch.setattr(OrderSession, "hand_off", check_card)
    second = Runtime(HW)
    try:
        assert second.venue.nic.bus is card
        assert all(s.on_card for s in second.sessions)
        assert not second.latency.fire
        block.fire(0)
        second.step()
        t = telemetry(second)
        assert block.counters()[Reason.COMMITTED] == commits + 1
        assert t["triggers"]["FIRED"] == t["triggers"]["COMMITTED"] == 1
        assert t["latency"]["fire_ns"]["count"] == 1
        assert sum(r.committed for r in second.controller.rule_stats()) == 1
    finally:
        second.close()


def test_a_run_that_never_closed_leaves_flows_the_next_run_takes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = fake_hw(monkeypatch)
    first = Runtime(HW)
    flows = first.venue.nic.flows()
    first.close()  # the exchange's sessions end; a killed console would leave them to time out
    for i in range(2):  # as a killed console leaves the card: still owning both flows
        flows.give(i)
    second = Runtime(HW)
    try:
        assert second.venue.nic.bus is card
        assert all(s.on_card for s in second.sessions)
        assert second.card().flows_up == {0, 1}
    finally:
        second.close()
    assert not any(flows.state(i).fpga for i in range(2))


def test_host_executor_disarms_the_card_before_reclaiming_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = fake_hw(monkeypatch)
    first = Runtime(HW)
    flows = first.venue.nic.flows()
    block = first.controller.t2t
    first.close()
    for i in range(2):
        flows.give(i)
    block.set_credit(0, 3)
    take_back = Flows.take_back

    def check_disarmed(table: Flows, index: int) -> Flow:
        assert block.credit(0) == 0
        return take_back(table, index)

    monkeypatch.setattr(Flows, "take_back", check_disarmed)
    second = Runtime(replace(HW, executor=ExecutorKind.HOST))
    try:
        assert second.venue.nic.bus is card
        assert second.host is not None and not any(s.on_card for s in second.sessions)
        assert not any(flows.state(i).fpga for i in range(2))
    finally:
        second.close()


def test_host_executor_reclaims_flows_on_a_nic_without_a_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = fake_hw(monkeypatch, t2t=False)
    flows = Nic(card).flows()
    flows.give(0)
    rt = Runtime(replace(HW, executor=ExecutorKind.HOST))
    try:
        assert not flows.state(0).fpga
    finally:
        rt.close()


@pytest.mark.parametrize("bar", [False, True])
def test_card_executor_needs_the_trading_image(monkeypatch: pytest.MonkeyPatch, bar: bool) -> None:
    close = Mock()
    monkeypatch.setattr(MockNic, "close", close, raising=False)
    fake_hw(monkeypatch, t2t=False)
    if bar:  # The BAR returns all ones. Without this override the model raises a bus error.
        read = MockNic.read32
        monkeypatch.setattr(
            MockNic, "read32", lambda self, a: 0xFFFFFFFF if a == T2T_BASE else read(self, a)
        )
    with pytest.raises(ConsoleError, match=r"tick-to-trade block.*make t2t-pcie-bit"):
        Runtime(HW)
    close.assert_called_once_with()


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
        snap = first.snapshot()
        assert "make t2t-pcie-bit" in snap.errors[-1]
        assert all(s.state == "closed" and not s.on_card for s in snap.sessions)
        console.reset(3, ExecutorKind.HOST)
        assert console.runtime.snapshot().executor == "host"
    finally:
        console.close()
