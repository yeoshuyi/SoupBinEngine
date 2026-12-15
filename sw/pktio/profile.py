"""The lab profile: where the feed and the order sessions are, in one place.

In the lab, card port 0 is cabled to the partner NIC's port 0, and both directions of the trading
traffic share that one link: the exchange's market feed (MoldUDP64 over UDP multicast) comes in on
it, and the order sessions (SoupBinTCP over TCP, one per partition) run over it in both directions.
Port 1 is spare. Host code reads the addresses, ports and port roles from a `Profile` and never
hard-codes them (docs/ports.md).
"""

from __future__ import annotations

import ipaddress
import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from sw.hal.nic import ENTRIES_PER_PORT, PORTS, Nic
from sw.pktio.feed import feed_entry

ORDER_PORT = 0  # the card's flow table and stamper sit on port 0's transmit side


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    card_mac: bytes = bytes.fromhex("025342450002")  # locally administered
    card_ip: str = "10.10.0.2"
    exchange_ip: str = "10.10.0.1"
    prefix_len: int = 24
    feed_group: str = "239.1.1.1"
    feed_udp_port: int = 31001
    session_ports: tuple[int, ...] = (4000, 4001)  # the exchange's listening port per partition
    local_ports: tuple[int, ...] = (40000, 40001)  # the card's port per partition
    feed_port: int = 0  # the card port the feed arrives on
    order_port: int = 0  # the card port the order sessions use

    def __post_init__(self) -> None:
        try:
            self._check()
        except (TypeError, ValueError) as e:
            raise e if isinstance(e, ProfileError) else ProfileError(str(e)) from e

    def _check(self) -> None:
        for key in ("session_ports", "local_ports"):
            object.__setattr__(self, key, tuple(getattr(self, key)))
        ints = (self.prefix_len, self.feed_udp_port, self.feed_port, self.order_port)
        if not all(type(v) is int for v in (*ints, *self.session_ports, *self.local_ports)):
            raise ProfileError("ports and prefix_len must be integers")
        if not isinstance(self.card_mac, bytes) or len(self.card_mac) != 6 or self.card_mac[0] & 1:
            raise ProfileError("card_mac must be a 6-byte unicast address")
        net = ipaddress.IPv4Network(f"{self.card_ip}/{self.prefix_len}", strict=False)
        hosts = {net.network_address, net.broadcast_address}
        card, exchange = (
            ipaddress.IPv4Address(self.card_ip),
            ipaddress.IPv4Address(self.exchange_ip),
        )
        if card in hosts:
            raise ProfileError(f"the card's address {card} is not a host address on {net}")
        if exchange not in net or exchange in hosts or exchange == card:
            raise ProfileError(f"the exchange {exchange} is not another host on {net}")
        if not ipaddress.IPv4Address(self.feed_group).is_multicast:
            raise ProfileError(f"feed group {self.feed_group} is not multicast")
        ports = (self.feed_udp_port, *self.session_ports, *self.local_ports)
        if not all(0 < p < 0x10000 for p in ports):
            raise ProfileError("UDP and TCP ports must be 1..65535")
        if not self.session_ports or len(self.session_ports) != len(self.local_ports):
            raise ProfileError("one session port and one local port per partition")
        if len(set(self.session_ports)) != len(self.session_ports) or len(
            set(self.local_ports)
        ) != len(self.local_ports):
            raise ProfileError("partitions must use different ports")
        if not 0 <= self.feed_port < PORTS:
            raise ProfileError(f"feed_port must be 0..{PORTS - 1}")
        if self.order_port != ORDER_PORT:
            raise ProfileError(f"orders go out on port {ORDER_PORT}, where the flow table is")

    @property
    def partitions(self) -> int:
        return len(self.session_ports)

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["card_mac"] = self.card_mac.hex(":")
        d["session_ports"], d["local_ports"] = list(self.session_ports), list(self.local_ports)
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Profile:
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ProfileError(f"unknown profile keys: {sorted(unknown)}")
        args = dict(d)
        if "card_mac" in args:
            try:
                args["card_mac"] = bytes.fromhex(str(args["card_mac"]).replace(":", ""))
            except ValueError as e:
                raise ProfileError(f"card_mac: {e}") from e
        return cls(**args)  # __post_init__ turns the port lists into tuples

    @classmethod
    def load(cls, path: Path) -> Profile:
        return cls.from_json(json.loads(path.read_text()))


def apply_port_roles(nic: Nic, profile: Profile) -> None:
    """Program the match tables for the profile.

    On the feed port, entry 0 sends the feed's group and UDP port to the hot path with a mirror to
    the host, which builds its book from that copy. Every other frame on either port, the order
    sessions and ARP included, takes the default route to the host ring. The other entries are
    cleared so that nothing left over from an earlier setup routes traffic away from the host.
    """
    for port in range(PORTS):
        for index in range(ENTRIES_PER_PORT):
            nic.set_match(port, index, None)
    nic.set_match(profile.feed_port, 0, feed_entry(profile.feed_group, profile.feed_udp_port))
