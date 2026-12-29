# Port roles

By default both directions of trading traffic share card port 0 (SFP0):
- **In:** the exchange's market feed, MoldUDP64 over UDP multicast.
- **Both ways:** the order sessions, SoupBinTCP over TCP, one per partition.
- **Port 1 (SFP1)** is spare: still a NIC port to the host, with no trading role.

```text
 partner NIC port 0 (exchange side)            card port 0 (SFP0)
 ┌──────────────────────────────┐  10GBASE-R   ┌──────────────────────────────────────────┐
 │ feed publisher ── UDP mcast ─┼─────────────►│ MAC taps ─► trigger (match entry 0)      │
 │                              │              │        └─ mirror ─► host ring (book)     │
 │ order server ◄── TCP ────────┼──────────────│ ◄── flow stamper ◄── host / hot frames   │
 │              ─── TCP ────────┼─────────────►│ default route ─► host ring (sessions,ARP)│
 └──────────────────────────────┘              └──────────────────────────────────────────┘
```

The diagram shows `top_t2t` in simulation and in the [PCIe trading image](nic.md#tick-to-trade-over-pcie).
The trigger reads the MAC taps and checks the feed port's match table. The classifier
mirrors the frame to the host. The two NIC-only builds leave the hot ports disconnected.

## Why one port

The lab has one cable between the card and the partner NIC. The two roles have different
constraints.
- The receive side of each port has its own match table, so the feed can be routed on either.
- The flow table and stamper sit on port 0's transmit side, so orders leave on port 0.

Both `top_feed` and `top_t2t` select the decoder's port at build time with `FEED_PORT` (default 0).
Set the profile's `feed_port` to match. Changing the profile moves the match rule but cannot
rewire the decoder. In `top_t2t`, the `feed_port` register reports the built value.

## The lab profile

`sw.pktio.profile.Profile` holds everything host code needs to know about the link:

| Field | Default | Meaning |
|---|---|---|
| `card_mac`, `card_ip` | `02:53:42:45:00:02`, `10.10.0.2` | the card's address on the link |
| `exchange_ip`, `prefix_len` | `10.10.0.1`, 24 | the partner side (the exchange simulator) |
| `feed_group`, `feed_udp_port` | `239.1.1.1`, 31001 | the feed's multicast group and UDP port |
| `session_ports` | 4000, 4001 | the exchange's listening TCP port, per partition |
| `local_ports` | 40000, 40001 | the card's TCP port, per partition |
| `feed_port`, `order_port` | 0, 0 | the card port of each role (orders must be on port 0) |

`Profile.load(path)` reads a JSON file with any of these keys. It refuses unknown keys, an
exchange outside the card's subnet, a feed group that is not multicast, and partitions that share
a port.

`apply_port_roles(nic, profile)` programs the match tables:
- On the feed port, entry 0 sends the feed's group and UDP port to the hot path and mirrors it to
  the host, which builds its book from that copy (docs/order_book.md).
- Every other frame takes the default route to the host ring: the sessions' TCP segments, ARP,
  anything else.
- All other entries are cleared, so a table left over from an earlier setup can't send traffic
  elsewhere.

## Sharing the host ring

On port 0, the feed copy and the session traffic share one host receive ring of 64 frames. If the
host falls behind during a feed burst, the ring fills and the card drops what comes next, session
segments included. The port's `rx_drops` counter counts them. This doesn't break the session,
because the exchange retransmits a segment that isn't acknowledged. It doesn't affect the hot path
either: the feed reaches the hot path whether or not the host keeps up. `Nic.counters(port).rx_drops`
reads the count. If they turn out to matter on hardware, a second ring for the slow path would separate the
two.

## The partner NIC

The partner side must drop frames with a bad FCS, as the exchange does. A poisoned order keeps a
valid TCP checksum, so a partner that accepts damaged frames (`ethtool -K <if> rx-all on`) would
pass it to its TCP stack. Leave `rx-all` off on the partner port.
