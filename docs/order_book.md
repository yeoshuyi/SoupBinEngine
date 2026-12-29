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
