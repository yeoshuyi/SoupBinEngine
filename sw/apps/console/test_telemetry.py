"""Tests of the console's telemetry: the view, latency from the log and the capture, sysfs, and
the self-test."""

from __future__ import annotations

import gc
import threading
from pathlib import Path
from typing import Any

import pytest

from sw.apps.console import selftest
from sw.apps.console.capture import Layer, Row
from sw.apps.console.runtime import Config, ConsoleError, GetTelemetry, Runtime, SetHeartbeat
from sw.apps.console.server import Console, Server, make_server, prepare
from sw.apps.console.telemetry import GcPauses, Latency, Spread, ns, read_pci
from sw.apps.console.test_server import TOKEN, call, runtime, server
from sw.hal.t2t import LogRecord, Reason
from tools.mock_titan.test_kernel import Daemon

__all__ = ["server"]  # the fixture


def telemetry(rt: Runtime) -> dict[str, Any]:
    ticket = rt.submit(GetTelemetry())
    rt.step()
    view = ticket.wait()
    assert isinstance(view, dict)
    return view


def test_the_view_after_a_run_with_the_bots_and_rules() -> None:
    rt = Runtime(Config(seed=3))
    rt.run(5)
    t = telemetry(rt)
    assert t["mode"] == "mock" and t["modelled"]
    assert t["card"]["ports"][0]["up"] and t["card"]["pll"]["qpll0_lock"]
    assert t["card"]["pcie"] is None
    sysmon = {"temperature_c": 44.999, "vccint_v": 0.85, "vccaux_v": 1.8, "vccbram_v": 0.85}
    assert t["card"]["sysmon"] == sysmon, "the mock card's readings"
    traffic = t["card"]["ports"][0]["traffic"]
    assert traffic["tx_frames"] > 0 and traffic["rx_frames"] > 0, "orders out, feed and replies in"
    assert traffic["rx_bytes"] > 60 * traffic["rx_frames"] - 1 and traffic["tx_fcs_errors"] == 0
    assert [f["session"] for f in t["flows"]] == ["CARD01", "CARD02"]
    assert all(f["fpga"] for f in t["flows"])  # the card model owns both
    committed = t["triggers"]["COMMITTED"]
    assert committed > 0 and t["latency"]["fire_ns"]["count"] == committed
    assert t["latency"]["wire_tick_to_trade_ns"]["count"] == committed  # every one matched
    assert {c["rule"] for c in t["risk"]["credits"]} == {"lift-7", "lift-9"}
    assert not t["risk"]["killed"] and t["risk"]["arm_all"]
    assert t["risk"]["watchdog_age_ms"] < rt.config.heartbeat_ms + 2
    ours = {p["name"]: p for p in t["exchange"]["participants"] if p["ours"]}
    fills = sum(len(s.fills) for s in rt.sessions)
    assert set(ours) == {"CARD01", "CARD02"} and sum(p["fills"] for p in ours.values()) == fills
    orders = [o for s in t["sessions"] for o in s["orders"]]
    assert orders and all(o["by_trigger"] for o in orders) and orders[0]["status"] == "done"
    assert t["exchange"]["partner_rx_crc_errors"] == {"value": 0, "source": "the cable model"}


def test_the_watchdog_age_grows_without_a_heartbeat() -> None:
    rt = Runtime(Config(seed=3))
    rt.run(0.5)
    rt.submit(SetHeartbeat(False))
    rt.run(0.3)
    age = telemetry(rt)["risk"]["watchdog_age_ms"]
    assert 300 <= age < 400


def test_the_partner_crc_errors_are_the_cables() -> None:
    rt = Runtime(Config(seed=3))
    rt.run(0.2)
    assert rt.venue.cable is not None
    rt.venue.cable.stats.rx_crc_errors = 3  # as poisoned frames from the card would leave it
    assert telemetry(rt)["exchange"]["partner_rx_crc_errors"] == {
        "value": 3,
        "source": "the cable model",
    }


def test_the_partner_crc_errors_come_from_the_venue_in_hw_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = Runtime(Config(seed=3))
    rt.run(0.2)
    monkeypatch.setattr(rt.venue, "partner_rx_crc_errors", lambda: (9, "ens16f0 statistics"))
    assert telemetry(rt)["exchange"]["partner_rx_crc_errors"] == {
        "value": 9,
        "source": "ens16f0 statistics",
    }


def record(sequence: int, tcp_seq: int, reason: Reason = Reason.COMMITTED) -> LogRecord:
    return LogRecord(reason, 0, 0, True, ord("A"), 7, sequence, 0, 15, 38, 3, 999, 1, tcp_seq, 0)


def row(direction: str, layers: tuple[Layer, ...], t: int, bad: bool = False) -> Row:
    return Row(1, t, "cable", direction, "x", "", "", (), layers, b"", bad)


def feed(sequence: int, count: int, t: int) -> Row:
    mold = Layer(
        "MoldUDP64", (("session", "S"), ("sequence", str(sequence)), ("messages", str(count)))
    )
    return row("to_card", (mold,), t)


def order(seq: int, t: int, payload: int = 60) -> Row:
    return row("from_card", (Layer("TCP", (("seq", str(seq)), ("payload", str(payload)))),), t)


def test_wire_latency_pairs_the_feed_packet_and_the_order_segment() -> None:
    lat = Latency()
    lat.on_records([record(12, 5000)])  # the log can be read before the rows come
    lat.on_row(feed(10, 5, 1_000))  # carries 10 to 14
    assert not lat.wire
    lat.on_row(order(5000, 0, payload=0))  # a bare ACK is not the order
    lat.on_row(order(5000, 4_000))
    assert list(lat.wire) == [3_000]
    assert list(lat.fire) == [ns(15)] and list(lat.order_out) == [ns(38)]
    lat.on_records([record(13, 9000, Reason.RULE_MISS)])  # nothing went out
    lat.on_row(order(9000, 5_000))
    lat.on_records([record(20, 9500)])
    lat.on_row(row("to_card", feed(20, 1, 6_000).layers, 6_000, bad=True))  # bad: not timed
    lat.on_row(order(9500, 7_000))
    assert list(lat.wire) == [3_000] and list(lat.fire) == [ns(15), ns(15)]  # timed in the card
    view = lat.view(modelled=True)
    assert view["modelled"] and view["wire_tick_to_trade_ns"] == {
        "count": 1, "min": 3000, "p50": 3000, "p99": 3000, "max": 3000
    }  # fmt: skip


def test_a_poisoned_fire_is_not_paired_with_the_next_order() -> None:
    lat = Latency()
    lat.on_row(feed(20, 2, 1_000))
    lat.on_records([record(20, 9500, Reason.POISON_RULE), record(21, 9500)])  # SEQ not advanced
    lat.on_row(order(9500, 51_000))
    assert list(lat.wire) == [50_000] and len(lat.fire) == 2


def test_the_self_test_fails_rather_than_waiting_on_a_refused_stream(server: Server) -> None:
    with pytest.raises(selftest.Failed, match="403"):
        selftest.Client(server, "wrong").first_event()


def test_spread() -> None:
    assert Spread.of([]) is None
    s = Spread.of(range(1000, 0, -1))
    assert s == Spread(1000, 1, 501, 991, 1000)


def test_sysfs_readers(tmp_path: Path) -> None:
    card = tmp_path / "pci" / "0000:00:11.0"
    card.mkdir(parents=True)
    files = {"vendor": "0x10ee", "device": "0x9038", "current_link_speed": "8.0 GT/s PCIe",
             "current_link_width": "4"}  # fmt: skip
    for name, value in files.items():
        (card / name).write_text(value + "\n")
    (tmp_path / "drivers" / "vfio-pci").mkdir(parents=True)
    (card / "driver").symlink_to(tmp_path / "drivers" / "vfio-pci")
    pci = read_pci("0000:00:11.0", tmp_path / "pci")
    assert pci is not None and pci["vendor"] == "0x10ee" and pci["current_link_width"] == "4"
    assert pci["driver"] == "vfio-pci" and pci["max_link_speed"] is None
    assert read_pci("0000:00:12.0", tmp_path / "pci") is None


def test_the_telemetry_endpoint(server: Server) -> None:
    status, body = call(server, "GET", "/api/telemetry")
    assert status == 200 and isinstance(body, dict) and body["modelled"]
    assert call(server, "GET", "/api/telemetry", token=None)[0] == 403
    runtime(server).stop()
    try:
        assert call(server, "GET", "/api/telemetry")[0] == 409
    finally:
        runtime(server).start(10)


def test_the_self_test_passes() -> None:
    assert selftest.run(seconds=3) == 0


def test_the_telemetry_shows_an_exchange_daemons_status(tmp_path: Path) -> None:
    daemon = Daemon(tmp_path)
    console = Console(Config(seed=3), speed=10, exchange=daemon.path)
    try:
        status = console.daemon()
        assert status is not None and status["path"] == daemon.path
        assert status["status"]["ports"] == daemon.kx.ports  # type: ignore[index]
        daemon.stop()
        gone = console.daemon()
        assert gone is not None and "error" in gone and "status" not in gone
    finally:
        daemon.stop()
        console.close()


def test_the_telemetry_endpoint_carries_the_daemon(tmp_path: Path) -> None:
    daemon = Daemon(tmp_path)
    console = Console(Config(seed=3), speed=10, exchange=daemon.path)
    srv = make_server(console, "127.0.0.1", 0, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, body = call(srv, "GET", "/api/telemetry")
        assert status == 200 and isinstance(body, dict)
        shown = body["exchange"]["daemon"]  # type: ignore[index]
        assert shown["status"]["ports"] == daemon.kx.ports
    finally:
        srv.shutdown()
        srv.server_close()
        console.close()
        daemon.stop()


def test_without_a_daemon_the_telemetry_says_none(server: Server) -> None:
    status, body = call(server, "GET", "/api/telemetry")
    assert status == 200 and isinstance(body, dict)
    assert body["exchange"]["daemon"] is None  # type: ignore[index]


@pytest.mark.parametrize("value", ["tcp:1.2.3.4", "unix:", "/tmp/x.sock"])
def test_the_exchange_flag_takes_a_unix_socket(value: str) -> None:
    with pytest.raises(ConsoleError, match="unix:PATH"):
        prepare(["--exchange", value, "--host", "127.0.0.1"])


def test_a_full_collection_is_timed() -> None:
    GcPauses.install()
    GcPauses.install()  # once only
    gc.collect()
    assert GcPauses.longest_ns > 0
    assert gc.callbacks.count(GcPauses._on_gc) == 1


def _row(source: str, direction: str, t: int, layers: dict[str, dict[str, str]]) -> Row:
    named = tuple(Layer(n, tuple(f.items())) for n, f in layers.items())
    return Row(0, t, source, direction, "x", "", "", (), named, b"")


def test_an_order_is_timed_once_from_one_source() -> None:
    """In netns mode each frame has a cable row and the daemon's wire row, and a retransmission
    repeats an order on the wire: one order is one sample, all from the venue's one clock."""
    from sw.apps.t2tctl.host import Send

    lat = Latency({"T1": Send(10, 1_000, 2_000, 7)}, source="wire")
    feed = {"MoldUDP64": {"sequence": "10", "messages": "1"}}
    order = {"OUCH enter_order": {"order_token": "T1"}}
    lat.on_row(_row("cable", "to_card", 500, feed))
    lat.on_row(_row("wire", "to_card", 600, feed))
    for source, t in (("cable", 3000), ("wire", 3100), ("wire", 3900)):  # the last: resent
        lat.on_row(_row(source, "from_card", t, order))
    assert [(o.to_host_ns, o.decide_ns, o.to_wire_ns) for o in lat.orders] == [(400, 1000, 1100)]
