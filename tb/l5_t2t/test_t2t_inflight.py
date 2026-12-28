"""cocotb tests for t2t_inflight: BUSY's first and last cycle against the card model's order_end,
the end reasons in the model's priority, a host fire that meets a trigger decision, the commit or
poison of the port's feedback, and the cycles the poison level changes in."""

from __future__ import annotations

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly

from sw.hal.mock_t2t import GO_DELAY, busy_end, hot_tx_end, order_end
from sw.hal.t2t import MAX_FRAME, Reason
from tb.runner import run

PULSES = ("fire_wr", "host_take", "trig_decide", "trig_take", "rules_fail", "fcs_valid",
          "fcs_bad", "emit_last", "hot_tx_end", "hot_tx_poisoned")  # fmt: skip
FIELDS = ("entry", "flow", "sof", "line")
# len mod 8 of 0, 1, 4, 5 and 7, the shortest order frame and the longest
LENGTHS = (49, 56, 57, 60, 61, 171, 239, MAX_FRAME)


class Bench:
    """One cycle at a time, from a falling edge to the next: `cycle` sets the inputs, pulses all
    low but those given, and returns with the outputs of that cycle settled and checked."""

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.now = 0

    async def start(self) -> None:
        dut = self.dut
        Clock(dut.clk, 6.2, unit="ns").start()
        for name in PULSES:
            getattr(dut, name).value = 0
        for who in ("host", "trig"):
            for name in FIELDS:
                getattr(dut, f"{who}_{name}").value = 0
        dut.rst.value = 1
        await ClockCycles(dut.clk, 3)
        await FallingEdge(dut.clk)
        dut.rst.value = 0

    async def cycle(self, **inputs: int) -> None:
        dut = self.dut
        for name in PULSES:
            getattr(dut, name).value = inputs.pop(name, 0)
        for name, value in inputs.items():
            getattr(dut, name).value = value
        await ReadOnly()

    async def step(self) -> None:
        await FallingEdge(self.dut.clk)
        self.now += 1

    async def run(self, **inputs: int) -> None:
        await self.cycle(**inputs)
        await self.step()

    async def idle(self) -> None:
        for _ in range(100):
            await self.cycle()
            busy = int(self.dut.busy.value)
            await self.step()
            if not busy:
                return
        raise AssertionError("still busy")

    def out(self, name: str) -> int:
        return int(getattr(self.dut, name).value)


def take(
    who: str, entry: int = 5, flow: int = 1, sof: int = 1000, line: int = 23
) -> dict[str, int]:
    fields = dict(entry=entry, flow=flow, sof=sof, line=line)
    pulses = {f"{who}_take": 1} | ({"trig_decide": 1} if who == "trig" else {})
    return pulses | {f"{who}_{name}": value for name, value in fields.items()}


@cocotb.test()
async def busy_runs_from_the_cycle_after_the_take_to_the_later_of_line_and_end(dut: Any) -> None:
    """The model is BUSY for the fire's next order_end cycles. So is the card when the port's end
    comes at least a cycle before the model's last beat; a later end holds it to end + 1."""
    bench = Bench(dut)
    await bench.start()
    for who in ("host", "trig"):
        for length in LENGTHS:
            line = order_end(GO_DELAY if who == "trig" else 0, length)
            # the end as cycles after the model's last beat; -10 is one no port gives, far early
            for late in (-10, -1, 0, 1, 7):
                await bench.cycle(**take(who, line=line))
                assert not bench.out("busy"), "the take's own cycle"
                await bench.step()
                end, busy = max(1, line + late), []
                for after in range(1, line + 12):
                    await bench.cycle(hot_tx_end=int(after == end))
                    busy.append(bench.out("busy"))
                    await bench.step()
                last = max(line, end + 1)
                assert busy == [1] * last + [0] * (len(busy) - last), (who, length, late)
                assert (last == line) == (late <= -1), "the model's, only with an early end"


@cocotb.test()
async def busy_is_the_card_models_at_the_ports_quiet_line_end(dut: Any) -> None:
    """With hot_tx_end where the model has it, BUSY's last cycle is the model's busy_end, for both
    requesters and every length class."""
    bench = Bench(dut)
    await bench.start()
    for host, who in ((True, "host"), (False, "trig")):
        for length in LENGTHS:
            fire = 0 if host else GO_DELAY
            end, last = hot_tx_end(fire, length, host), busy_end(fire, length, host)
            await bench.run(**take(who, line=order_end(fire, length)))
            busy = []
            for after in range(1, last + 4):
                await bench.cycle(hot_tx_end=int(after == end))
                busy.append(bench.out("busy"))
                await bench.step()
            assert busy == [1] * last + [0] * 3, (who, length)


@cocotb.test()
async def a_take_gives_the_end_report_on_the_ports_last_beat(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()
    for who, entry, flow, sof in (("host", 63, 15, 1 << 40), ("trig", 2, 3, 77)):
        for poisoned in (0, 1):
            await bench.run(**take(who, entry, flow, sof, 30))
            for _ in range(5):
                await bench.cycle()
                assert not bench.out("commit") and not bench.out("poison")
                await bench.step()
            # a good verdict, so that a trigger order commits
            await bench.run(fcs_valid=1)
            await bench.cycle(hot_tx_end=1, hot_tx_poisoned=poisoned)
            assert (bench.out("commit"), bench.out("poison")) == (1 - poisoned, poisoned)
            want = Reason.BAD_TEMPLATE if poisoned else Reason.COMMITTED
            got = [bench.out(n) for n in ("end_entry", "end_flow", "end_sof", "end_order_end")]
            assert (bench.out("end_reason"), got) == (want, [entry, flow, sof, 30])
            await bench.step()
            # no order in flight: a port's stray end is nothing
            await bench.cycle(hot_tx_end=1, hot_tx_poisoned=poisoned)
            assert not bench.out("commit") and not bench.out("poison")
            await bench.step()
            await bench.idle()


@cocotb.test()
async def the_end_reason_has_the_models_priority(dut: Any) -> None:
    """POISON_RULE, then POISON_FCS, then the stamper's BAD_TEMPLATE."""
    bench = Bench(dut)
    await bench.start()
    for rules in (0, 1):
        for verdict in ("good", "bad", "none", "late"):
            await bench.run(**take("trig"))
            await bench.run(rules_fail=rules)
            if verdict in ("good", "bad"):
                await bench.run(fcs_valid=1, fcs_bad=int(verdict == "bad"))
            await bench.run(emit_last=1)
            if verdict == "late":  # the frame has left poisoned: a good verdict changes nothing
                await bench.run(fcs_valid=1)
            await bench.cycle(hot_tx_end=1, hot_tx_poisoned=1)
            if rules:
                want = Reason.POISON_RULE
            else:
                want = Reason.BAD_TEMPLATE if verdict == "good" else Reason.POISON_FCS
            assert bench.out("end_reason") == want, (rules, verdict)
            await bench.step()
            await bench.idle()
    # the stamper's poison of a host order, whatever the feed does
    await bench.run(**take("host"))
    await bench.run(rules_fail=1, fcs_valid=1, fcs_bad=1)
    await bench.cycle(hot_tx_end=1, hot_tx_poisoned=1)
    assert bench.out("end_reason") == Reason.BAD_TEMPLATE


@cocotb.test()
async def a_trigger_order_is_poisoned_until_a_good_verdict(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()

    async def levels(cycles: list[dict[str, int]]) -> list[int]:
        """tx_poison in each of these cycles, then the order is ended."""
        seen = []
        for inputs in cycles:
            await bench.cycle(**inputs)
            seen.append(bench.out("tx_poison"))
            await bench.step()
        await bench.run(hot_tx_end=1)
        await bench.idle()
        return seen

    quiet: dict[str, int] = {}
    good, bad = {"fcs_valid": 1}, {"fcs_valid": 1, "fcs_bad": 1}
    miss = {"rules_fail": 1}
    # 1 from the cycle after the take; 0 from the cycle after a good verdict, and it stays
    want = [0, 1, 1, 1, 0, 0]
    assert await levels([take("trig"), quiet, quiet, good, quiet, quiet]) == want
    # only the first verdict from the take on counts; fcs_bad without fcs_valid is no verdict
    assert await levels([take("trig"), good, bad, quiet]) == [0, 1, 0, 0]
    assert await levels([take("trig"), {"fcs_bad": 1}, bad, good, quiet]) == [0, 1, 1, 1, 1]
    # a verdict in the take's cycle is the order's own: the frame before's comes long before
    # (the first level is the one the order before left)
    assert await levels([take("trig") | good, quiet, quiet]) == [1, 0, 0]
    assert await levels([take("trig") | bad, good, quiet]) == [0, 1, 1]
    assert await levels([take("trig") | good | miss, quiet]) == [1, 1]
    # a rules fail, before, with or after the verdict, or in the take's cycle
    assert await levels([take("trig"), miss, good, quiet]) == [1, 1, 1, 1]
    assert await levels([take("trig"), good | miss, quiet]) == [1, 1, 1]
    assert await levels([take("trig"), good, miss, quiet]) == [1, 1, 0, 1]
    assert await levels([take("trig") | miss, good, quiet]) == [1, 1, 1]
    # frozen once the last beat is taken, also against a verdict in that very cycle
    assert await levels([take("trig"), {"emit_last": 1} | good, quiet, good]) == [1, 1, 1, 1]
    assert await levels([take("trig"), good, {"emit_last": 1}, miss, quiet]) == [1, 1, 0, 0, 0]
    # a host order is never poisoned here
    assert await levels([take("host"), miss | bad, quiet]) == [0, 0, 0]
    # nor is it left poisoned by the order before
    await levels([take("trig"), bad])
    assert await levels([take("host"), quiet]) == [1, 0]


@cocotb.test()
async def a_host_fire_meeting_a_trigger_decision_waits_a_cycle(dut: Any) -> None:
    bench = Bench(dut)
    await bench.start()

    async def host(cycles: list[dict[str, int]]) -> list[int]:
        seen = []
        for inputs in cycles:
            await bench.cycle(**inputs)
            seen.append(bench.out("host_fire"))
            await bench.step()
        return seen

    wr, decide = {"fire_wr": 1}, {"trig_decide": 1}
    quiet: dict[str, int] = {}
    assert await host([wr, quiet]) == [1, 0]
    assert await host([wr | decide, quiet, quiet]) == [0, 1, 0]
    assert await host([decide, wr, quiet]) == [0, 1, 0]
    # the trigger does not decide twice in a row, but the fire would wait it out
    assert await host([wr | decide, decide, quiet, quiet]) == [0, 0, 1, 0]
    # the trigger's order goes: the host fire is decided a cycle later, and finds it BUSY
    assert await host([wr | take("trig")]) == [0]
    await bench.cycle()
    assert bench.out("host_fire") and bench.out("busy")
    await bench.step()
    # rst drops a waiting fire
    await bench.run(hot_tx_end=1)
    await bench.idle()
    await bench.run(**wr, **decide)
    dut.rst.value = 1
    await bench.run()
    dut.rst.value = 0
    assert await host([quiet, quiet]) == [0, 0]


def test_t2t_inflight() -> None:
    run("t2t_inflight", __file__)
