"""The golden reference: every scenario of scenarios.yaml shows what it is built to show, every
order it expects on the wire is byte for byte a well-formed order of its flow, and the image and
decision handling work."""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

from sw.flow.packet import parse_segment
from sw.hal.mock_nic import MockNic
from sw.hal.t2t import CamEntry, Reason, Rule, Table
from sw.pktio import pcap
from sw.proto import itch, ouch, soupbintcp
from sw.proto.moldudp64 import Packet
from tb.lib import golden
from tb.lib.csum import checksum
from tb.lib.golden import Decision, Outcome, TableImage
from tb.lib.golden_scenarios import NoCapture, Scenario, build, frame, message, specs
from tools.synth_titan_feed import feed as synth

SPECS = {s["name"]: s for s in specs()}
EXPECTATIONS = {
    "reasons", "msgs", "events", "credits", "host_frames_bad", "at_most_credits", "rule_split",
    "packed", "disarmed_from_disruption",
}  # fmt: skip


@cache
def scenario_run(name: str) -> tuple[Scenario, golden.Result]:
    root = os.environ.get("TESTDATA_DIR")
    try:
        scenario = build(SPECS[name], Path(root) if root else None)
    except NoCapture as e:
        pytest.skip(str(e))
    return scenario, golden.run(scenario.image, scenario.stream)


def check_orders(image: TableImage, result: golden.Result) -> None:
    """Every frame on the wire parses with good checksums and carries its flow's SEQ, IP ID and
    token, which only a whole frame advances."""
    state = {f.flow: [f.seq, f.ip_id, f.token] for f in image.flows}
    host = list(result.host_frames)
    sent = 0
    for d in result.decisions:
        if d.outcome is Outcome.SUPPRESS:
            assert d.order is None
            continue
        while host and host[0].after <= sent:
            _after_host_frame(state, host.pop(0))
        sent += 1
        rule = image.rules.rules[d.entry]
        flow = state[rule.flow]
        assert d.order is not None
        # the wire's FCS and the log's reason agree
        assert (d.outcome is Outcome.COMMIT) == (d.reason is Reason.COMMITTED)
        assert checksum(d.order[14:34]) == 0
        segment = parse_segment(d.order)  # checks the TCP checksum
        profile = image.profile()
        assert (segment.src_ip, segment.dst_ip) == (profile.card_ip, profile.exchange_ip)
        assert segment.src_port == profile.local_ports[rule.flow]
        assert segment.dst_port == profile.session_ports[rule.flow]
        assert (segment.seq, segment.ack, segment.ip_id) == (
            flow[0],
            image.flow(rule.flow).ack,
            flow[1],
        )
        order = ouch.decode(soupbintcp.decode(segment.payload).payload)
        assert order.name == "enter_order"
        assert order.text("order_token") == f"{flow[2]:014d}"
        assert (order.number("order_book_id"), order.text("side")) == (
            rule.order_book_id,
            rule.order.side,
        )
        assert (order.number("quantity"), order.number("price")) == (
            rule.order.quantity,
            rule.order.price,
        )
        if d.outcome is Outcome.COMMIT:
            state[rule.flow] = [flow[0] + len(segment.payload), flow[1] + 1, flow[2] + 1]


def _after_host_frame(state: dict[int, list[int]], sent: golden.HostFrame) -> None:
    if sent.fcs_bad:
        return
    (flow,) = state  # host frames are only used with one flow
    state[flow][0] += len(golden.HOST_PAYLOAD)
    state[flow][1] += 1


def add_orders(scenario: Scenario) -> tuple[list[tuple[int, bytes]], int | None, int]:
    """From the synthetic feed alone: the Add Orders on the first rule's book that the card sees
    for the first time, the sequence number from which a lost, repeated or late packet leaves it
    disarmed (None for a clean feed), and how many messages it sees again."""
    assert scenario.feed is not None
    book = scenario.image.rules.rules[0].order_book_id
    seen: list[tuple[int, bytes]] = []
    expected: int | None = None
    disrupted: int | None = None
    replayed = 0
    for _, packet in scenario.feed.sent:
        if not packet.messages:
            continue
        if expected is not None and packet.sequence != expected and disrupted is None:
            disrupted = max(packet.sequence, expected)
        if expected is None or packet.sequence >= expected:
            for i, m in enumerate(packet.messages):
                if m[:1] == b"A" and itch.decode(m).number("order_book_id") == book:
                    seen.append((packet.sequence + i, m))
            expected = packet.next_sequence
        else:
            replayed += len(packet.messages)
    return seen, disrupted, replayed


def check_synthetic(scenario: Scenario, result: golden.Result) -> None:
    expect = scenario.expect
    seen, disrupted, _ = add_orders(scenario)
    decided = {d.msg[0]: d.reason for d in result.decisions if d.msg}
    assert len(result.decisions) == len(seen) > 10
    if "rule_split" in expect:
        sides = scenario.image.rules.rules[0].sides
        want = {
            seq: Reason.COMMITTED
            if itch.decode(m).text("side") in sides
            else Reason[expect["rule_split"]]
            for seq, m in seen
        }
        assert decided == want and len(set(want.values())) == 2
    if "packed" in expect:
        check_packed(scenario, result, seen)
    if "disarmed_from_disruption" in expect:
        assert disrupted is not None
        want = {s: Reason.COMMITTED if s < disrupted else Reason.NO_CREDIT for s, _ in seen}
        assert decided == want and len(set(want.values())) == 2


def check_packed(scenario: Scenario, result: golden.Result, seen: list[tuple[int, bytes]]) -> None:
    """Every outcome of the packed feed from the timing table of docs/t2t.md alone: frames back to
    back, fire 4 cycles after the Order Book ID's last byte, the FCS verdict 7 after the frame's
    last, the order's poisonable last beat ceil(length / 8) - 1 after fire and its last on the line
    1 + beat(8 + length + 4 - 1) after it."""
    assert scenario.feed is not None
    margin = scenario.image.rules.globals.deadline_margin
    length = next(len(d.order) for d in result.decisions if d.order is not None)
    triggers = dict(seen)
    want: dict[int, Reason] = {}
    armed = False
    sof, busy_until = 0, -1
    for _, packet in scenario.feed.sent:
        size = len(frame(packet, scenario.image.feed).data)
        verdict = (size + 4 - 1) // 8 + 7
        at = 14 + 20 + 8 + 20  # the first message block
        for i, m in enumerate(packet.messages):
            seq = packet.sequence + i
            decision = (at + 2 + 17 - 1) // 8 + 3
            fire = decision + 1
            # the emitter's last beat is the port's report less 2, BUSY a cycle past that
            busy_end = fire + (length + 7) // 8 + 2
            poisonable = fire + (length + 7) // 8 - 1
            at += 2 + len(m)
            if seq not in triggers:
                continue
            if not armed:
                want[seq] = Reason.NO_CREDIT
            elif sof + decision <= busy_until:
                want[seq] = Reason.BUSY
            elif verdict + margin > poisonable:
                want[seq] = Reason.DEADLINE
            else:
                want[seq], busy_until = Reason.COMMITTED, sof + busy_end
        armed = armed or any(m[:1] == b"O" for m in packet.messages)
        sof += -(-(size + 8 + 4 + 12) // 8)  # preamble, FCS and the gap between frames
    assert {d.msg[0]: d.reason for d in result.decisions if d.msg} == want
    assert set(want.values()) == {
        Reason.NO_CREDIT,
        Reason.COMMITTED,
        Reason.BUSY,
        Reason.DEADLINE,
    }


def check_events(scenario: Scenario, result: golden.Result) -> None:
    """The disarm records by reason; `replayed` stands for the synthetic feed's messages seen
    again."""
    want = dict(scenario.expect["events"])
    for reason, count in want.items():
        if count == "replayed":
            want[reason] = add_orders(scenario)[2]
    assert Counter(e.reason.name for e in result.events) == want


def check_expectations(scenario: Scenario, result: golden.Result) -> None:
    expect = scenario.expect
    assert set(expect) <= EXPECTATIONS
    if "reasons" in expect:
        assert [d.reason.name for d in result.decisions] == expect["reasons"]
    if "msgs" in expect:
        assert [list(d.msg) if d.msg else None for d in result.decisions] == expect["msgs"]
    if "events" in expect:
        check_events(scenario, result)
    if "credits" in expect:
        assert result.credits == expect["credits"]
    if "host_frames_bad" in expect:
        assert [f.fcs_bad for f in result.host_frames] == expect["host_frames_bad"]
    if "at_most_credits" in expect:
        commits = Counter(d.entry for d in result.decisions if d.outcome is Outcome.COMMIT)
        for entry, count in commits.items():
            assert count <= scenario.image.rules.rules[entry].credits
    if scenario.feed is not None:
        check_synthetic(scenario, result)


def check_bookkeeping(result: golden.Result) -> None:
    """The counters and records agree with the decisions."""
    reasons = Counter(d.reason for d in result.decisions)
    reasons.update(e.reason for e in result.events)
    for reason in Reason:
        if reason not in (Reason.FIRED, Reason.LOG_DROP):
            assert result.counters[reason] == reasons[reason], reason.name
    sent = [d for d in result.decisions if d.outcome is not Outcome.SUPPRESS]
    assert result.counters[Reason.FIRED] == len(sent)
    assert len(result.records) == len(result.decisions) + len(result.events)


def check_slacks(result: golden.Result) -> None:
    """Each slack agrees with the reason: a wrong slack would mislead the RTL comparison."""
    for d in result.decisions:
        if d.busy_slack is not None:
            assert (d.reason is Reason.BUSY) == (d.busy_slack <= 0), d
        if d.deadline_slack is not None and d.reason is not Reason.BUSY:
            assert (d.reason is Reason.DEADLINE) == (d.deadline_slack < 0), d


@pytest.mark.parametrize("name", list(SPECS))
def test_scenario(name: str) -> None:
    scenario, result = scenario_run(name)
    check_expectations(scenario, result)
    check_orders(scenario.image, result)
    check_bookkeeping(result)
    check_slacks(result)


def test_an_unknown_expectation_is_not_silently_passed() -> None:
    scenario, result = scenario_run("kill_switch")
    with pytest.raises(AssertionError):
        check_expectations(replace(scenario, expect={"reason": []}), result)


def test_a_capture_scenario_runs_on_a_capture(tmp_path: Path) -> None:
    built = synth.build(synth.Config(seed=5, events=3000, instruments=4))
    records = [
        pcap.Record(i * 1000, frame(p, golden.FeedImage()).data)
        for i, p in enumerate(built.packets)
    ]
    pcap.write(tmp_path / "day.pcap", records)
    scenario = build(SPECS["capture_day"], tmp_path)
    result = golden.run(scenario.image, scenario.stream)
    check_expectations(scenario, result)
    check_orders(scenario.image, result)
    check_bookkeeping(result)
    assert {d.entry for d in result.decisions if d.outcome is Outcome.COMMIT} == {0, 1}


def test_a_capture_scenario_without_a_capture_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TESTDATA_DIR", str(tmp_path))
    with pytest.raises(pytest.skip.Exception):
        scenario_run.__wrapped__("capture_day")


def test_every_scenario_names_its_tier_and_is_listed_once() -> None:
    assert len(SPECS) == len(specs())
    assert {s["tier"] for s in SPECS.values()} == {"T0", "T2"}


# The image, the stream and the decisions

IMAGE: dict[str, Any] = {
    "flows": [{"flow": 0, "seq": 5, "token": 9}],
    "globals": {"arm_all": True, "deadline_margin": 3, "max_outstanding": 4},
    "rules": [
        {
            "name": "r",
            "order_book_id": 7,
            "types": "AP",
            "price_max": 500,
            "mode": "confirmed",
            "credits": 6,
            "order": {"side": "B", "quantity": 2, "price": 100},
        }
    ],
}


def test_an_image_loads_from_yaml_and_reaches_the_card(tmp_path: Path) -> None:
    path = tmp_path / "image.yaml"
    path.write_text(yaml.safe_dump(IMAGE))
    image = golden.load_image(path)
    assert image == TableImage.from_dict(IMAGE)
    card = MockNic(flows=2, t2t=True)
    t2t = golden.apply(image, card)
    cam = CamEntry.from_words(t2t.read_row(Table.CAM, 0, active=True))
    assert cam == CamEntry(7, 0, 0)
    rule = Rule.from_words(t2t.read_row(Table.RULES, 0, active=True))
    assert (rule.type_mask, rule.price_max) == (0b10001, 500)
    assert t2t.read_row(Table.HEADERS, 0, active=True)[12] > 48
    assert t2t.credit(0) == 6
    assert t2t.regs.read_field("flow_mode", "confirmed", index=0) == 1
    assert t2t.regs.read_field("ctrl", "arm_all") == 1
    assert t2t.regs.read_field("ctrl", "deadline_margin") == 3
    assert t2t.regs.read_field("limits", "max_outstanding") == 4
    assert card.flow_table.owned(0) is not None


@pytest.mark.parametrize(
    "bad",
    [
        {"flow": []},
        {"flows": [{"flow": 0, "sequence": 1}]},
        {"flows": [{"flow": "0"}]},
        {"feed": {"port": 0, "group": 1}},
        {"preempt": "false"},
    ],
)
def test_a_misspelt_image_is_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(golden.GoldenError):
        TableImage.from_dict({**IMAGE, **bad})


def test_an_image_the_card_cannot_run_is_refused() -> None:
    with pytest.raises(golden.GoldenError, match="not up"):
        golden.run(TableImage.from_dict({**IMAGE, "flows": []}), [])
    with pytest.raises(golden.GoldenError, match="listens on port 0"):
        golden.run(TableImage.from_dict({**IMAGE, "feed": {"port": 1}}), [])


def test_feed_on_the_second_port() -> None:
    image = TableImage.from_dict({**IMAGE, "feed": {"port": 1}})
    packet = Packet("S", 40, (message("add", {}),))
    result = golden.run(image, [frame(packet, image.feed)], feed_port=1)
    assert result.decisions[0].msg == (40, 0)


def test_decisions_name_their_message_and_carry_the_frame_sent() -> None:
    image = TableImage.from_dict(IMAGE)
    other = message("add", {"order_book_id": 99})
    packet = Packet("S", 40, (other, message("add", {}), message("trade", {"trade_price": 501})))
    result = golden.run(image, [frame(packet, image.feed), golden.Wait(100), golden.Fire(0)])
    missed, committed, fired = result.decisions  # the miss is logged before the commit
    assert missed == Decision((42, 2), 0, Outcome.SUPPRESS, Reason.RULE_MISS, None)
    assert (committed.msg, committed.outcome) == ((41, 1), Outcome.COMMIT)
    assert (fired.msg, fired.outcome, fired.fcs_bad) == (None, Outcome.COMMIT, False)
    assert committed.order is not None and fired.order is not None
    assert parse_segment(fired.order).seq == 5 + len(parse_segment(committed.order).payload)
    check_orders(image, result)


def test_decisions_give_their_distance_from_the_timing_boundaries() -> None:
    image = TableImage.from_dict(IMAGE)  # confirmed, deadline_margin 3
    add = message("add", {})
    one = frame(Packet("S", 1, (add, add)), image.feed)
    result = golden.run(image, [one, golden.Wait(100), golden.Fire(0)])
    busy, committed, fired = result.decisions
    assert committed.order is not None
    hold = (len(committed.order) + 7) // 8 + 2  # a trigger's fire to its last BUSY cycle
    poisonable = (len(committed.order) + 7) // 8 - 1  # fire to the emitter's last beat
    verdict = (len(one.data) + 4 - 1) // 8 + 7
    price_at = 14 + 20 + 8 + 20 + 2 + 30 + 4 - 1  # the last byte of the first price
    first, second = (price_at // 8 + 5, (price_at + 2 + len(add)) // 8 + 5)
    slack = first + poisonable - verdict - 3
    assert (committed.busy_slack, committed.deadline_slack) == (None, slack)
    assert busy.reason is Reason.BUSY
    assert (busy.busy_slack, busy.deadline_slack) == (
        second - 1 - (first + hold),
        second + poisonable - verdict - 3,
    )
    line = -(-(len(one.data) + 24) // 8)
    assert (fired.busy_slack, fired.deadline_slack) == (line + 100 - (first + hold), None)


def test_extra_delay_moves_fire_across_the_deadline() -> None:
    case, base = scenario_run("deadline_one_cycle_late")
    delay = 1
    shifted = golden.run(case.image, case.stream, extra_delay=lambda a, b: delay)
    assert shifted.records[0].fire == base.records[0].fire + delay
    assert base.records[0].reason is Reason.DEADLINE
    assert shifted.records[0].reason is Reason.COMMITTED


def test_a_stop_before_the_line_gates_has_no_distance() -> None:
    result = golden.run(TableImage.from_dict(IMAGE), [golden.Kill(), golden.Fire(0)])
    (stopped,) = result.decisions
    assert (stopped.busy_slack, stopped.deadline_slack) == (None, None)


def test_a_host_frame_is_cut_only_when_the_image_allows_it() -> None:
    with pytest.raises(golden.GoldenError, match="preempt"):
        golden.run(TableImage.from_dict(IMAGE), [golden.HostSend(0, cut=True)])


def test_a_timed_cut_overlaps_rx_without_moving_the_trigger() -> None:
    image = TableImage.from_dict({**IMAGE, "preempt": True})
    add = frame(Packet("S", 1, (message("add", {}),)), image.feed)
    cut = golden.HostSend(0, cut=True, at=113)
    result = golden.run(
        image, [cut, replace(add, at=100), golden.HostSend(0, at=200), golden.Fire(0)]
    )
    assert [r.sof for r in result.records] == [100, 200]
    first, second = result.host_frames
    assert first == golden.HostFrame(cut.frame(image), True, 0)
    assert not second.fcs_bad and second.after == 1
    check_orders(image, result)


def test_a_hot_frame_missed_on_the_wire_is_caught() -> None:
    session = golden._Run(TableImage.from_dict(IMAGE))
    session.step(golden.Fire(0))
    session.hot.clear()
    with pytest.raises(AssertionError, match="missed"):
        session.finish()


def test_records_outlast_the_log_ring() -> None:
    image = TableImage.from_dict(IMAGE)
    stream: list[golden.Event] = [golden.Fire(0), golden.Kill()]
    result = golden.run(image, stream + [golden.Fire(0)] * 200)
    assert len(result.records) == len(result.decisions) == 201
    assert result.counters[Reason.LOG_DROP] == 201 - 128


def test_a_capture_plays_back_to_back_or_at_its_own_times(tmp_path: Path) -> None:
    image = TableImage.from_dict({**IMAGE, "globals": {"arm_all": True, "hb_timeout": 1000}})
    data = frame(Packet("S", 1, (message("add", {}),)), image.feed).data
    path = tmp_path / "feed.pcap"
    pcap.write(path, [pcap.Record(10**9, data), pcap.Record(10**9 + 1_000_000, data)])
    packed = list(golden.pcap_stream(path))
    timed = list(golden.pcap_stream(path, timed=True))
    assert [f.at for f in packed] == [None, None]
    assert [f.at for f in timed] == [0, round(golden.CLOCK_HZ / 1000)]
    assert list(golden.pcap_stream(path, limit=1)) == packed[:1]
    # The gap of a millisecond is past the watchdog's 1000 cycles; back to back is not.
    assert golden.run(image, packed).events[0].reason is Reason.MOLD_DUPLICATE
    assert golden.run(image, timed).events[0].reason is Reason.WATCHDOG


def test_the_same_scenario_gives_the_same_result_twice() -> None:
    scenario = build(SPECS["synth_packed"])
    first = golden.run(scenario.image, scenario.stream)
    assert golden.run(scenario.image, build(SPECS["synth_packed"]).stream) == first
