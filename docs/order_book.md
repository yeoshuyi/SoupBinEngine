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

Use the [synthetic captures](feed.md#replaying-pcap-files) for a local check. The first command
should end in `MOCK PASS`. The second deliberately overfills the ring and should end in `FAIL`
with exit status 1.

```bash
python -m tests.hw.live_book --mock --pcap build/feed/short.pcap
python -m tests.hw.live_book --mock --pcap build/feed/short.pcap --force-overflow
```

The mock uses deterministic bursts and a virtual exchange. The real driver needs exclusive
access to the PCIe NIC, the exchange daemon on the X520, quiet bots and permission to enter
`exch`. Stop the console first. Preflight verifies the image and link, sets KILL, clears all
credits, takes back and disables flows, and installs the normal profile plus port 31002.

```bash
python -m tests.hw.live_book --pcap build/feed/short.pcap --sweep 2000,4000,8000,12000,16000,24000,32000,top
python -m tests.hw.live_book --pcap build/feed/clean.pcap --pps "$rate" \
    --next-drops "$drops" --log build/feed/live.log
```

Use a rate the sweep found lossless and that the book process also sustains over a long feed
([on the board](#on-the-board) that is below the sweep's top), and the next step's drop count
from the sweep. If `top` passes,
use `--pps top` and omit `--next-drops`. On a full run with drops the driver retries once at
half rate. Each invocation first measures the sender with mirroring off. Use `--sender-only`
to stop there. The line-rate estimate includes 24 bytes per frame for preamble, FCS and gap.

A successful sweep ends in `SWEEP DONE` and a sender measurement alone ends in `SENDER DONE`.
Only a board run with an explicit `--pps` and at least 1,000,000 delivered messages can end in
`PASS: the live book from the card`. This threshold counts sequenced messages after removing
duplicates. Use short captures for sweeps, mock checks and sender timing.

The reader owns the NIC and keeps CARD02 on flow 1. A second process consumes batches of 32
frames from a bounded queue of 1,024 batches to keep long comparisons off the reader while it
drains the 64-slot ring. The reader waits for login replay to go quiet and pauses garbage collection
during replay. If the book process dies, the log reports its exit code and any Python traceback.

The X520 and card counts must agree and cover at least the pcap frame count. In the mirrored
run, the host must receive exactly the feed frames in the pcap. Other traffic such as heartbeats
and ACKs can arrive between a counter read and a ring drain, so the log reports it separately.
The driver also checks drops, oversize and FCS errors, heartbeats in both directions, server
silence, card ownership and the exchange's session list.

### On the board

Both logs are runs on the trading image over PCIe with CARD02 idle on flow 1.

`docs/evidence/stage4_host_book_sweep.log` is the sweep on the short capture (5,638 frames).
The X520 sent it at top speed with mirroring off at about 491,000 frames/s (3.3 Gb/s), and the
card received every frame. Mirrored to the host, no frame dropped up to 16,000 frames/s;
24,000 dropped 103, 32,000 dropped 964 and top speed dropped 5,184.

`docs/evidence/stage4_host_book.log` is the full check. The X520 replayed the clean capture of
1,000,044 messages in 55,803 frames at 8,000 frames/s, about 143,000 messages/s and 54 Mb/s.
The line rate at this frame size is about 1,440,000 frames/s. The card received every frame
the X520 sent, the ring dropped none, every feed frame equalled the capture's, and the host
book equalled the capture's book at all ten checkpoints and at the end.

The book process sets the rate of the full check, not the drain: it used 5.2 s of CPU for the
capture, about 10,800 frames/s. Each full-book comparison holds it while the feed keeps
arriving, so the reader keeps a backlog of 1,024 batches (about 32,000 frames) between them.
A short sweep fits in that backlog, but a long feed above the book's own rate would outgrow
it, so the full check runs at 8,000 frames/s rather than the sweep's 16,000. Two things held
the reader back before: a garbage-collector pass stalled it for milliseconds, longer than the
64-slot ring lasts at these rates, and unpacking each DMA run into words and packing every
frame back cost more than the transfer. The reader now pauses the collector during a replay
and slices frames from the DMA bytes.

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
