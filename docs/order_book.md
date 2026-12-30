# Host order book

The host keeps the full book so strategy logic can choose which Order Book IDs to arm and
which limits to set. The diagram shows the path with `--hw --executor card`. With
`--executor host`, the host matches IDs and checks message fields on the feed copy.

```text
exchange feed ──► card ──► hot path: Order Book ID match + limits ──► order out (SFP0)
                   │
                   └─ copy of every market-data frame ──► host: sw/book ──► strategy
                                                                └── rules back to the card
```

The card mirrors feed traffic to the host receive ring. The [hardware console](console.md)
reads it over PCIe. The same book also runs on pcap files and in simulation. If the ring fills,
the host can miss a frame that reached the hot path.

## Why the host

SGX Titan ITCH is market by order. An add carries the order's side, price and quantity.
Executions report the quantity traded and can include a trade price. To update the resting
level on an execution or delete, the host looks up the order by side and order ID within its
book. Even the best bid and offer therefore need a table of every live order. The host maintains the
table and recovers from gaps using snapshots. The board has no external memory.

## Structure

| Module | What it does |
|---|---|
| `sw/book/order_book.py` | One instrument: orders keyed by (side, order ID), aggregated into levels kept in price order. Gives best bid and offer, and depth. |
| `sw/book/sequencer.py` | MoldUDP64 sequencing: each message once and in order |
| `sw/book/market.py` | `MarketBook`: every instrument, the directory (symbol, price decimals, lot size), trading states, exchange time. Each change comes back as an `Update`. |

```python
from sw.book.market import MarketBook
from sw.pktio import pcap, udp

book = MarketBook()
for record in pcap.read(path):
    for update in book.on_datagram(udp.parse(record.frame).payload):
        ...  # update.kind, order_book_id, side, price, quantity, top_changed, time_ns
bid, offer = book.top(order_book_id)
levels = book.book(order_book_id).depth("B", 5)
```

`top_changed` is set when the instrument's best bid or best offer changed in price, quantity or
order count. That is the usual cue for strategy logic to recompute its rules. Orders with no price
(the `0x80000000` pattern) are kept but sit outside the levels.

## Fed from the card

One match table entry on the feed port
(`sw.pktio.feed.feed_entry`) sends the market-data group to the hot path and, with its mirror bit,
into the host receive ring as well:

```python
from sw.book.market import MarketBook
from sw.hal.nic import Nic
from sw.pktio.feed import FeedCopy, feed_entry
from sw.pktio.port import FramePort

nic = Nic(bus)  # any backend: PCIe on the board, the simulator, the mock card
nic.set_match(0, 0, feed_entry("239.1.1.1", 31001))
copy = FeedCopy(MarketBook(), "239.1.1.1", 31001)
port = FramePort(nic, 0)
while True:
    for update in copy.poll(port):  # every waiting frame, applied; returns what changed
        ...
```

`FeedCopy` keeps the feed's UDP datagrams and gives their payloads to `MarketBook`. It counts and
leaves alone everything else on the port, frames that arrived with a bad FCS, and IPv4 fragments,
which carry only part of a datagram and are not reassembled.

`tb/top/test_top_nic_feed_copy.py` runs this against the RTL. A synthetic feed with a gap, a
duplicate and a reordered pair, mixed with other traffic, goes through the cable into the card. The
book built from the host ring must equal the book built straight from the pcap, both while it waits
for the missing packet and after it gives up; the hot path must see exactly the feed.

### Checking a replay

`sw.pktio.feed_check.PcapBook` selects the multicast group, UDP port and first MoldUDP64
session. It validates the UDP frames and builds a reference with `MarketBook` before replay.
`FeedCheck` compares the entire Ethernet frame at each position and keeps a frame count and
SHA-256 digest. It sequences the received payloads and checks that the delivered numbers run
once each to the end-of-session sequence. Duplicate and reordered packets still have to appear
exactly where the capture recorded them.

Only byte-identical messages take the shorter path for adds, executions and deletes. It applies
the order fields directly to the same per-instrument books, skipping best-price queries and
strategy updates. At ten points through the replay and at the end, the checker compares every
order by side and ID, its price and quantity, the full depth, instruments, exchange time and
sequencing state. A sequence gap or stale reference invalidates the run.

Use the [synthetic captures](feed.md#replaying-pcap-files) for a local check. The second command
deliberately overfills the ring and should exit with status 1.

```bash
python -m tests.hw.live_book --mock --pcap build/feed/short.pcap
python -m tests.hw.live_book --mock --pcap build/feed/short.pcap --force-overflow
```

The mock uses deterministic bursts and a virtual exchange. The real driver needs exclusive
access to the PCIe NIC, the exchange daemon on the X520, quiet bots and permission to enter
`exch`. Stop the console first. Preflight verifies the image and link, sets KILL, clears all
credits, takes back and disables flows, and installs the normal profile plus port 31002.

```bash
python -m tests.hw.live_book --pcap build/feed/short.pcap --sweep 1000,2000,4000,8000,16000,32000,top
python -m tests.hw.live_book --pcap build/feed/clean.pcap --pps "$rate" \
    --next-drops "$drops" --log build/feed/live.log
```

Use the highest lossless rate and the next step's drop count from the sweep. If `top` passes,
use `--pps top` and omit `--next-drops`. On a full run with drops the driver retries once at
half rate. Each invocation first measures the sender with mirroring off. Use `--sender-only`
to stop there. The line-rate estimate includes 24 bytes per frame for preamble, FCS and gap.

The reader owns the NIC and keeps CARD02 on flow 1. A second process consumes batches of 32
frames from a bounded queue to keep long comparisons off the reader while it drains the
64-slot ring. The log reports raw X520 and card counts, which must agree. In the mirrored run,
subtract the observed non-feed traffic (including TCP heartbeats and ACKs) from both to obtain
the pcap frame count. The driver also checks drops, oversize and FCS errors, heartbeats in both
directions, server silence, card ownership and the exchange's session list.

## Sequencing and trust

- **Duplicates**, and the already-seen part of an overlapping packet, are dropped.
- **Out-of-order** packets are held until the missing messages arrive, late or re-sent after a
  re-request; `sequencer.missing` says what to ask for.
- **Gaps:** if more than `hold` packets wait, or `give_up()` is called, the gap is declared lost.
  The book goes on, but is marked `stale`.
- **Inconsistent messages,** such as an execution of an order the book never saw, are recorded in
  `problems` and also mark the book `stale`.

A stale book must not drive rules. It is rebuilt with `load_snapshot()`, which takes the directory,
states and resting orders of a snapshot ending in its end-of-snapshot message. The live feed then
continues from the sequence number that message names. Overlapping live packets are dropped as
duplicates.

## Tests

`pytest sw/book` checks the book against a brute-force reference on the synthetic feed, played
through real Ethernet/UDP frames:
- **Clean feed:** the full depth of every instrument equals the reference after every packet.
- **Duplicates, reordering and heartbeats:** the final book is identical and not stale.
- **Gaps:** they are reported with the exact sequence ranges lost, and the book is stale.
- **Snapshot:** a snapshot taken halfway, followed by an overlapping live feed, ends equal to the
  reference.
