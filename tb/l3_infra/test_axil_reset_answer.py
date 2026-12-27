"""cocotb tests for axil_reset_answer: random accesses through it while the slave is reset at
random, checked cycle by cycle against a model.

The master has one access at a time and holds each valid until its ready, as axil_cdc's m_axil
side does; AW and W start independently here, so a reset also finds half a write taken. The slave
takes and answers after random times, keeps its readies going during its reset, and sometimes
shows a response that nothing is waiting for. Inputs change just after a rising edge and outputs
are read once the cycle has settled.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, ReadOnly, RisingEdge

from tb.runner import run

OKAY, SLVERR, DECERR = 0, 2, 3
CHANNELS = ("aw", "w", "ar")
PAYLOADS = {"aw": ("awaddr",), "w": ("wdata", "wstrb"), "ar": ("araddr",)}
WIDTHS = {"awaddr": 20, "wdata": 32, "wstrb": 4, "araddr": 20}


@dataclass
class Access:
    write: bool
    payload: dict[str, int]
    offered: set[str] = field(default_factory=set)  # channels whose valid is up
    taken: set[str] = field(default_factory=set)
    cut: bool = False
    response: tuple[int, int] | None = None  # (resp, rdata) once shown to the master
    cut_at: int = 0  # the first reset cycle that found it taken
    whole_at: int = 0  # the cycle of its last request handshake

    @property
    def channels(self) -> tuple[str, ...]:
        return ("aw", "w") if self.write else ("ar",)

    @property
    def whole(self) -> bool:
        return self.taken == set(self.channels)


class Slave:
    """A register block that drops all it holds on slv_rst."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.taken: set[str] = set()
        self.responding: str | None = None  # "b" or "r"
        self.wait = 0

    def drive(self, dut: Any, idle: bool) -> tuple[int, int]:
        for c in CHANNELS:
            getattr(dut, f"m_axil_{c}ready").value = int(self.rng.random() < 0.6)
        for kind, needs in (("b", {"aw", "w"}), ("r", {"ar"})):
            if self.responding is None and needs <= self.taken:
                if self.wait:
                    self.wait -= 1
                else:
                    self.responding = kind
        shown = self.responding
        if shown is None and idle and self.rng.random() < 0.05:
            shown = self.rng.choice("br")  # nothing asked for this one
        resp = self.rng.choice([OKAY, OKAY, SLVERR, DECERR])
        rdata = self.rng.getrandbits(32)
        dut.m_axil_bvalid.value = int(shown == "b")
        dut.m_axil_rvalid.value = int(shown == "r")
        dut.m_axil_bresp.value = dut.m_axil_rresp.value = resp
        dut.m_axil_rdata.value = rdata
        return resp, rdata

    def edge(self, handshakes: set[str], reset: bool) -> None:
        if self.responding:  # its readies are tied high
            self.responding = None
            self.taken.clear()
        if handshakes and not self.taken:
            self.wait = self.rng.choice([0, 0, 1, 3, 8])
        self.taken |= handshakes
        if reset:
            self.taken.clear()
            self.responding = None


async def traffic(dut: Any, seed: int, stalls: bool, cycles: int) -> Counter[str]:
    rng = random.Random(seed)
    slave = Slave(rng)
    seen: Counter[str] = Counter()
    access: Access | None = None
    reset_left = 0

    Clock(dut.clk, 6206, unit="ps").start()
    for name in ("s_axil_awvalid", "s_axil_wvalid", "s_axil_arvalid", "slv_rst"):
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 3)

    for cycle in range(cycles):
        await RisingEdge(dut.clk)
        clear = rng.random() < 0.003  # the master's reset: the access is forgotten
        if reset_left == 0 and rng.random() < 0.08:
            reset_left = rng.choice([1, 1, 2, 4, 20])
        reset = reset_left > 0
        reset_left -= reset
        dut.rst.value = int(clear)
        dut.slv_rst.value = int(reset)

        if access is None and rng.random() < 0.6:
            write = rng.random() < 0.5
            names = PAYLOADS["aw"] + PAYLOADS["w"] if write else PAYLOADS["ar"]
            access = Access(write, {n: rng.getrandbits(WIDTHS[n]) for n in names})
        for c in CHANNELS:
            if access and c in access.channels and c not in access.taken and rng.random() < 0.5:
                access.offered.add(c)
            up = access is not None and c in access.offered
            getattr(dut, f"s_axil_{c}valid").value = int(up)
            for n in PAYLOADS[c]:
                if access and n in access.payload:
                    getattr(dut, f"s_axil_{n}").value = access.payload[n]
        for c in "br":
            getattr(dut, f"s_axil_{c}ready").value = int(not stalls or rng.random() < 0.4)
        resp, rdata = slave.drive(dut, idle=access is None)

        await ReadOnly()

        def sig(name: str) -> int:
            return int(getattr(dut, name).value)

        closed = reset or bool(access and access.cut)
        taken = access.taken if access else set()
        for c in CHANNELS:
            valid, ready = sig(f"s_axil_{c}valid"), sig(f"s_axil_{c}ready")
            assert sig(f"m_axil_{c}valid") == (valid and not closed), f"{cycle}: {c}valid"
            if closed:
                other = {"aw": "w", "w": "aw"}.get(c)
                assert ready == (other in taken and c not in taken), f"{cycle}: {c}ready"
            else:
                assert ready == sig(f"m_axil_{c}ready"), f"{cycle}: {c}ready"
            for n in PAYLOADS[c]:
                assert sig(f"m_axil_{n}") == sig(f"s_axil_{n}"), f"{cycle}: {n}"

        # the response: none, the module's own, the one already shown, or the slave's at once
        want: tuple[int, int] | None = None
        if access and access.whole:
            kind = "b" if access.write else "r"
            if access.cut:
                want = (SLVERR, 0)
                first = max(access.cut_at, access.whole_at) + 1
                if access.response is None:
                    assert cycle == first, f"{cycle}: a cut access answers at {first}"
            elif access.response:
                want = access.response
            elif not reset and sig(f"m_axil_{kind}valid"):
                want = (resp, rdata)
        assert sig("s_axil_bvalid") == bool(want and access and access.write), f"{cycle}: bvalid"
        assert sig("s_axil_rvalid") == bool(want and access and not access.write), f"{cycle}"
        done = False
        if access and want:
            if access.write:
                assert sig("s_axil_bresp") == want[0], f"{cycle}: bresp"
                done = bool(sig("s_axil_bready"))
            else:
                assert (sig("s_axil_rresp"), sig("s_axil_rdata")) == want, f"{cycle}: R"
                done = bool(sig("s_axil_rready"))
            if access.response and reset:
                seen["held through a reset"] += 1
            access.response = want

        # what the next edge does
        handshakes = {c for c in CHANNELS if sig(f"s_axil_{c}valid") and sig(f"s_axil_{c}ready")}
        slave.edge(
            {c for c in CHANNELS if sig(f"m_axil_{c}valid") and sig(f"m_axil_{c}ready")}, reset
        )
        if access:
            if reset and access.taken and access.response is None and not access.cut:
                access.cut, access.cut_at = True, cycle
                if not access.whole:
                    seen[f"cut with only {min(access.taken)}"] += 1
            access.taken |= handshakes
            access.offered -= handshakes
            if handshakes and access.whole:
                access.whole_at = cycle
            if done:
                kind = "write" if access.write else "read"
                seen[f"{kind} {'cut' if access.cut else 'answered'}"] += 1
                access = None
            elif clear:
                seen["cleared"] += 1
                access = None
        if clear:
            slave.taken.clear()
            slave.responding = None
    return seen


@cocotb.test()
@cocotb.parametrize(stalls=[False, True])
async def every_access_taken_gets_exactly_one_answer(dut: Any, stalls: bool) -> None:
    """With the response readies tied high, as axil_cdc's are, and stalling."""
    seen = await traffic(dut, seed=37 + stalls, stalls=stalls, cycles=20_000)
    dut._log.info("seen: %s", dict(seen))
    cases = ["write answered", "read answered", "write cut", "read cut", "cleared"]
    cases += ["cut with only aw", "cut with only w"]
    cases += ["held through a reset"] if stalls else []
    for case in cases:
        assert seen[case] > 20, case


def test_axil_reset_answer() -> None:
    run("axil_reset_answer", __file__)
