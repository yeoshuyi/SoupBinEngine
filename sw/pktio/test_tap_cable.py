"""The NIC model's port 0 cabled to a real kernel through a TAP device in a network namespace.

Runs only with `SOUPBIN_NETNS=1` (it needs `sudo -n`). The TAP is made for this user in the root
namespace, opened here, then moved by `scripts/exch_netns.sh` into a namespace of the test's own,
where a peer answers: a TCP echo listener, and a UDP listener that echoes each datagram and sends
it on to the feed's multicast group. The card side is the host's own TCP client and the card
model, as in the lab, with the kernel's stack in place of the exchange's model.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import pytest

from sw.flow.tcp import Endpoint, TcpClient
from sw.hal.mock_nic import MockNic, SentFrame
from sw.hal.nic import Nic, RxFrame
from sw.pktio import udp
from sw.pktio.cable import Cable, Captured, Direction
from sw.pktio.profile import Profile, apply_port_roles
from sw.pktio.tap import TapEnd, open_tap
from tools.mock_titan.netns import NETNS, SCRIPT, SKIP_REASON, in_ns, link_exists, sudo, tear_down

pytestmark = pytest.mark.skipif(not NETNS, reason=SKIP_REASON)

PROFILE = Profile()
ECHO_TCP, ECHO_UDP = 4000, 5000
TIMEOUT = 5.0
PEER = f"""
import socket, threading
def tcp():
    s = socket.create_server(("{PROFILE.exchange_ip}", {ECHO_TCP}))
    c, _ = s.accept()
    while data := c.recv(4096):
        c.sendall(data)
threading.Thread(target=tcp, daemon=True).start()
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
u.bind(("{PROFILE.exchange_ip}", {ECHO_UDP}))
feed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
here = socket.inet_aton("{PROFILE.exchange_ip}")
feed.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, here)
print("ready", flush=True)
while True:
    data, sender = u.recvfrom(4096)
    u.sendto(b"echo:" + data, sender)
    feed.sendto(data, ("{PROFILE.feed_group}", {PROFILE.feed_udp_port}))
"""


@dataclass
class Rig:
    card: MockNic
    nic: Nic
    cable: Cable
    captured: list[Captured]
    received: list[RxFrame]

    def now(self) -> float:
        """The host's clock, which moves the cable and the port's ring as it is read."""
        self.cable.pump()
        return time.monotonic()

    def wait(self, check: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + TIMEOUT
        while not check():
            self.now()
            self.received += self.nic.receive(0)
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.001)

    def datagram(self, payload: bytes, mac: bytes) -> bytes:
        return udp.build(
            udp.Datagram(PROFILE.card_mac, mac, PROFILE.card_ip, PROFILE.exchange_ip,
                         ECHO_UDP + 1, ECHO_UDP, payload)
        )  # fmt: skip

    def udp_payloads(self, dst_ip: str) -> list[bytes]:
        out = []
        for rx in self.received:
            try:
                d = udp.parse(rx.data)
            except udp.FrameError:
                continue
            if d.dst_ip == dst_ip:
                out.append(d.payload)
        return out


@pytest.fixture
def rig() -> Iterator[Rig]:
    tag = f"{os.getpid() % 100000}"
    ns, tap = f"tapc-{tag}", f"sbtc{tag}"
    sudo("ip", "tuntap", "add", "dev", tap, "mode", "tap", "user", str(os.getuid()))
    fd = -1
    peer: subprocess.Popen[str] | None = None
    try:
        fd = open_tap(tap)  # attached here, in the root namespace, before it moves
        sudo(SCRIPT, "up", tap, "--ns", ns)
        peer = subprocess.Popen(in_ns(ns, "python3", "-c", PEER), stdout=subprocess.PIPE, text=True)
        assert peer.stdout is not None and peer.stdout.readline().strip() == "ready"
        card = MockNic(flows=2)
        nic = Nic(card)
        apply_port_roles(nic, PROFILE)
        captured: list[Captured] = []
        cable = Cable(card, 0, TapEnd(fd), time.time_ns, [captured.append])
        yield Rig(card, nic, cable, captured, [])
    finally:
        if fd >= 0:
            os.close(fd)
        tear_down(ns)
        if peer is not None:
            peer.wait(TIMEOUT)
        sudo("ip", "link", "del", tap, check=False)  # if it never moved
    assert ns not in sudo("ip", "netns", "list").stdout
    assert not link_exists(tap)  # a TAP goes with its namespace


def test_the_host_tcp_client_talks_to_the_kernel_through_the_tap(rig: Rig) -> None:
    local = Endpoint(PROFILE.card_mac, PROFILE.card_ip, PROFILE.local_ports[0])
    client = TcpClient(rig.nic, 0, local, PROFILE.exchange_ip, ECHO_TCP, now=rig.now, rto=0.05)
    client.connect()  # ARP, then a SYN-ACK with the kernel's MSS option
    got = bytearray()
    message = b"x" * 3000  # three segments each way
    client.send(message)

    def echoed() -> bool:
        got.extend(client.take())
        return len(got) >= len(message)

    client._wait(echoed, TIMEOUT, "the echo")
    assert bytes(got) == message
    client.flush()
    client.close()
    directions = {c.direction for c in rig.captured}
    assert directions == {Direction.FROM_CARD, Direction.TO_CARD}


def test_the_feed_group_reaches_the_card_and_a_poisoned_frame_does_not_reach_the_kernel(
    rig: Rig,
) -> None:
    local = Endpoint(PROFILE.card_mac, PROFILE.card_ip, PROFILE.local_ports[0])
    mac = TcpClient(rig.nic, 0, local, PROFILE.exchange_ip, ECHO_TCP, now=rig.now).resolve()
    rig.card.wire[0].append(SentFrame(rig.datagram(b"poisoned", mac), poison=True))
    rig.card.wire[0].append(SentFrame(rig.datagram(b"good", mac), poison=False))
    rig.wait(lambda: len(rig.udp_payloads(PROFILE.feed_group)) >= 1, "the feed copy")
    assert rig.udp_payloads(PROFILE.feed_group) == [b"good"]  # multicast, to the card's port
    assert rig.udp_payloads(PROFILE.card_ip) == [b"echo:good"]
    assert rig.cable.stats.rx_crc_errors == 1  # counted at the cable, never written to the TAP
    poisoned = [c for c in rig.captured if c.bad_fcs]
    assert len(poisoned) == 1 and b"poisoned" in poisoned[0].frame
