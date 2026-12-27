"""The card's orders against host frames on the same port, on the real MAC: top_t2t with a cable
between its cages, host frames queued on port 0 and a host fire some way behind them, with and
without pre-emption.

The order's early start reaches the MAC while it is idle, sending a host frame, in that frame's
last block or inter-frame gap, or in the cycle it starts one. (Parking a host frame the MAC has
not started is covered by tb/l1_line/test_line_mux.py.) Beat 0 has to be there when the MAC takes
the start, or it aborts the frame after the block has committed to sending it. So every order
must arrive whole (or with a bad FCS, when the stamper poisons it), the flow must advance exactly
when the log says it committed, and the MAC may abort only the host frames that were cut.
"""

from __future__ import annotations

import random
from collections import Counter
from typing import Any

import cocotb
from cocotb.task import bridge, resume
from cocotb.triggers import ReadOnly, RisingEdge, Timer
from scapy.layers.inet import IP, TCP
from scapy.layers.l2 import Ether

from sw.hal.nic import Nic
from sw.hal.t2t import Reason, T2t
from tb.lib.feed_log import H_PORTS
from tb.lib.nic_bench import start_nic_core
from tb.runner import run
from tb.top.test_top_flow import CTR_OFF, DIGITS, frame, make_flow, token, unbcd
from tb.top.test_top_t2t import arm, load_order, order_payload, port0

FIRES = 100  # per pre-emption setting, and more until every case below has been met
MAX_FIRES = 300
# what the MAC can be at in an order's first cycle
CASES = {"in a host frame", "last block", "gap", "host frame not started", "quiet"}
HOST_TYPE = bytes.fromhex("88b5")  # an EtherType for local experiments
SHORT_LENGTHS = (60, 61, 64, 68)
LONG_LENGTHS = (128, 300, 1200)
CYCLE_NS = 6.206
GOOD, POISONED = 0, 1  # the entries: a template the stamper takes, and one it poisons
# the MAC transmitter's states (eth_tx_frame)
IDLE, DATA, PAD, TAIL = 0, 1, 2, 3


class MacWatch:
    """What port 0's transmitter was doing in each card order's first cycle, and whose frames it
    aborted."""

    def __init__(self, dut: Any) -> None:
        self.at_go: Counter[str] = Counter()
        self.aborts = {"card": 0, "host": 0}
        cocotb.start_soon(self._run(dut))

    async def _run(self, dut: Any) -> None:
        port = port0(dut)
        mac, mux = port.mac_i.tx_i.frame_i, port.mux_i
        owner = "host"  # of the frame the MAC started last
        while True:
            await RisingEdge(dut.clk)
            await ReadOnly()
            if int(dut.u_t2t.go.value):
                state = int(mac.state.value)
                if state in (DATA, PAD) and owner == "host":
                    self.at_go["in a host frame"] += 1
                elif state == TAIL and owner == "host":
                    self.at_go["last block"] += 1
                elif int(mux.reg_valid.value) and int(mux.reg_src.value) == 1:
                    self.at_go["host frame not started"] += 1  # in the gap or out of it
                elif state == IDLE and int(mac.gap.value):
                    self.at_go["gap"] += 1
                else:
                    self.at_go["quiet"] += 1
            if int(port.tx_started.value):
                owner = "card" if int(port.hot_tx_started.value) else "host"
            if int(port.tx_aborted.value):
                self.aborts[owner] += 1


def host_burst(rng: random.Random) -> list[bytes]:
    """Frames to queue at once: mostly a run of minimum ones, whose ends and gaps come often, or
    else a few of any length, long enough to be cut in the middle."""
    if rng.random() < 0.7:
        lengths = [rng.choice(SHORT_LENGTHS) for _ in range(8)]
    else:
        lengths = [rng.choice(LONG_LENGTHS) for _ in range(rng.randrange(1, 4))]
    head = b"\xff" * 6 + bytes.fromhex("020000000009") + HOST_TYPE
    return [head + rng.randbytes(n - len(head)) for n in lengths]


@cocotb.test()
@cocotb.parametrize(preempt=[False, True])
async def orders_among_host_frames_go_out_whole(dut: Any, preempt: bool) -> None:
    for name in H_PORTS:
        getattr(dut, name).value = 0
    bus = await start_nic_core(dut)
    watch = MacWatch(dut)
    rng = random.Random(188 + preempt)
    flow = make_flow(0, rng)
    payload = order_payload(rng.randrange(40))
    templates = {GOOD: payload, POISONED: payload[:3] + b"X" + payload[4:]}

    async def _pause(ns: float) -> None:
        await Timer(round(ns * 1000), unit="ps")

    pause = resume(_pause)

    @bridge
    def host() -> None:
        nic = Nic(bus)
        t2t = T2t(bus)
        nic.flows().set_up(0, flow)
        nic.flows().give(0)
        nic.set_preempt(preempt)
        for entry, data in templates.items():
            load_order(t2t, frame(flow, data, 0, 0, 0), entry, slot=entry)
        t2t.swap()
        arm(t2t, len(templates))
        seq, ip_id, ctr = flow.seq, flow.ip_id, unbcd(flow.ctr)
        cuts = 0

        fired = 0
        while fired < FIRES or (set(watch.at_go) != CASES and fired < MAX_FIRES):
            fired += 1
            entry = POISONED if rng.random() < 0.2 else GOOD
            sent = host_burst(rng)
            assert nic.send(0, sent) == len(sent)
            # anywhere from ahead of the first frame to after the last one
            pause(rng.uniform(0, sum(len(f) // 8 + 4 for f in sent) * CYCLE_NS + 100))
            t2t.fire(entry)
            pause(3000)  # the longest burst and the order behind it have arrived

            [record] = t2t.read_log()
            want = Reason.COMMITTED if entry == GOOD else Reason.BAD_TEMPLATE
            assert (record.reason, record.tcp_seq) == (want, seq)
            arrived = nic.receive(1)
            good = [rx.data for rx in arrived if not rx.bad]
            orders = [data for data in good if data[12:14] != HOST_TYPE]
            others = [data for data in good if data[12:14] == HOST_TYPE]
            now_cut = nic.counters(0).preemptions - cuts
            cuts += now_cut
            assert len(orders) == (entry == GOOD), "the order, whole"
            # the host's frames arrive in order, less the ones an order cut
            rest = iter(sent)
            assert all(any(data == was for was in rest) for data in others), "host frames"
            assert len(others) == len(sent) - now_cut
            assert len(arrived) - len(good) == now_cut + (entry == POISONED)
            if entry == GOOD:
                pkt = Ether(orders[0])
                ip, tcp = pkt[IP], pkt[TCP]
                assert (tcp.seq, tcp.ack, ip.id) == (seq, flow.ack, ip_id)
                sums = ip.chksum, tcp.chksum
                del ip.chksum, tcp.chksum
                again = Ether(bytes(pkt))
                assert (again[IP].chksum, again[TCP].chksum) == sums, "checksums"
                sent_payload = payload[:CTR_OFF] + token(ctr) + payload[CTR_OFF + DIGITS :]
                assert bytes(tcp.payload) == sent_payload
                seq = (seq + len(payload)) & 0xFFFFFFFF
                ip_id, ctr = (ip_id + 1) & 0xFFFF, ctr + 1

        back = nic.flows().take_back(0)
        assert (back.seq, back.ip_id, unbcd(back.ctr)) == (seq, ip_id, ctr), "the card's state"
        assert watch.aborts == {"card": 0, "host": cuts}
        assert bool(cuts) == preempt

    await host()
    dut._log.info("preempt %s, at the orders' first cycle: %s", preempt, dict(watch.at_go))
    assert set(watch.at_go) == CASES, f"cases met: {dict(watch.at_go)}"


def test_top_t2t_mux() -> None:
    run("top_t2t", __file__)
