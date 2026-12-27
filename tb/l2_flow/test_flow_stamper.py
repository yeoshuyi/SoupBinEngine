"""cocotb tests for flow_stamper on a flow_table (harness flow_stamper_table.sv).

The test plays the order port. Flows are set up by the host, some handed to the card, with an Order
Token of 14 ASCII digits at payload offset 4 of OUCH Enter Order ('O' at payload offset 3, after a
SoupBinTCP header). Then frames, in wire order and with back-pressure:
- host frames on owned flows, with zeros in the IP ID, SEQ, ACK and token and checksums computed
  that way; some carry the token, some are heartbeats;
- hot frames, already stamped from the flow's state, as the hot path would;
- resends: a frame that went out earlier on an owned flow, sent again with neither the stamp nor
  the hot bit, which must pass as it is, untracked, and move nothing;
- frames poisoned by their source, frames cut by a pre-emption (the MAC aborts them);
- frames of flows the host owns, and frames that fail the stamper's checks (a stranger's 4-tuple,
  IPv4 options, a message type other than 'O' with the token asked for), which must come out
  poisoned.
Every frame out must be what scapy builds with the expected values, and poisoned exactly when it
should be. A frame from the hot input that the card stamps must report its SEQ in one pulse, the
cycle after its first beat is taken; no other frame may. The flow table must hear of the first and
last beat of exactly the stamped and hot frames of owned flows. At the end each flow's state must be
the model's, and on every flow the SEQ and token of the frames that went out whole must run without
a gap and only go up.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from scapy.layers.inet import IP, TCP, IPOption_NOP
from scapy.layers.l2 import Ether

from tb.runner import run

N = 4
F_LOCAL_IP, F_REMOTE_IP, F_PORTS, F_SEQ, F_ACK, F_IP_ID, F_CTR, F_CTR_CFG, F_ENABLE = range(9)
DIGITS, CTR_OFF, TYPE_OFF = 14, 4, 3
# ctr_cfg_t: fmt[47:46] width[45:41] offset[40:25] type_en[24] type_off[23:8] type_val[7:0]
CFG = 1 << 46 | DIGITS << 41 | CTR_OFF << 25 | 1 << 24 | TYPE_OFF << 8 | ord("O")


@dataclass
class Flow:
    local_ip: str
    remote_ip: str
    local_port: int
    remote_port: int
    seq: int
    ack: int
    ip_id: int
    ctr: int  # the token's value, a decimal number
    owned: bool = False
    wire: list[tuple[int, int, int | None]] = field(default_factory=list)  # (seq, len, token)
    sent: list[bytes] = field(default_factory=list)  # the frames that went out whole


def ip_int(ip: str) -> int:
    return int.from_bytes(bytes(int(p) for p in ip.split(".")), "big")


def bcd(value: int) -> int:
    return sum(int(d) << (4 * i) for i, d in enumerate(reversed(str(value).rjust(DIGITS, "0"))))


def frame(
    f: Flow,
    payload: bytes,
    seq: int,
    ack: int,
    ip_id: int,
    flags: str = "PA",
    options: bool = False,
) -> bytes:
    ip = IP(src=f.local_ip, dst=f.remote_ip, id=ip_id)
    if options:
        ip.options = [IPOption_NOP()] * 4
    pkt = (
        Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02")
        / ip
        / TCP(sport=f.local_port, dport=f.remote_port, seq=seq, ack=ack, flags=flags, window=4096)
        / payload
    )
    return bytes(pkt)


def soup(rng: random.Random, kind: bytes, token: bytes) -> bytes:
    """A SoupBinTCP 'U' message carrying an OUCH message of type `kind`."""
    body = kind + token + rng.randbytes(rng.randrange(10, 40))
    return (len(body) + 1).to_bytes(2, "big") + b"U" + body


@cocotb.test()
async def owned_flows_stamped_and_advanced_only_by_whole_frames(dut: Any) -> None:
    rng = random.Random(32)
    Clock(dut.clk, 6206, unit="ps").start()
    for name in ("host_wr", "own_req", "s_axis_tvalid", "s_axis_tuser", "s_from0", "m_aborted"):
        getattr(dut, name).value = 0
    dut.m_axis_tready.value = 1
    out: list[tuple[bytes, bool]] = []
    starts: list[int] = []  # the cycle each frame's first beat was taken
    pulses: list[tuple[int, int]] = []  # (cycle, SEQ)
    begins: list[int] = []  # the cycles with frm_begin
    ends: list[int] = []  # the cycles with frm_end
    lasts: list[int] = []  # the cycle each frame's last beat was taken

    async def sink() -> None:
        data_out = b""
        cycle = 0
        while True:
            await FallingEdge(dut.clk)
            cycle += 1
            dut.m_axis_tready.value = int(rng.random() < 0.75)
            await Timer(1, unit="ns")
            if not int(dut.rst.value) and int(dut.m_seq_valid.value):
                pulses.append((cycle, int(dut.m_seq.value)))
            if int(dut.frm_begin.value):
                begins.append(cycle)
            if int(dut.frm_end.value):
                ends.append(cycle)
            if int(dut.m_axis_tvalid.value) and int(dut.m_axis_tready.value):
                if not data_out:
                    starts.append(cycle)
                keep = int(dut.m_axis_tkeep.value)
                raw = int(dut.m_axis_tdata.value).to_bytes(8, "little")
                data_out += bytes(b for i, b in enumerate(raw) if keep >> i & 1)
                if int(dut.m_axis_tlast.value):
                    out.append((data_out, bool(int(dut.m_axis_tuser.value))))
                    lasts.append(cycle)
                    data_out = b""

    cocotb.start_soon(sink())
    dut.rst.value = 1
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst.value = 0

    async def host_write(n: int, fld: int, value: int) -> None:
        dut.host_wr.value, dut.host_wr_flow.value = 1, n
        dut.host_wr_field.value, dut.host_wr_value.value = fld, value
        await FallingEdge(dut.clk)
        dut.host_wr.value = 0

    flows = []
    for n in range(N):
        f = Flow(
            f"10.0.0.{n + 1}", f"10.9.0.{n + 1}", 40000 + n, 9000 + n,
            rng.getrandbits(32), rng.getrandbits(32), rng.getrandbits(16), rng.randrange(10**9),
        )  # fmt: skip
        flows.append(f)
        for fld, value in (
            (F_LOCAL_IP, ip_int(f.local_ip)), (F_REMOTE_IP, ip_int(f.remote_ip)),
            (F_PORTS, f.local_port << 16 | f.remote_port), (F_SEQ, f.seq), (F_ACK, f.ack),
            (F_IP_ID, f.ip_id), (F_CTR, bcd(f.ctr)), (F_CTR_CFG, CFG), (F_ENABLE, 1),
        ):  # fmt: skip
            await host_write(n, fld, value)
        if n < 3:  # flows 0..2 go to the card; flow 3 stays with the host
            dut.own_req.value, dut.own_flow.value, dut.own_fpga.value = 1, n, 1
            await FallingEdge(dut.clk)
            dut.own_req.value = 0
            f.owned = True
    for _ in range(3):
        await FallingEdge(dut.clk)

    want: list[tuple[bytes, bool]] = []
    want_seq: list[tuple[int, int]] = []  # (frame, SEQ)
    tracked: list[int] = []  # the frames the flow table must hear of
    kinds = ("stamped", "hot", "resend", "poisoned", "aborted", "checks", "host_owned", "seq")
    seen = dict.fromkeys(kinds, 0)
    for _ in range(400):
        n = rng.randrange(N)
        f = flows[n]
        roll = rng.random()
        hot = f.owned and roll < 0.25
        resend = not hot and bool(f.sent) and rng.random() < 0.15
        with_token = rng.random() < 0.6
        token = str(f.ctr).rjust(DIGITS, "0").encode()
        kind, opts, stranger, corrupt = b"O", False, False, None
        if not hot and not resend and f.owned and rng.random() < 0.15:  # to poison
            what = rng.randrange(5)
            if what == 0:
                stranger = True
            elif what == 1:
                opts = True  # real IPv4 options: everything after them shifts
            elif what == 2:
                corrupt = (14, 0x46)  # an IHL of 6 alone: each check must work by itself
            elif what == 3:
                corrupt = (46, 0x60)  # a TCP data offset of 6 alone
            elif with_token:
                kind = b"X"
            else:
                stranger = True
        fin = rng.random() < 0.05
        flags = "FA" if fin else "PA"
        if resend:  # as stamped from an older state of the flow
            the_frame = expect = rng.choice(f.sent)
        elif hot or not f.owned:  # the frame goes as it is
            payload = soup(rng, b"O" if hot else b"H", token if hot else bytes(DIGITS))
            seq = f.seq if hot else rng.getrandbits(32)
            the_frame = frame(f, payload, seq, f.ack, f.ip_id if hot else 7, flags)
            expect = the_frame
        else:  # a host frame to stamp: zeros where the card writes, checksums computed that way
            payload = (
                soup(rng, kind, bytes(DIGITS)) if with_token else soup(rng, b"H", bytes(DIGITS))
            )
            src = Flow(**{**f.__dict__, "wire": []})
            if stranger:
                src.remote_port ^= 1
            the_frame = frame(src, payload, 0, 0, 0, flags, opts)
            stamped_payload = payload
            if with_token:
                stamped_payload = payload[:CTR_OFF] + token + payload[CTR_OFF + DIGITS :]
            expect = frame(src, stamped_payload, f.seq, f.ack, f.ip_id, flags, opts)
            if corrupt is not None:
                buf = bytearray(the_frame)
                buf[corrupt[0]] = corrupt[1]
                the_frame = bytes(buf)
        poison_src = rng.random() < 0.08
        abort = not hot and f.owned and rng.random() < 0.08
        bad_check = f.owned and not hot and (stranger or opts or kind != b"O" or bool(corrupt))
        out_poison = poison_src or bad_check
        whole = f.owned and not (resend or poison_src or bad_check or abort)
        if f.owned and not resend:
            tracked.append(len(want))
        # With IPv4 options the card's fixed offsets land inside the header: only the poison counts.
        want.append((b"" if opts or corrupt else expect, out_poison))
        from0 = hot or rng.random() < 0.5
        if from0 and not hot and not resend and f.owned:
            want_seq.append((len(want) - 1, f.seq))
            seen["seq"] += 1
        if whole:
            adv = len(payload) + int(fin)
            f.wire.append((f.seq, adv, f.ctr if with_token or hot else None))
            f.sent.append(expect)
            f.seq = (f.seq + adv) & 0xFFFFFFFF
            f.ip_id = (f.ip_id + 1) & 0xFFFF
            if with_token or hot:
                f.ctr += 1
        seen["stamped"] += f.owned and not hot and not resend
        seen["hot"] += hot
        seen["resend"] += resend
        seen["poisoned"] += poison_src
        seen["aborted"] += abort
        seen["checks"] += bad_check
        seen["host_owned"] += not f.owned
        stamp_hot = rng.random() < 0.5
        beats = [the_frame[k : k + 8] for k in range(0, len(the_frame), 8)]
        abort_at = rng.randrange(1, len(beats)) if abort else -1
        for k, data in enumerate(beats):
            while rng.random() < 0.1:
                dut.s_axis_tvalid.value = 0
                await FallingEdge(dut.clk)
            dut.s_axis_tdata.value = int.from_bytes(data.ljust(8, b"\0"), "little")
            dut.s_axis_tkeep.value = (1 << len(data)) - 1
            dut.s_axis_tlast.value = int(k == len(beats) - 1)
            dut.s_axis_tuser.value = int(poison_src and k == len(beats) - 1)
            dut.s_axis_tvalid.value = 1
            # A hot frame's stamp bit means nothing: the stamper must leave it alone either way.
            dut.s_hot.value = int(hot)
            dut.s_stamp.value = int(not resend and (not hot or stamp_hot))
            dut.s_ctr.value, dut.s_flow.value = int(hot or with_token), n
            dut.s_from0.value = int(from0)
            while True:
                await RisingEdge(dut.clk)
                await Timer(1, unit="ns")
                taken = int(dut.s_axis_tready.value)
                await FallingEdge(dut.clk)
                if taken:
                    break
            dut.m_aborted.value = int(k + 1 == abort_at)
        dut.s_axis_tvalid.value = 0
        dut.m_aborted.value = 0
    for _ in range(40):
        await FallingEdge(dut.clk)
    assert len(out) == len(want), (len(out), len(want))
    for i, ((got, got_poison), (exp, exp_poison)) in enumerate(zip(out, want, strict=True)):
        assert got_poison == exp_poison, (i, got_poison, exp_poison)
        if exp:
            diff = [(k, g, e) for k, (g, e) in enumerate(zip(got, exp, strict=False)) if g != e]
            assert got == exp, (i, diff[:6])
    assert pulses == [(starts[i] + 1, seq) for i, seq in want_seq]
    assert begins == [starts[i] for i in tracked]
    assert ends == [lasts[i] for i in tracked]
    # Each flow's state, and the numbers on its frames that went out whole.
    for n, f in enumerate(flows):
        dut.rd_flow.value = n
        await Timer(1, unit="ns")
        rd = int(dut.rd.value)
        # flow_t: ... seq[127:96] ack[95:64] ip_id[63:48] ctr[47:-16]: see flow_pkg
        ctr_bits = rd >> 49 & ((1 << 64) - 1)
        ip_id = rd >> 113 & 0xFFFF
        seq = rd >> 161 & 0xFFFFFFFF
        assert (seq, ip_id, ctr_bits) == (f.seq, f.ip_id, bcd(f.ctr)), n
        for (s0, n0, t0), (s1, _, t1) in zip(f.wire, f.wire[1:], strict=False):
            assert s1 == (s0 + n0) & 0xFFFFFFFF, "SEQ without a gap"
            assert t0 is None or t1 is None or t1 > t0, "tokens only go up"
    assert min(seen.values()) >= 10, seen


def test_flow_stamper() -> None:
    harness = Path(__file__).with_name("flow_stamper_table.sv")
    run("flow_stamper_table", __file__, extra_sources=[harness])
