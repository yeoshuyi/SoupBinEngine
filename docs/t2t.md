# The tick-to-trade block

The tick-to-trade block watches the feed on the feed port. When a tapped message is for an armed
order book, it sends a pre-built order on the order port, through a flow the card owns. This
note describes its register and table map (`csr/t2t.yaml`) and the model of it that runs today
(`sw/hal/mock_t2t.py`). The trigger RTL is still to come; its tests are to check it against
this model.

## Where it sits

The block has its own 128 KB window of the card's address map, at `0x120000`, after the NIC's
register window and its eight ring windows. Its 256-byte register block repeats through the
window. `sw.hal.t2t.T2t` drives it over any bus. `MockNic(flows=N, t2t=True)` puts the model
there.

## Registers

| Register | What it holds |
|---|---|
| `id`, `version`, `geometry`, `feed_port` | "T2T1", the map version, the table sizes and log size, and the port the trigger listens to (build parameters) |
| `ctrl` | `kill` (no trigger at all), `arm_all` (triggers may fire), `deadline_margin` (cycles) |
| `flow_mode[16]` | per flow: `confirmed` 0 is speculative, 1 is confirmed |
| `bank` | `swap` makes the shadow bank active; `active` reads which bank is live |
| `tbl_addr`, `tbl_wdata`, `tbl_rdata`, `tbl_cursor`, `tbl_status` | the table port (below) |
| `credit_cmd`, `credit_sel`, `credit` | set or add to an entry's credits at once; read them |
| `log_head`, `log_tail` | the event log ring: records written, records read (modulo 256) |
| `mold_next_lo/hi` | the next MoldUDP64 sequence number the feed should carry |
| `count[16]` | counters by reason (below) |

## Tables

Tables are reached through one port with a cursor:
- **Set the cursor.** Writing `tbl_addr` (table, row, word) sets it; `tbl_cursor` reads it back.
- **Write.** Each write to `tbl_wdata` writes the word at the cursor in the **shadow** bank, and
  steps to the next word if `autoinc` is set.
- **Read.** `tbl_rdata` reads at the cursor from the shadow bank, or from the active one with
  `from_active`.
- **Out of range.** An access outside its table (no such table, row or word, or a write to the
  log) is dropped, or reads 0. Either way it sets `tbl_status.range_error` (write 1 to clear);
  there is no bus error, since the register block answers by address alone. The driver checks
  bounds before writing, and checks the flag after each row.

| Table | Rows | Words a row | Row layout |
|---|---|---|---|
| 0 CAM | 64 | 2 | Order Book ID; `valid` (bit 31), flow (bits 11:8), template slot (bits 5:0) |
| 1 rules | 64 (one per CAM entry) | 8 | type mask (bits 4:0: A E C D P) and side mask (bits 9:8: B S); signed price min and max; 64-bit quantity min and max (low word first) |
| 2 templates | 64 | 48 | order frame bytes from 48 on (192 bytes) |
| 3 flow headers | 16 | 13 | order frame bytes 0 to 47; the frame's length without FCS |
| 4 log | 128 | 16 | read only: event records |

Byte strings go four to a word, the first byte in the low bits, as in the frame rings.

`bank.swap` makes the shadow bank active between feed frames. The bank that was active becomes
the shadow, so it still holds the image from before. Host software writes a whole image before
each swap. A row written alone goes live with the other rows of the image two swaps back.
Credits, counters and the log are live, not banked.

## The order frame

An order is the flow's header row (frame bytes 0 to 47: Ethernet, IPv4 and TCP up to its flags)
followed by the entry's template (the TCP window onward: window, checksum, urgent pointer,
SoupBinTCP and OUCH). The host builds
both the way it builds a frame for a card-owned flow (`docs/flow.md`):
- IP ID, SEQ, ACK and the Order Token digits are zero;
- the checksums cover the frame with those fields at zero.

The card stamps those fields from the flow's state, and folds them into the checksums, as the
stamper does. The frame length sits in the flow's header row, so every template a flow sends must
be of that length; IPv4's Total Length and checksum in the header row assume it. Market data
decides whether an order goes, never what it says.

## A trigger

For each message of a feed frame on the feed port, the block does the following:

1. **MoldUDP64.** It skips a message whose sequence number it has already seen
   (`MOLD_DUPLICATE`). It counts a jump ahead as a gap (`MOLD_GAP`) and carries on from there.
   A heartbeat ahead of the expected number counts as a gap too.
2. **Tap.** It reads the Order Book ID of an `A`, `E`, `C`, `D` or `P` message, and compares it
   with the active CAM. The lowest valid entry with that ID whose rule takes the message type is
   the match. Other messages, and books not in the CAM, are not triggers.
3. **Gates**, in this order. The first that stops the trigger is counted and logged:

   | Reason | Stops it when |
   |---|---|
   | `KILL` | `ctrl.kill` is set |
   | `DISARMED` | `ctrl.arm_all` is clear |
   | `NO_CREDIT` | the entry has no credits |
   | `NOT_OWNED` | the entry's flow is not the card's |
   | `BAD_TEMPLATE` | the flow's header row is empty |
   | `RULE_MISS` | confirmed mode only: a rule fails |
   | `BUSY` | the order port is still sending a hot frame, of any flow (one MAC sends one frame at a time) |
   | `DEADLINE` | the ingress FCS verdict would come later than the order's last beat minus `deadline_margin` |

4. **Send.** The order goes out (`FIRED`). On its last beat, it commits if the rules passed and
   the ingress frame's FCS is good (`COMMITTED`). A committed order advances the flow (SEQ, IP
   ID, Order Token) and takes one credit. Otherwise the order is poisoned with a bad FCS:
   - `POISON_RULE`: speculative mode, and a rule failed;
   - `POISON_FCS`: the ingress FCS was bad;
   - `BAD_TEMPLATE`: the frame does not belong to its flow, so the stamper poisons it.

   A poisoned order changes nothing: no SEQ, no token, no credit.

### Rules

A rule passes if all of these hold:
- the side is in the side mask;
- the quantity is within its bounds;
- the price is within its signed bounds.

Prices compare as signed 32-bit numbers. ITCH's "no price" (`0x80000000`) is therefore the
lowest price, and any `price_min` above it rejects an Add Order without a price.

A bound for a field the message type lacks passes:

| Type | Quantity | Price |
|---|---|---|
| `A` Add Order | quantity | price |
| `E` Order Executed | executed quantity | none |
| `C` Order Executed with Price | executed quantity | trade price |
| `D` Order Delete | none | none |
| `P` Trade | quantity | trade price |

A message shorter than its type's fields is not a trigger.

### Send modes and timing

Time is in card cycles (8 bytes a cycle), counted from the ingress frame's first beat.

| Point in time | When |
|---|---|
| fire, speculative | 3 cycles after the beat with the Order Book ID's last byte |
| fire, confirmed | 3 cycles after the beat with the last rule field's last byte |
| order's preamble | 1 cycle after fire |
| order's last beat | fire + 1 + the beat of the order's last FCS byte, counted from its preamble |
| ingress FCS verdict | 2 cycles after the ingress frame's last beat |

- The 3 cycles to fire are the FIFO write, the synchroniser and the match register.
- The ingress frame's end comes from its IPv4 Total Length, so it is known before the frame ends.

These follow the trigger path in [latency_budget.md](latency_budget.md); the trigger RTL's tests
are to confirm them. `sw/hal/test_mock_t2t.py` asserts the largest ingress frame that commits for
a given order length and margin.

## Counters and the log

`count[i]` counts reason `i`:

| i | Reason | i | Reason |
|---|---|---|---|
| 0 | `FIRED` | 7 | `KILL` |
| 1 | `COMMITTED` | 8 | `DISARMED` |
| 2 | `POISON_RULE` | 9 | `RULE_MISS` |
| 3 | `POISON_FCS` | 10 | `NOT_OWNED` |
| 4 | `DEADLINE` | 11 | `BAD_TEMPLATE` |
| 5 | `BUSY` | 12 | `MOLD_DUPLICATE` |
| 6 | `NO_CREDIT` | 13 | `MOLD_GAP` |

Counters 14 and 15 are spare.

Every trigger, sent or stopped, writes a 64-byte record to the log ring (`sw.hal.t2t.LogRecord`).
A record holds:
- the reason, the entry, the flow, the send mode and the message type;
- the Order Book ID and the message's sequence number;
- the ingress frame's start cycle; then fire, the order's last beat and the verdict, all
  counted from that start;
- the message's price and quantity;
- the SEQ the order carried, and the credits left.

When the ring is full, new records are dropped, not written over older ones. `T2t.read_log()`
reads the records written since the last call and moves `log_tail`.

## Not yet in the model

The risk gate comes next, with these parts:
- sticky KILL;
- the host heartbeat watchdog;
- a per-flow token bucket;
- a limit on orders outstanding;
- the poison-rate limiter;
- auto-disarm on `O`, link loss, Mold gaps and session ends.

The gate's precedence is part of that work. The model sends a hot frame at once and does not
model it cutting short a host frame on the line, so `preemptions` stays 0.
