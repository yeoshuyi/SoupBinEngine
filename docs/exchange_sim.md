# Exchange simulator

`tools/mock_titan` is an exchange for the lab. It stands where SGX Titan would. Plugged into the
partner NIC that is cabled to the card, it acts as the market the card trades on:
- it publishes market data;
- it takes order sessions;
- it matches orders;
- it runs other participants whose orders the card can trade against.

Everything below is pure logic with no I/O, so the same code runs in tests, against the NIC model,
and on the wire.

## Matching engine

`engine.Engine` keeps one price-time book per instrument (`InstrumentSpec`: Order Book ID, symbol,
price decimals, round lot, partition). Every call takes the current time and returns the events it
caused, in order.

- **Matching is continuous.** An incoming order trades against the other side: best price first,
  oldest first at a price, at the resting order's price.
- **What is left over** rests on the book for a day order (`time_in_force` 0). For
  immediate-or-cancel (3), it is canceled.
- **Replace** takes the order off the book and enters the new one under a new token, so it always
  loses time priority.
- **Cancel** of an unknown or finished token is ignored, as in OUCH. `cancel_all` empties an owner's
  orders when its session ends.
- **Rejects** (`RejectCode`) cover:
  - an unknown book;
  - a quantity that is not a positive multiple of the round lot;
  - a price outside int32 or equal to its "no price" pattern;
  - a bad side or time in force;
  - an instrument on another partition than the session's;
  - a token the owner has already used that day, even on a finished order.
- **Positions** are kept per owner and instrument: quantity bought minus sold, the cash that cost,
  and the quantity traded.

The events come in two kinds:

| Kind | Events | Becomes |
|---|---|---|
| Book | `Added`, `Executed` (the resting order's side), `Deleted` | ITCH, for everyone |
| Participant | `Accepted`, `Rejected`, `Fill` (both sides), `Canceled` | OUCH replies, to the order's owner |

## Market data

`publisher.Publisher` turns the book events into ITCH messages in one MoldUDP64 session:
- **`start`** sends the opening system event, then each instrument's directory (`R`) and state (`O`).
- **Book events:** an add is an `A`, an execution an `E` (with the match ID), a cancel a `D`.
  Every trade is at the resting order's own price against a visible order, so the engine never
  needs an execution at another price (`C`) or a trade with no visible order (`P`).
- **Seconds:** a `T` goes out whenever the second changes. Every other message carries its
  nanoseconds within the second.
- **`flush`** packs the waiting messages into as few packets as fit the largest UDP payload.
- **`heartbeat`** is the empty packet for quiet periods.
- **`end`** sends the closing system event and the end-of-session packet.
- **`retransmit(sequence, count)`** answers a request from the publisher's history.

The test that matters: `sw/book`, the host's book, rebuilt from the published packets, equals the
engine's book, level by level, after every event of a random run of entries, IOC orders, cancels
and replaces.

## Order sessions

`exchange.Exchange` puts the engine and the publisher together with SoupBinTCP/OUCH order
sessions. Every order goes through `Exchange.apply`, whether it comes from a session or from a
player inside the exchange. The book events go to the market data. Each participant event becomes
an OUCH message in its owner's sequenced stream:

| Event | OUCH reply |
|---|---|
| `Accepted` | Accepted (`A`): `order_state` 1 if the order rested, 2 if it traded away or was IOC |
| `Rejected` | Rejected (`J`) with the `RejectCode` |
| `Fill` | Executed (`E`): `match_attributes` 1 for the aggressor |
| `Canceled` | Canceled (`C`) with the `CancelReason` |

`ServerSession` is one TCP connection's server side, with no I/O:
- `receive(now, bytes)` takes what the client sent, in pieces of any size;
- `poll(now)` runs the timers;
- `take()` returns what to send.

The same session runs over the virtual cable, over kernel sockets and in tests.

- **Login:** an account (`Account`: username, password, partition) logs in on its own partition's
  port only, and once at a time.
  - A wrong name, password or partition is rejected with `A`. An unknown session, or an account
    already logged in, is rejected with `S`.
  - A requested sequence number of 1 to the stream's end replays the stream from there. 0, or one
    past the end, starts with the next message.
- **Heartbeats:** the server sends one after a second without sending anything. A client that has
  been silent for more than 15 seconds is disconnected.
- **Cancel on disconnect:** when a session ends by logout, timeout or a bad packet, the owner's
  orders are canceled. The cancels are in its stream for the next login.
- **Checks made on the client** (`Exchange.stats`):
  - An Order Token that repeats within the day is rejected and counted.
  - More than `throttle` orders, cancels and replaces in any one second is a breach. The message is
    rejected (a cancel is dropped, since OUCH has no reply for it) and counted. Every attempt counts
    toward the window, rejected ones too, so a client that keeps sending faster than the limit is
    refused until it slows down. The window belongs to the connection.
  - Malformed traffic is counted:
    - A SoupBinTCP packet that doesn't parse, or a packet type that doesn't belong, ends the
      session. Packets before it in the same read are handled first.
    - An OUCH payload that doesn't parse, or a server message sent by the client, is counted and
      ignored without a reply.
- **End of day:** `end_of_day` cancels every order left and sends SoupBinTCP's end of session. It
  then closes every session and returns the market data's last packets: the deletes, the closing
  system event and MoldUDP64's end of session.

The server's Order Replaced message shares Replace's type byte, so a replace is answered with a
Canceled for the old token (reason "replaced") and an Accepted for the new one.

## Players

`bots.Players` runs other participants inside the exchange, so the card has someone to trade
against. Each bot trades under its own name, at its own rate, from its own seed. Each can be
switched on and off at any time:

| Bot | Does |
|---|---|
| `MarketMaker` | Quotes a bid and an ask `spread` ticks around a mid that drifts a tick at a time. It re-quotes a side as soon as that side trades away, and moves both when the mid moves. |
| `Taker` | Sends immediate-or-cancel orders that hit the best bid or lift the best offer. |
| `Noise` | Adds day orders up to `reach` ticks from the mid, and cancels its own at random. |
| `Seller` | Offers a tick over the best bid, inside the spread, and leaves the offer resting: the offers a strategy that lifts cheap offers trades on. |

A bot's actions are due at times drawn from its seed: exponential gaps at its rate, from the start
time given to `Players`. `step(now)` runs every action due by `now`, in time order, at the time it
was due. So a seeded run gives the same orders, and the same market data byte for byte, however
often `step` is called.

The bots share one mid per instrument: the market maker drifts it, and `set_mid` moves it. When
the market maker moves, it cancels both stale quotes before entering either new one, so it never
trades with itself however far the mid jumps. `enter` and `cancel` are orders typed by a person,
under the owner `MANUAL`. A bot can't take that name, or the name of an account that logs in,
since an owner name is one set of positions and replies.

Each bot keeps `BotStats`: actions, orders, fills and the quantity traded. The console's
telemetry shows them beside our own accounts, as the exchange's participants.

Outside input (`set_mid`, manual orders, switching a bot) takes effect when it is called. To keep
a run reproducible, call `step(now)` first, so the bot actions due before then have already run.

## On frames: the network stack and the virtual cable

`netstack.NetStack` lets the exchange run on Ethernet frames instead of sockets. It is one IPv4
host with no I/O: `receive(frame)`, `take_frames()`, and `poll()` for retransmission.
- It answers ARP for its own address, and learns peer MACs from the frames that arrive.
- It sends UDP, such as the feed to its multicast group.
- It runs TCP servers on the ports given to `listen`:
  - it takes segments in order only, and answers one out of order with the current ACK;
  - it retransmits go-back-N after `rto_ns`;
  - it acknowledges the peer's FIN and sends its own on `close()`;
  - it answers a segment for no connection with a reset;
  - a SYN with a new ISN from a connected port means the peer restarted, so the old connection is
    dropped and the SYN starts a new one;
  - `accept()` hands over a connection once the handshake is complete.

  It keeps no TIME_WAIT and puts no limit on retransmissions, which is enough for the lab.
- A frame with a bad IPv4 or TCP checksum, or with options, is dropped and counted, as the kernel
  would drop it.

`sw.pktio.cable.Cable` joins it to a port of the NIC model. `pump()` moves frames both ways until
both sides are quiet:
- **Poisoned frames:** a frame the card poisoned is dropped, as the partner NIC drops a bad FCS,
  and counted as that NIC's `rx_crc_errors`.
- **Capture:** every frame, the dropped ones too, goes to the capture sinks with its direction and
  time.
- **Padding:** frames from the far end are padded to the 60-byte minimum, as its MAC would pad
  them.

With these, the whole lab runs in one process. The host's `TcpClient` connects through the card's
port 0 and logs in to the exchange's order server. Meanwhile the exchange's feed reaches the card's
hot path and the host's feed copy, whose book equals the engine's (`sw/pktio/test_cable.py`).

## On kernel sockets: the exchange daemon

`python -m tools.mock_titan serve --control PATH` runs the same exchange as a daemon on the
kernel's TCP/UDP stack, which is a more realistic counterparty than the lab's userspace stack.
`kernel.KernelExchange` moves bytes and nothing else, around one selector in one thread:
- **Order sessions:** a TCP listener per partition on the profile's session ports. Each
  connection becomes an order session on its partition. A connection that ends or resets ends
  its session as a lost connection, which cancels its orders, as on the cable. A client that
  stops reading is dropped once 4 MiB wait for it, and a closed session's last bytes wait 5 s
  for a reader.
- **Feed:** a UDP socket sends each MoldUDP64 packet to the profile's multicast group, out of the
  bound address, with TTL 1. A packet the kernel will not send, with the link down for example,
  is counted and lost, and the receiver sees the gap in the sequence numbers.
- **Players:** the standard bots (`bots.standard_bots`, the same as the console's lab), stepped
  on the wall clock.

`control.ControlServer` serves control and telemetry as JSON lines on a Unix socket:
- `status`: the exchange's checks, the sessions, each participant (our accounts with their
  resting orders), the bots, the book tops and the feed;
- `bot`, `order`, `cancel` and `mid` drive the players. Rates, quantities and prices are held
  to the ranges the console takes, and checked before the engine books an order, so the feed
  can always carry what is booked;
- `poll`: the exchange's ladders with `feed_seq`, the last feed message they include (null while
  some messages wait to be sent), so a host book is compared with them only when it has applied the
  same messages; the bots, every fill and the wire frames, each list from a
  cursor the caller keeps, with the cursors for the next call. It is what a console attached to
  the daemon reads every few milliseconds. A cursor that fell out of the ring says how many items
  it missed. With a capture, the answer also has `iface`: the capture interface's name and its
  `rx_crc_errors` from `/sys/class/net/<name>/statistics` (null if the kernel does not say), so a
  console outside the namespace can read the receive errors of the interface inside it;
- `feed`: the feed's messages already sent, from a sequence number, a page at a time: what a
  console that starts after the daemon replays to build its books;
- `tap`: the TAP device's file descriptor, passed with the answer (`SCM_RIGHTS`), see below;
- `stop` ends the daemon.

A Unix socket crosses network namespaces, so a console outside the daemon's namespace reaches it.
The socket is mode 0600, and the daemon hands it to the user who ran sudo.

### The namespace

`scripts/exch_netns.sh up IFACE` moves the exchange's interface (`ens16f0` or a veth end) into
network namespace `exch`, or with `--tap` creates IFACE in there as a TAP device. In the
namespace the kernel cannot short-circuit the lab's traffic, and nothing else on the host (NetworkManager, Docker, Tailscale) touches the interface:
- the address is 10.10.0.1/24, with a route for the feed's group;
- IPv6 is off, so nothing but the lab's traffic goes out;
- `rx-all` must be off. A kernel that took bad-FCS frames would execute an order the card
  poisoned. A veth or a TAP has no such feature, and takes no bad-FCS frames anyway.

Check that the interface is dedicated to the lab before moving it. `up` checks the default
IPv4 route (`ip route show default`). It can still move an interface used for an IPv6 connection
or a more specific route.
If a step fails, `up` deletes the namespace again. `scripts/exch_netns.sh down` deletes the
namespace, which hands a physical interface back to the root namespace and deletes a veth pair.
It refuses while anything still runs in the namespace: a namespace with processes in it outlives
its name and keeps the interface. Stop the daemon first.

Run the daemon inside the namespace. It makes the control socket's directory if needed:

```
sudo scripts/exch_netns.sh up ens16f0
sudo ip netns exec exch .venv/bin/python -m tools.mock_titan serve --control /run/soupbin/exch.sock
```

### The TAP cable and the wire capture

With no card, the card model's port 0 is cabled to the daemon through a TAP device. `up sbe0
--tap` makes the TAP inside the namespace, and `serve --tap sbe0` hands it to whoever asks on the
control channel (`ControlClient.take_tap`). A process outside the namespace cannot open a TAP
inside it, but a descriptor opened in there works from anywhere. The daemon closes its own copy,
so the TAP is unplugged when the console exits, and the next console can take it. It is busy
while one holds it.

The console side is the lab's `Cable` with `tap.TapEnd` as its far end. Frames the card model
sends are written to the TAP, and the kernel behind it answers ARP, TCP and the feed. A frame the
card poisoned is counted as the partner's `rx_crc_errors` and never written: the partner NIC
would drop it for its FCS.

`serve --capture IFACE` records every frame on the interface, both ways, from an AF_PACKET
socket (`wire.WireCapture`). The kernel stamps each one, so the times are the exchange's: a frame
from the card as it arrived, one to the card as it left. The latest 8192 frames are kept, and
`poll` hands them out by cursor, at most 128 KiB of frames per answer.

```
sudo scripts/exch_netns.sh up sbe0 --tap
sudo ip netns exec exch .venv/bin/python -m tools.mock_titan serve --control /run/soupbin/exch.sock \
    --tap sbe0 --capture sbe0
```

`tools/mock_titan/test_kernel.py` tests the daemon on loopback without privileges:
- sessions, trading and token checks over kernel TCP;
- the feed in sequence, and the bots on the wall clock;
- lost connections, slow readers, and closed sessions nobody reads;
- the control channel, including the input it refuses.

With `SOUPBIN_NETNS=1` it also checks the namespace through `sudo -n`. A veth pair has one end
moved into a namespace by the script, the daemon serves in there, and a client in the root
namespace logs in, trades, and receives the multicast feed. Then the namespace and the pair are
gone. It also checks that a failed `up` leaves no namespace, and that `down` refuses while a
process runs inside. With `SOUPBIN_NETNS=1` set, a failed setup fails the test rather than
skipping it.

Two more tests run only with `SOUPBIN_NETNS=1`:
- `sw/pktio/test_tap_cable.py` cables the card model to a bare kernel through a TAP. The host's
  TCP client resolves, connects and echoes 3000 bytes. The feed's group reaches the card. A
  poisoned datagram never reaches the kernel, and the good one after it does.
- `tools/mock_titan/test_netns.py` runs the daemon with `--tap` and `--capture`, takes the TAP
  over the control channel, logs the card model in through it, and receives the feed. The
  daemon's capture holds the card's SYN as it arrived and the SYN-ACK as it left.
