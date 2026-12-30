"""Put the trading NIC in a known state for a port-zero replay."""

from dataclasses import replace

from sw.apps.t2tctl.control import Controller
from sw.hal.flows import Field
from sw.hal.nic import Nic, NicError
from sw.hal.t2t import T2t
from sw.pktio.feed import feed_entry
from sw.pktio.profile import Profile, apply_port_roles

PROFILE = Profile()
FEED_PORT = 31002


def prepare(nic: Nic, feed_udp_port: int, mirror: bool) -> None:
    block = T2t(nic.bus)  # verifies the trading window's ID before any write
    if not nic.link().up(0):
        raise NicError("port 0 lacks link or block lock")
    block.kill()
    block.regs.update("ctrl", arm_all=0)
    Controller(block).disarm_all()
    if not block.killed or any(block.credit(i) for i in range(block.cam_entries)):
        raise NicError("trading block did not disarm")
    flows = nic.flows()
    for i in range(flows.count):
        state = flows.state(i)
        if state.fpga or state.pending:
            flows.take_back(i)
        flows.write(i, Field.ENABLE, 0)
        state = flows.state(i)
        if state.enable or state.fpga or state.pending:
            raise NicError(f"flow {i} still active")
    apply_port_roles(nic, PROFILE)
    entry = feed_entry(PROFILE.feed_group, feed_udp_port)
    index = int(feed_udp_port != PROFILE.feed_udp_port)
    nic.set_match(PROFILE.feed_port, index, replace(entry, mirror=mirror))
    nic.receive(0)  # discard any frames left by the previous owner


def counters(nic: Nic, tx_packets: int) -> dict[str, int]:
    traffic = nic.traffic(0)
    if traffic is None:
        raise NicError("missing port traffic counters")
    port = nic.counters(0)
    return {
        "rx_frames": traffic.rx_frames,
        "rx_drops": port.rx_drops,
        "rx_oversize": port.rx_oversize,
        "rx_fcs_errors": traffic.rx_fcs_errors,
        "tx_packets": tx_packets,
    }


def deltas(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    """The NIC counters are 32 bits. Keep a backwards interface count visible."""
    return {
        k: (after[k] - v) if k == "tx_packets" else (after[k] - v) % (1 << 32)
        for k, v in before.items()
    }
