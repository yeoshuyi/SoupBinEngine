"""cocotb tests for flow_table against a cycle-by-cycle model of every flow.

Random traffic: host writes (refused while the FPGA owns the flow, except ACK), owner flips asked
for while frames of the flow are in progress (they must wait for the frame's end), frames that end
committed or with an error, lookups by 4-tuple and reads. Counters run in binary, ASCII decimal and
ASCII hex, near their wrap. Every cycle the reads, the state for stamping, the counter's bytes, the
lookup, the pending flips, the refusals, which flows are the card's (enabled and handed over) and
every flow's key must match the model.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from tb.runner import run

N = 4
F_LOCAL_IP, F_REMOTE_IP, F_PORTS, F_SEQ, F_ACK, F_IP_ID, F_CTR, F_CTR_CFG, F_ENABLE = range(9)
BIN, DEC, HEX = 0, 1, 2


@dataclass
class Flow:
    enable: int = 0
    fpga: int = 0
    local_ip: int = 0
    remote_ip: int = 0
    local_port: int = 0
    remote_port: int = 0
    seq: int = 0
    ack: int = 0
    ip_id: int = 0
    ctr: int = 0
    cfg: int = 0  # ctr_cfg_t, 48 bits: fmt width offset type_en type_off type_val
    wrapped: int = 0
    busy: bool = False
    pending: bool = False
    want: int = 0

    @property
    def fmt(self) -> int:
        return self.cfg >> 46 & 3

    @property
    def width(self) -> int:
        return self.cfg >> 41 & 0x1F

    def key(self) -> int:
        return self.local_ip << 64 | self.remote_ip << 32 | self.local_port << 16 | self.remote_port

    def packed(self) -> int:
        v = 0
        for value, bits in (
            (self.enable, 1), (self.fpga, 1), (self.key(), 96), (self.seq, 32), (self.ack, 32),
            (self.ip_id, 16), (self.ctr, 64), (self.cfg, 48), (self.wrapped, 1),
        ):  # fmt: skip
            v = v << bits | value
        return v

    def ctr_bytes(self) -> int:
        out = 0
        for i in range(min(self.width, 16)):
            if self.fmt == BIN:
                b = self.ctr >> (8 * i) & 0xFF if i < 8 else 0
            else:
                d = self.ctr >> (4 * i) & 0xF
                b = 0x30 + d if d < 10 else 0x41 + d - 10
            out |= b << (8 * i)
        return out

    def step(self) -> None:
        v, carry = self.ctr, 1
        if self.fmt == BIN:
            for i in range(min(8 * self.width, 64)):
                bit = v >> i & 1
                v = v & ~(1 << i) | ((bit ^ carry) << i)
                carry &= bit
        else:
            top = 9 if self.fmt == DEC else 15
            for i in range(min(self.width, 16)):
                d = v >> (4 * i) & 0xF
                if carry:
                    v = v & ~(0xF << (4 * i)) | ((0 if d == top else (d + 1) & 0xF) << (4 * i))
                carry = carry and d == top
        self.ctr = v
        if carry:
            self.wrapped = 1


LAYOUT = (
    ("enable", 1), ("fpga", 1), ("key", 96), ("seq", 32), ("ack", 32), ("ip_id", 16),
    ("ctr", 64), ("cfg", 48), ("wrapped", 1),
)  # fmt: skip


def unpack(v: int) -> dict[str, int]:
    out = {}
    for name, bits in reversed(LAYOUT):
        out[name] = v & ((1 << bits) - 1)
        v >>= bits
    return {k: out[k] for k, _ in LAYOUT if out[k] != 0}


@dataclass
class Model:
    flows: list[Flow] = field(default_factory=lambda: [Flow() for _ in range(N)])
    refused: bool = False

    def lookup(self, key: int) -> tuple[bool, int]:
        for i, f in enumerate(self.flows):
            if f.enable and f.key() == key:
                return True, i
        return False, 0


def cfg_value(rng: random.Random) -> int:
    fmt = rng.choice([BIN, DEC, HEX])
    width = rng.choice([1, 2, 3, 8, 14, 16]) if fmt != BIN else rng.choice([1, 2, 4, 8])
    return fmt << 46 | width << 41 | rng.getrandbits(41)


def ctr_near_wrap(rng: random.Random, f: Flow) -> int:
    """A counter value a few steps from its last, in the flow's format."""
    if f.width == 0:
        return rng.getrandbits(64)
    if f.fmt == BIN:
        return (1 << (8 * min(f.width, 8))) - rng.randrange(1, 4)
    digit = 9 if f.fmt == DEC else 15
    v = 0
    for i in range(min(f.width, 16)):
        v |= digit << (4 * i)
    return max(v - rng.randrange(0, 3), 0)


@cocotb.test()
async def flows_match_the_model_under_random_traffic(dut: Any) -> None:
    rng = random.Random(31)
    Clock(dut.clk, 6206, unit="ps").start()
    for name in (
        "host_wr",
        "own_req",
        "frm_begin",
        "frm_end",
        "frm_commit",
        "frm_ctr_used",
        "frm_rst",
    ):
        getattr(dut, name).value = 0
    for name in (
        "host_wr_flow", "host_wr_field", "host_wr_value", "own_flow", "own_fpga", "rd_flow",
        "lk_key", "st_flow", "frm_begin_flow", "frm_end_flow", "frm_seq_adv",
    ):  # fmt: skip
        getattr(dut, name).value = 0
    dut.rst.value = 1
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    m = Model()
    frame: tuple[int, int] | None = None  # (flow, cycles left)
    seen = {"refused": 0, "flips_waited": 0, "wraps": 0, "commits": 0, "errors": 0, "hits": 0}
    seen["frame_resets"] = seen["owned"] = 0
    for cycle in range(20000):
        # ---- this cycle's inputs
        fl = fld = val = of = target = bf = ff = 0
        wr = rng.random() < 0.2
        if wr:
            fl, fld = rng.randrange(N), rng.randrange(9)
            if fld == F_CTR_CFG:
                val = cfg_value(rng)
            elif fld == F_CTR:
                val = ctr_near_wrap(rng, m.flows[fl]) if rng.random() < 0.6 else rng.getrandbits(64)
            elif fld == F_ENABLE:
                val = int(rng.random() < 0.8)
            elif fld in (F_LOCAL_IP, F_REMOTE_IP, F_PORTS):
                val = rng.randrange(4)  # few distinct keys, so lookups hit and collide
            else:
                val = rng.getrandbits(64)
            dut.host_wr_flow.value, dut.host_wr_field.value, dut.host_wr_value.value = fl, fld, val
        dut.host_wr.value = int(wr)
        own = rng.random() < 0.05
        if own:
            of, target = rng.randrange(N), int(rng.random() < 0.6)
            dut.own_flow.value, dut.own_fpga.value = of, target
        dut.own_req.value = int(own)
        begin = end = False
        commit = ctr_used = False
        adv = 0
        # A reset of the datapath alone abandons the frame in progress: no end comes for it.
        frm_rst = frame is not None and rng.random() < 0.03
        if frm_rst:
            frame = None
            seen["frame_resets"] += 1
        if frame is not None:
            ff, left = frame
            if left == 0:
                end = True
                commit = rng.random() < 0.8
                ctr_used = rng.random() < 0.5
                adv = rng.choice([0, 1, rng.randrange(1, 1500)])
                dut.frm_end_flow.value, dut.frm_seq_adv.value = ff, adv
                frame = None
            else:
                frame = (ff, left - 1)
        if frame is None and not frm_rst and rng.random() < 0.3:
            bf = rng.randrange(N)
            begin = True
            dut.frm_begin_flow.value = bf
            frame = (bf, rng.randrange(0, 6))
        dut.frm_begin.value, dut.frm_end.value = int(begin), int(end)
        dut.frm_commit.value, dut.frm_ctr_used.value = int(commit), int(ctr_used)
        dut.frm_rst.value = int(frm_rst)
        rd, st = rng.randrange(N), rng.randrange(N)
        dut.rd_flow.value, dut.st_flow.value = rd, st
        if rng.random() < 0.5:
            key = m.flows[rng.randrange(N)].key()
        else:
            key = rng.randrange(4) << 64 | rng.randrange(4) << 32 | rng.randrange(4) << 16
        dut.lk_key.value = key
        await Timer(1, unit="ns")
        # ---- combinational outputs, from the state before this cycle's edge
        for f_i, name in ((rd, "rd"), (st, "st")):
            got, want = int(getattr(dut, name).value), m.flows[f_i].packed()
            assert got == want, (cycle, name, f_i, unpack(got), unpack(want))
        assert int(dut.st_ctr.value) == m.flows[st].ctr_bytes(), cycle
        owned = sum((f.enable & f.fpga) << i for i, f in enumerate(m.flows))
        assert int(dut.owned.value) == owned, (cycle, owned)
        keys = sum(f.key() << (96 * i) for i, f in enumerate(m.flows))
        assert int(dut.keys.value) == keys, cycle
        seen["owned"] += bool(owned)
        hit, idx = m.lookup(key)
        assert bool(int(dut.lk_hit.value)) == hit and (not hit or int(dut.lk_flow.value) == idx)
        seen["hits"] += hit
        pend = sum(int(f.pending) << i for i, f in enumerate(m.flows))
        assert int(dut.own_pending.value) == pend, (cycle, pend)
        assert bool(int(dut.host_refused.value)) == m.refused, cycle
        # ---- the model's edge, in the RTL's order
        old_fpga = [f.fpga for f in m.flows]
        old_busy = [f.busy for f in m.flows]
        old_pending = [f.pending for f in m.flows]
        if own:
            m.flows[of].want = target
            if m.flows[of].fpga != target:
                m.flows[of].pending = True
        for i, f in enumerate(m.flows):
            if (
                old_pending[i]
                and not old_busy[i]
                and not (begin and bf == i)
                and not (own and of == i)
            ):
                f.fpga = f.want
                f.pending = False
            elif old_pending[i] and old_busy[i]:
                seen["flips_waited"] += 1
        if end:
            f = m.flows[ff]
            f.busy = False
            if commit:
                f.seq = (f.seq + adv) & 0xFFFFFFFF
                f.ip_id = (f.ip_id + 1) & 0xFFFF
                if ctr_used:
                    before = f.wrapped
                    f.step()
                    seen["wraps"] += f.wrapped and not before
                seen["commits"] += 1
            else:
                seen["errors"] += 1
        if begin:
            m.flows[bf].busy = True
        if frm_rst:
            for f in m.flows:
                f.busy = False
        m.refused = False
        if wr:
            f = m.flows[fl]
            if old_fpga[fl] and fld != F_ACK:
                m.refused = True
                seen["refused"] += 1
            elif fld == F_LOCAL_IP:
                f.local_ip = val & 0xFFFFFFFF
            elif fld == F_REMOTE_IP:
                f.remote_ip = val & 0xFFFFFFFF
            elif fld == F_PORTS:
                f.local_port, f.remote_port = val >> 16 & 0xFFFF, val & 0xFFFF
            elif fld == F_SEQ:
                f.seq = val & 0xFFFFFFFF
            elif fld == F_ACK:
                f.ack = val & 0xFFFFFFFF
            elif fld == F_IP_ID:
                f.ip_id = val & 0xFFFF
            elif fld == F_CTR:
                f.ctr, f.wrapped = val, 0
            elif fld == F_CTR_CFG:
                f.cfg = val & ((1 << 48) - 1)
            elif fld == F_ENABLE:
                f.enable = val & 1
        await FallingEdge(dut.clk)
    assert min(seen.values()) >= 20, seen


def test_flow_table() -> None:
    run("flow_table", __file__)
