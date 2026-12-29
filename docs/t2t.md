# The tick-to-trade block

The tick-to-trade block watches the feed on the feed port. When a tapped message is for an armed
order book, it sends a pre-built order on the order port, through a flow the card owns. This
note describes its register and table map (`csr/t2t.yaml`) and the model of it that runs today
(`sw/hal/mock_t2t.py`). In RTL, `t2t_top` (`rtl/l5_t2t`) holds the registers, the tables, the
risk controls, the host fire, the order emitter and the log, and its test checks it against this
model through the driver. The feed trigger is in it too: its receive front end, `itch_trig_rx`
(`rtl/l4_proto`), reads the feed port's taps, and `t2t_trigger` decides each message's order.
`tb/l5_t2t/test_t2t_top_trigger.py` plays feed frames into the block through the receive MAC's
deframer and compares its orders and log records with the model's.

## Where it sits

The block has its own 128 KB window of the card's address map, at `0x120000`, after the NIC's
register window and its eight ring windows. Its 512-byte register block repeats through the
window. `sw.hal.t2t.T2t` drives it over any bus. `MockNic(flows=N, t2t=True)` puts the model
there.

`rtl/top/top_t2t.sv` puts the block in the NIC: `nic_core` with port 0 as the order port, the feed
decode on `FEED_PORT` as in `top_feed`, and `t2t_top` behind this window, crossed into the line
clock. Its tests run the host-fired order scenario of `tb/lib/t2t_orders.py` on the RTL and compare
everything it observes with the model's run of the same scenario (`tb/top/test_top_t2t_orders.py`),
and check one host fire on the wire with scapy (`tb/top/test_top_t2t.py`).

The feed trigger takes the MAC's early window, aligned stream, classification and FCS verdict
from `FEED_PORT`. The separate `feed_rx` decode stays available on the top's ports.
A hit that passes the gates starts the emitter through registered `go`. Port 0's line mux
and flow stamper pass the order to the low-latency MAC, which can still spoil the FCS on
the emitter's last beat.

`tb/top/test_top_t2t_trigger.py` programs the RTL over AXI-Lite and the card model with
the same rule and flow. It sends one message per frame through the receive SerDes, 66 cycles
apart, on each feed port, in both modes and on both start lanes. Five credits cover one
commit of each tapped type. Between commits, a bad ingress FCS poisons an order in either
mode. An out-of-range price poisons a speculative order and stops a confirmed one. The
final Add Order finds no credit.

The test decodes port 0's transmit words and compares every order byte and the FCS result
with the model. Scapy checks IPv4 and TCP checksums on every commit, along with SEQ, IP ID
and token progression. The driver reads back all eight records per run. The test aligns
the model's clock to the first frame and accounts for the lane-4 byte shift below when
checking `fire` and `order_end`. The first speculative Add Order on port 0, lane 0, took
[18 cycles (111.708 ns) from start block to start block](latency_budget.md#the-feed-trigger-in-rtl).

A reset of the line side alone resets the block but not the crossing. An access that the reset cuts
after the block has taken it, and before the block has answered, is answered SLVERR
(`axil_reset_answer`): it may or may not have taken effect, as with the accesses the crossing's
clock guard refuses. Other accesses are held back while the line reset lasts, so a long one holds
them that long.

## Registers

| Register | What it holds |
|---|---|
| `id`, `version`, `geometry`, `feed_port` | "T2T1", the map version, the table sizes and log size, and the port the trigger listens to (build parameters) |
| `ctrl` | `arm_all` (triggers may fire), `deadline_margin` (cycles) |
| `kill` | sticky KILL: `set`; `clear` only with `key` 0xC1EA in the same write; `killed` reads it |
| `hb`, `hb_timeout` | the host heartbeat: `kick`, `expired`; the watchdog timeout in cycles (0 off) |
| `bucket_period`, `limits`, `poison_period` | the token buckets and the poison limiter: a token every period cycles (0 off) up to the burst; `max_outstanding` (0 no cap); `disarm_ports` |
| `risk_status` | `poison_limited`, sticky (write 1 to clear) |
| `outstanding_cmd`, `outstanding[16]`, `bucket_level[16]` | the host reports a flow's orders done; each flow's outstanding orders and bucket tokens |
| `flow_mode[16]` | per flow: `confirmed` 0 is speculative, 1 is confirmed |
| `bank` | `swap` makes the shadow bank active; `active` reads which bank is live |
| `tbl_addr`, `tbl_wdata`, `tbl_rdata`, `tbl_cursor`, `tbl_status` | the table port (below) |
| `credit_cmd`, `credit_sel`, `credit` | set or add to an entry's credits at once; read them |
| `fire` | the host fires an entry's order (below) |
| `log_head`, `log_tail` | the event log ring: records written, records read (modulo 256) |
| `mold_next_lo/hi` | the next MoldUDP64 sequence number the feed should carry |
| `count[32]` | counters by reason (below) |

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

In RTL the templates are in `lut_banked` (`rtl/l3_infra`): one `ram_sdp` per bank, both in the
datapath clock, so a table may sit in UltraRAM, which has a single clock. Host commands (write a
shadow word, read either bank, swap) reach it one at a time through `cdc_cmd`; the whole block
runs in the line clock, behind one AXI-Lite crossing (`axil_cdc`) from the host clock.
A swap arms six cycles after its write strobe and lands on the first edge with `swap_ok`.
The trigger holds the bank fixed from early block 6 through the third cycle after the aligned
stream's last beat (`t2t_feed_open`). The fourth cycle is free even between back-to-back frames.
A final decision in the third cycle can put registered `go` on that swap edge. Beat 0 reads
the old bank and the emitter selects it as shadow from the next cycle on.
A host fire holds the bank for its decision and the following `go` cycle.

The emitter keeps the bank it started on for both header and template, even if a swap makes
that bank the shadow. Each template read carries its bank through the RAM. A host read of the
same template bank waits for a free read cycle. A host write to shadow headers or templates
waits while an order still uses that bank.

The model's blocking bus completes a swap before returning. A caller driving register strobes
can post the write with `wait_for_swap=False` and call `advance_swap` at each cycle's end with
the feed window above. The frame uses the image active at lookup, including a swap that lands
after the start of the frame but before block 6.

The rules are in `t2t_rule_tbl` (`rtl/l5_t2t`): two banks of 64 rows of 8 words in distributed
RAM. The trigger reads the matched entry's whole row from the active bank in the cycle the CAM
gives the hit, with no register on the way. The type and side masks of word 0 are also kept in
registers for every entry, written and swapped with the rows, so the CAM knows which entries
take a message's type before any row is read. A host access to the rules never waits for the
hot path.

`t2t_tables` (`rtl/l5_t2t`) is the indirect port in RTL. It drives the CAM, the rules and the
templates (each template slot split into even and odd 32-bit words, so the emitter reads a whole
8-byte beat at once), the header rows (`t2t_hdr_regs`, in registers, double-banked) and the log's
read port. It fetches the word at the cursor whenever the cursor moves, so `tbl_rdata` is ready
when read, and raises `busy` until then; `busy` holds the next host access in the clock crossing.
A command takes 1 to 22 cycles before any wait for a bank or read port. With continuous input
blocks, the swap edge falls within one frame plus four cycles of the strobe. A pause in the
feed extends the wait by the pause. Every host access behind the command, including `kill`,
waits until it finishes, including the cursor read after the swap. A CAM entry keeps only valid,
flow and slot of its word 1. The other bits read back 0.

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
   (`MOLD_DUPLICATE`). A jump ahead is a gap (`MOLD_GAP`), and it carries on from there. A
   heartbeat ahead of the expected number is a gap too. Either one disarms every entry (below).
   An Order Book State (`O`) message disarms the entries armed on its book.
2. **Tap.** It reads the Order Book ID of an `A`, `E`, `C`, `D` or `P` message, and compares it
   with the active CAM. The lowest valid entry with that ID whose rule takes the message type is
   the match. Other messages, and books not in the CAM, are not triggers.
   In RTL the CAM is `obid_cam` (`rtl/l3_infra`): 64 register entries, each a `cam_entry` that
   compares the ID's bytes in the cycle they arrive, so the match is known one cycle after the
   last one, with no RAM read on the way. The message type comes first, so the entries whose
   rule takes it are known by then (`take`), and the lowest matching entry gives the flow and
   template slot. The entries are banked in registers and swap with the other tables.
3. **The risk gate.** The first gate that applies stops the trigger, in this order (`GATES` in
   the model; the contract for the RTL's `risk_gate`):

   | Reason | Stops it when |
   |---|---|
   | `KILL` | the card is killed |
   | `WATCHDOG` | the host heartbeat expired and no kick has come since |
   | `DISARMED` | `ctrl.arm_all` is clear |
   | `NO_CREDIT` | the entry has no credits |
   | `NOT_OWNED` | the entry's flow is not the card's |
   | `BAD_TEMPLATE` | the flow's header row is empty |
   | `OUTSTANDING` | the flow has `max_outstanding` committed orders not yet reported done |
   | `BUCKET` | the flow's token bucket is empty |
   | `POISON_RATE` | the poison limiter is empty (this also raises `poison_limited`) |
   | `RULE_MISS` | confirmed mode only: a rule fails |
   | `BUSY` | an order of any flow is still in flight (one MAC sends one frame at a time), until the card has seen how it ended (see "BUSY" below) |
   | `DEADLINE` | the ingress FCS verdict would come later than `deadline_margin` cycles before the last cycle the order can be poisoned in |

   Hard stops come first, then the entry's arming, the flow, the rate limits, the rules, and the
   line's timing last.

   The gates from `KILL` to `POISON_RATE` see the state one cycle before the decision.
   A watchdog expiry or token refill on the decision cycle reaches them too late. The rules,
   `BUSY` and `DEADLINE` are checked at the decision. An accepted order reserves the line and
   spends a token then. The bucket level changes one cycle later and the gate sees the change
   after two cycles. If the order spent the last token, the next decision still sees `BUSY`
   for one cycle. After that an empty bucket gives `BUCKET` ahead of `BUSY`.

4. **Send.** The order goes out (`FIRED`). When the order port reports that the MAC has taken its
   last beat (`hot_tx_end`), it commits if the rules passed and the ingress frame's FCS is good
   (`COMMITTED`). A committed order advances the flow (SEQ, IP
   ID, Order Token) and takes one credit. Otherwise the order is poisoned with a bad FCS:
   - `POISON_RULE`: speculative mode, and a rule failed;
   - `POISON_FCS`: the ingress FCS was bad or its verdict came too late to clear poison;
   - `BAD_TEMPLATE`: the frame does not belong to its flow, so the stamper poisons it.

   A committed order also takes a token from its flow's bucket and counts as outstanding until
   the host reports it done (`T2t.report_done`). A poisoned order changes nothing (no SEQ, no
   token, no credit) except that it takes a bucket token and a poison token. The bucket token
   goes at the decision. Everything else waits for the order's last beat, when the card knows how
   the order ended: the credit, the outstanding count, the poison token, the counter and the log
   record. A decision then or one cycle later still sees the old credit and stops on `BUSY`.
   A disarm in the cycle of `hot_tx_end`, or before, wins: the commit leaves the
   credit at 0.

### What counts as a feed packet, and where the card differs

A feed packet is UDP over IPv4 without options, in a frame the match table sends to the hot path.
A fragment or a VLAN-tagged frame is not one, for the card or the model.

The RTL's receive front end (`itch_trig_rx`) places each message's Order Book ID on the MAC's
early view of the frame, and differs from the model in these cases:

| Case | Model | Card |
|---|---|---|
| a UDP length that disagrees with the frame's bytes | the message list ends with the frame | it ends with the UDP length, and a payload under the 20-byte MoldUDP64 header is no packet |
| ID compare | beat with the last ID byte | same on lane 0, up to 1 cycle later on lane 4 |
| `O` compare | with its message | up to 1 cycle later on lane 0 and 2 on lane 4 |
| duplicates faster than one per cycle | one record each | one per cycle until the next frame |
| lane-4 byte arrival | frame-relative beats | bytes in lanes 4–7 arrive one block later |
| registered head of a later message | no wait | on lane 4 the type can be ready one cycle after the deciding byte, even in lanes 0–3 |
| simultaneous confirmed and speculative decisions | separate cycles | speculative waits 1 cycle |
| `flow_mode` write during a frame | mode when the model is given the frame | mode at the match |
| MoldUDP64 or `O` disarm | at `sof` | at the packet header or the `O` compare |
| stopped trigger | logged at decision | logged when price and quantity arrive |

On a lane-4 frame, bytes in lanes 4 to 7 of each frame-relative beat arrive one block later.
This applies even to the first message. A speculative `P` needs the last ID byte at offset 93,
and a confirmed `C` needs the last price byte at offset 119. The later block can move both
`fire` and `order_end` by one cycle. That can give an order time to pass `DEADLINE` or keep
the next order `BUSY` for another cycle. A confirmed decision can also coincide with the next
speculative decision on lane 4.

The first message takes its type from the early window. Later messages also wait for the
registered type from the aligned stream. On lane 4 without pauses this is three cycles after
the early block numbered `type_offset // 8`. The later of that cycle and the deciding byte's
block determines the timing. For example, a later `D` starting at byte 210 has its ID at
byte 226 and its side at 227. Both are in block 28, but the type is ready in cycle 29.
The two delays overlap. For this `D`, speculative fire moves from 32 to 33 and confirmed
fire from 33 to 34, counting from `sof`.

An `O` only disarms, and the next compare can follow it by just one cycle. If a previous
frame's order ends between `sof` and a disarm, the card logs the commit first. The credit ends
at zero either way. Duplicates under seven bytes can arrive faster than the card logs them.
The next frame discards any remaining duplicate records, but the entries stay disarmed.

For a message cut short, the card logs a stop at the frame's verdict. Commits and other stops
keep their order behind it, but a later `O` disarm in that packet can be logged first. On lane 4,
a confirmed stop delayed by one cycle can coincide with the next `O` disarming the same book.
The card then records zero credit where the model records the credit before the disarm.

The model and the card count every message, including consecutive messages shorter than
4 bytes. Empty messages have no type byte. The card skips all messages under 4 bytes before
`msg_head` selects the trigger heads, so a following message in the same beat can still trigger.


- **KILL** is sticky. A write of 0, or `clear` without the key, leaves it set.
- **The watchdog.** With `hb_timeout` set, the card expects a `kick` at least that often. Writing
  `hb_timeout` starts the count afresh, so turning the watchdog on late does not expire it. When
  a kick is late, the watchdog expires at last kick + timeout. Every entry is disarmed, and the
  `WATCHDOG` gate stops triggers until the next kick. Re-arming (credits) is the host's job.
- **Token buckets.** Each flow gets a token every `bucket_period` cycles, up to `bucket_burst`.
  A hot frame takes one. Raising the burst adds no tokens; only time does. At reset a flow
  gets a token every 3,836,429 cycles (1/42 s) up to 8, so it sends at most 50 orders in any
  second: the exchange's per-OUCH-ID throttle.
- **The poison limiter** works the same way on poisoned frames (`poison_period`,
  `poison_burst`; one a second, burst 4, at reset).
- **Outstanding orders.** The card cannot tell when the exchange is done with an order, so the
  host reports it (filled, canceled or rejected) through `outstanding_cmd`.

In RTL these are `rtl/l3_infra/kill_latch.sv`, `hb_watchdog.sv` and `token_bucket.sv` (one bucket
per flow, and one for the poison limiter). Their tests drive random register writes, kicks and
takes, and check each cycle against the card model, which is looked at every cycle:
- A write with both `set` and a keyed `clear` leaves the card killed.
- `hb_timeout` has a write strobe, so a write of the same value restarts the count too. Within a
  cycle the model checks the timer before it takes a write, so the RTL compares against the
  previous cycle's timeout. A kick or a timeout write in the cycle the old timeout runs out still
  lets that expiry through.
- A bucket that is full stays a whole period from its next token, so a take from a full bucket
  gets its token back `bucket_period` cycles later. A new `bucket_period` takes effect from each
  bucket's next token, or at once for a full bucket: a wait under way keeps the period it started
  with. Going from a long period to a short one, a bucket that is refilling waits out the long
  one first.

In RTL the gate is `rtl/l3_infra/risk_gate.sv`. Each cycle it registers every entry's first
stopping gate, so at decision the answer is one lookup by the matched entry, and the bucket's take
never waits on that cycle's tokens. It also gives all of them at once (`reasons`), for the feed
trigger, which picks its entry itself. `poison_limiter.sv` is a `token_bucket` with the sticky
`poison_limited` flag. The flag rises on a `POISON_RATE` stop, or when a poison leaves the
limiter empty, and a rise wins over the host's clear in the same cycle. `outstanding.sv` keeps
each flow's count. In a cycle the host's report comes first, then the commit, as in the model.

### Auto-disarm

These events take the credits of the entries they cover. Each is counted and logged; re-arming
is always the host's.

| Event | Reason | Entries |
|---|---|---|
| a MoldUDP64 sequence number already seen (out of order) | `MOLD_DUPLICATE` | all |
| a jump ahead in sequence, by a message or a heartbeat | `MOLD_GAP` | all |
| an Order Book State (`O`) message for an armed book | `DISARM_STATE` | that book's armed entries, one record each |
| block lock lost on a port in `disarm_ports` (port 0 at reset) | `DISARM_LINK` | all |
| RST or FIN, or a SoupBinTCP End of Session (`Z`), from the exchange on a card-owned flow | `DISARM_SESSION` | that flow's armed entries |
| the watchdog expiring | `WATCHDOG` | all |

- An `O` message disarms whatever the new state is; the host re-arms if trading continues.
- The session watch reads the SoupBinTCP packets from the start of each segment's payload.
- In a record, entry 255 means every entry, and 254 several. A `DISARM_LINK` record carries the
  port in its flow field, one record per port lost.
- A Mold duplicate or gap disarms and logs once per message, so a replayed packet of many
  messages writes many records.
- The NIC tells the block when a port's lock changes, so a flap between two frames still
  disarms.

The model brings its timers up to date whenever the host or a frame touches the block. Each
event is stamped with the cycle it happened in: last kick + timeout for the watchdog.

In RTL the credits are `rtl/l3_infra/arm_credit.sv`. In one cycle a committed order takes its
credit (never below 0), then the host's set or saturating add lands, then a disarm clears. The
session watch is `flow_watch.sv`, on the order port's receive stream:
- It walks the SoupBinTCP packets of a segment eight bytes a beat, up to four packet starts a
  beat, the most an 8-byte beat can hold.
- A packet counts only when its type byte is inside both the frame and the IPv4 length.
- It reports a flow's end three cycles after the segment's last beat, stamped with its start of
  frame.

`disarm_events.sv` takes every event of a cycle at once and clears its entries in that cycle. It
then gives the records one a cycle, in the model's order: watchdog, port 0, port 1, session,
Mold, then the state message's entries from the lowest. An event sees what the ones before it in
the cycle left armed. After a watchdog expiry or a link loss nothing is armed, so a session end
in the same cycle logs nothing and a state message logs no entries. Two cycles' records can wait
in its queue. A cycle that finds the queue full still clears its entries, but loses its records
and raises `lost`.

The events pick their entries from the credits as they stand at the start of the cycle, before
that cycle's commit and host write. An entry whose last credit commits in the cycle of a session
end is still cleared and logged. Credits the host gives an unarmed entry in the cycle of an
event on it survive, as if the host wrote one cycle later. Credits it gives an armed entry are
cleared.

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

In RTL the check is `t2t_rules` (`rtl/l5_t2t`), in `t2t_trigger`. It takes the rule
row as the rules table stores it, the message's type and side bytes, and its price and quantity,
each with a flag that says the type has the field. One cycle later it gives `pass`, which is
`Rule.passes` and the type mask together, and a flag for each check, so that a type the rule does
not take (not a trigger) is told apart from a rule that fails. Its two bounds checks are
`range_cmp`, `lo <= x <= hi`, signed for the price and unsigned for the quantity, also one cycle.

### Several rules on one book

A book can have more than one CAM entry, as long as no message type is in two of their type
masks. For example, entry 0 can buy on `A` offers for book 42 while entry 1 sells on `P` trades
for the same book. Each entry keeps its own credits, flow and template.

A type in two masks is refused (`check_cam`, and `validate` in `t2tctl`). The CAM takes the
lowest matching entry, so the higher entry could never fire on that type. A rule that never
fires would still look armed, and it would hide a mistake in the rule set. With no shared types,
the result does not depend on entry order: one message matches at most one entry.

The cost is that a rule cannot fall back to a second one on the same type, for example a tight
price band first and a wider band second. Narrowing on the side mask has the same limit. That
case needs a priority encoder over the rule checks, not over the CAM. The block does not do
this, since every rule check would then sit on the trigger path.

### Send modes and timing

Time is in card cycles (8 bytes a cycle), counted from the ingress frame's first beat.

| Point in time | When |
|---|---|
| fire, speculative | 4 cycles after the beat with the Order Book ID's last byte |
| fire, confirmed | 5 cycles after the beat with the last rule field's last byte |
| order's preamble | 1 cycle after fire |
| order's last chance to be poisoned (`poison_at`) | fire + ceil(length / 8) - 1: the emitter's last beat |
| order's last beat | fire + 1 + the beat of the order's last FCS byte, counted from its preamble |
| ingress FCS verdict | 7 cycles after the ingress frame's last beat |
| `hot_tx_end`: the commit or poison | the emitter's last beat + 2; a host fire's emitter starts a cycle after fire |
| last `BUSY` cycle | `hot_tx_end` + 1 |

- **Fire.** The four cycles are the FIFO write, synchroniser, match register and registered
  `go`. Confirmed mode adds the rule comparison. The decision to take or stop the order
  precedes its logged fire by one cycle. A stop records when the order would have started.
  Both modes start the emitter at fire and keep `TX_START` at one cycle.
- **Verdict.** The first cycle in which a registered poison can use `eth_rx_fcs`'s verdict.
  `fcs_valid` itself comes after the clock crossing, the deframer's register and the check's two:
  counted from the beat of the last FCS byte, 5 or 6 for a frame starting in lane 0 and 6 for one
  starting in lane 4 (`tb/l0_eth/test_eth_rx_ll.py`). The poison is registered, which adds one:
  `tuser` runs through `line_mux` and the flow stamper into the MAC, and no combinational path
  from the receive check joins it. The model has no start lane, so it takes 7. The ingress
  frame's end comes from its IPv4 Total Length, so the figure is known before the frame ends.
- **Poisoning.** The poison is `tuser` on the emitter's last beat, which it hands over
  ceil(length / 8) - 1 cycles after it starts. That is 2 or 3 cycles before the order's last
  beat on the line (`order_end`), which is what the log record gives.
- **BUSY.** The commit or poison lands at `hot_tx_end`, and the risk gate, which answers from
  registers, shows it two cycles later. So `BUSY` lasts through the cycle between. A decision there
  would still see the credit and the outstanding count from before the order. Against
  `order_end`, the last `BUSY` cycle is:

  | Order's length mod 8 | trigger | host fire |
  |---|---|---|
  | 0, 5, 6, 7 | `order_end` | `order_end` + 1 |
  | 1 to 4 | `order_end` + 1 | `order_end` + 2 |

  These are the figures of a quiet line. The card is later by one cycle for each transmit gearbox
  pause, and later behind a host frame. Both are measured on the real MAC
  (`tb/top/test_top_t2t.py`).
- **Margin.** The margin must cover every receive gearbox pause in the ingress frame, about
  one for each 256 bytes. The fire cycle carries the pauses before it and the frame's end carries
  the rest, but the length-based prediction counts none. A transmit pause delays the emitter's
  last beat, which only helps. The default margin of 2 always covers the first message in a
  packet, which passes the gate only in frames up to about 216 bytes. A later message in a packed
  frame over about 512 bytes can see 3 or more pauses; with a small slack the card then sends the
  order poisoned and logs `POISON_FCS`, although the ingress FCS was good. The emitter never
  commits an order ahead of a good verdict.

In RTL the `DEADLINE` gate is `deadline_check` (`rtl/l5_t2t`), one for each flow in
`t2t_trigger`. It takes the ingress frame's IPv4 Total Length, the fire cycle (which carries
the send mode), the flow header row's length and `deadline_margin`. One cycle later it gives
`late`, the model's `verdict + deadline_margin > poison_at`, with that `verdict` and the
`order_end` for the log record. As in the model and `t2t_fire`, a header length above 240 bytes
counts as 240.

The fire times follow the trigger path in [latency_budget.md](latency_budget.md), and the block's
tests check them against the RTL. The verdict is measured on the receive MAC
(`tb/l0_eth/test_eth_rx_ll.py`) and the emitter's last beat on the block
(`tb/top/test_top_t2t.py`). `sw/hal/test_mock_t2t.py` asserts the largest ingress
frame that commits for a given order length and margin.

## One order in flight

`t2t_inflight` (`rtl/l5_t2t`) holds the order from the decision through its last beat, whoever fired
it. A requester reads `busy`, which comes from registers, and gives its order in the cycle it
decides. A host write that meets a trigger decision waits until the first cycle without a
trigger decision, even if the trigger stops. A write that meets only the registered `go`
needs no arbitration delay. It already sees the reserved line as `BUSY`.

It also gives `t2t_emit` the poison level, which is `tuser` on the order's last beat. A trigger's
order is poisoned until the card has seen a good FCS verdict, so a frame whose verdict is late
cannot commit, and for good once the verdict is bad or the rules fail. The level is registered:
it follows the verdict by one cycle, the one the timing table counts. The end of a poisoned order is
`POISON_RULE`, else `POISON_FCS`, else `BAD_TEMPLATE` (the stamper's), as in the model.

The model waits the same cycle: a fire it is given in a cycle in which its trigger decides is
timed from the next one.

## A host fire

Writing `fire.entry` sends that entry's order now, as a trigger with no feed message behind it.
So the host can trade on the card's flows too, risk-gated.
- The risk gates and `BUSY` apply as for a trigger, with the write's cycle as fire. The gates
  see the cycle before.
- `RULE_MISS` and `DEADLINE` do not apply, and neither do the feed's poisons. A CAM row that is
  not valid stops the fire as `BAD_TEMPLATE`.
- The order is the flow's header row and the entry's template, stamped by the flow stamper as
  a trigger's order is. It commits or is poisoned on its last beat, as above.
- On the card the order starts early: `t2t_emit` asks the MAC to start (`tstart`) and presents
  beat 0 in the cycle it is handed the order, so the start block need not wait for beat 0 to pass
  the transmit mux's register. On a quiet line the start block leaves 3 cycles after the fire
  write (the later of its address and data handshakes at the block): 2 to the fire decision,
  then 1, the model's time from fire to the start block. A transmit gearbox pause adds one; a
  host frame on the wire or the gap after it delays the start, or the host frame is cut
  (`docs/flow.md`).
- It counts and logs as a trigger does, with the write's cycle as `sof`, 0 as `fire`, and no
  message type, Order Book ID, sequence number, price or quantity.
- The commit or poison lands at `hot_tx_end`, when the NIC reports the order's last beat taken,
  because the stamper can still poison the frame until then. On the card `t2t_inflight` holds the
  one order in flight until then, for the host fire and the feed trigger. On a quiet line
  `hot_tx_end` is 0 or 1 cycles after `order_end` for a host fire (1 when the length mod 8 is 1
  to 4), and the model's is the same: see "BUSY" above. A host that reports an order done must
  let the card's clock pass `hot_tx_end` first. A real card's clock always runs; a model's moves
  only with the frames and steps it is given.
- On the card, each cycle the transmit gearbox pauses moves the start block, `hot_tx_end` and the
  end of `BUSY` by one, and a host frame ahead moves them further. The model has neither, so
  compare a card with it by outcome where the line is not quiet.
  `tb/top/test_top_t2t.py` checks these times and the start block's on the real MAC.
- A record's `tcp_seq` is the SEQ the flow stamper wrote into the order, which the NIC reports
  on `hot_tx_seq_valid` and `hot_tx_seq` as the frame's first beat leaves.
- A header row's length above 240 is sent as 240 bytes, the whole template slot. `BUSY` and the
  record's `order_end` are timed from those 240 bytes, on the card and in the model.
- A fire in the cycle after an order's `hot_tx_end` still sees the gates from before its commit,
  since the risk gate answers from registered state; the card has logged the commit already, so
  if a gate stops the fire, its record comes after the commit's.
- The card's log reads a commit's `credit` a cycle after the commit, so a host write of that
  entry's credit in the commit's own cycle shows in the record; the model applies the write after.

## Counters and the log

`count[i]` counts reason `i` (`sw.hal.t2t.Reason`):

| i | Reason | i | Reason | i | Reason |
|---|---|---|---|---|---|
| 0 | `FIRED` | 8 | `DISARMED` | 16 | `OUTSTANDING` |
| 1 | `COMMITTED` | 9 | `RULE_MISS` | 17 | `POISON_RATE` |
| 2 | `POISON_RULE` | 10 | `NOT_OWNED` | 18 | `DISARM_STATE` |
| 3 | `POISON_FCS` | 11 | `BAD_TEMPLATE` | 19 | `DISARM_LINK` |
| 4 | `DEADLINE` | 12 | `MOLD_DUPLICATE` | 20 | `DISARM_SESSION` |
| 5 | `BUSY` | 13 | `MOLD_GAP` | 21 | `LOG_DROP` |
| 6 | `NO_CREDIT` | 14 | `WATCHDOG` | | |
| 7 | `KILL` | 15 | `BUCKET` | | |

Every trigger, sent or stopped, writes a 64-byte record to the log ring (`sw.hal.t2t.LogRecord`).
A record holds:
- the reason, the entry, the flow, the send mode and the message type;
- the Order Book ID and the message's sequence number;
- the ingress frame's start cycle; then fire, the order's last beat and the verdict, all
  counted from that start;
- the message's price and quantity;
- the SEQ the order carried, and the credits left.

Disarm events write a record too, with the event's cycle as its start. When the ring is full,
new records are dropped, not written over older ones, and counted as `LOG_DROP`. `T2t.read_log()`
reads the records written since the last call and moves `log_tail`.

## Golden reference

`tb/lib/golden.py` is what a full-path test of the block compares against. Given a table image and
a stream, `golden.run(image, stream)` says which orders go on the wire, byte for byte, and why
nothing went out for the rest. It holds no model of its own: the image is written into
`MockNic(t2t=True)` by the host's driver and rule-set compiler, the stream is played into it, and
what the model does is collected.

### The image

`TableImage` is what the host programs. In YAML (`golden.load_image`):

```yaml
flows:                       # connections handed to the card; addresses come from the lab profile
  - {flow: 0, seq: 1000, ack: 5000, ip_id: 7, token: 100}
globals: {arm_all: true}     # the risk settings, as in a rule set (docs/t2tctl.md)
rules:                       # rule i is CAM entry i and template slot i
  - {name: r, order_book_id: 7, types: A, sides: S, price_max: 99, mode: confirmed,
     credits: 3, order: {side: B, quantity: 1, price: 100}}
feed: {port: 0, group: 239.1.1.1, udp_port: 31001}    # the defaults
preempt: false               # a hot frame may cut a host frame
```

`rules` and `globals` are a rule set as `t2tctl` takes it, and are checked the same way. The
header rows are built from each flow's frame head, the templates from each rule's order.

### The stream

A list of events in the order they happen:

| Event | What happens |
|---|---|
| `FeedFrame(data, bad, at, verdict_delay)` | a frame on the feed port; `bad` fails its FCS |
| `Wait(cycles)` | the line is idle |
| `Fire(entry)`, `Kick()`, `Kill(on)`, `Done(flow, orders)`, `Arm(entry, credits)` | the host's writes |
| `HostSend(flow, cut)` | a host heartbeat frame on the flow; `cut` marks it pre-empted |
| `Link(port, up)` | a port loses or gains block lock |
| `OrderPort(flow, kind)` | the exchange ends the flow's session: `rst`, `fin` or `end_of_session` |

Frames follow each other back to back at line rate. `pcap_stream(path, timed=True)` starts each at
its capture time instead, or as soon as the line is free.

### The outputs

`Result.decisions` has one `Decision` for every trigger and host fire, in the order the card logs
them: a stop at once, an order's commit or poison on its last beat.

| Field | Meaning |
|---|---|
| `msg` | (MoldUDP64 sequence number, index in its packet); `None` for a host fire |
| `entry` | the CAM entry |
| `outcome` | `COMMIT`, `POISON` (sent with a bad FCS) or `SUPPRESS` (nothing sent) |
| `reason` | the `Reason` of the log record |
| `order` | the frame on the wire, stamped, without FCS; `None` when suppressed |
| `busy_slack` | cycles from the previous order's last `BUSY` cycle to this decision: `BUSY` at 0 or below |
| `deadline_slack` | `poison_at`, less `deadline_margin`, less the verdict: `DEADLINE` below 0 |

The slacks are set for a trigger that got as far as the `BUSY` gate (`None` otherwise). A host
fire has no `deadline_slack`, and there is no `busy_slack` before the first order.

`Result` also has the log `records` (all of them, even those a full ring drops), the disarm
`events` among them, the `counters` as with a host that never reads the ring, the `credits` left,
and the `host_frames` as sent.

For an unplaced stream these are quiet-line times. A gearbox pause, a different start lane
or a host frame can change the outcome near a gate boundary. That changes later credits,
SEQ and tokens too. Use the actual frame placement for an exact comparison.

### Golden replay on RTL

`tb/top/test_top_t2t_golden.py` runs all 39 T0 scenarios through the MACs of `top_t2t`,
once with every rule speculative and once with every rule confirmed. The YAML `expect`
checks stay in `tb/lib/test_golden.py`, with the scenario's original mode and timing.
The board test compares with `golden.run` in two passes.

1. **Place the stream on the card.** The driver puts each feed start four blocks into a
   32-block RX gearbox period (33 words). It records the first data block's cycle as
   `FeedFrame.at` and checks the block times against the descrambler. It also dates host
   events in card cycles. A timestamp must fall in the window below before the model can
   use it.
2. **Replay the placed stream.** The model gets those frame times, host starts and waits
   up to the observed strobes and link changes. A session end carries the frame's start
   stamp and the stream resumes at `flow_end`. The test checks decisions and both slacks,
   records including those dropped by a full ring, disarms, counters, credits and host
   frames. Each order must match byte for byte before FCS. Scapy checks each flow's
   committed segments in wire order. Every poison must fail FCS. The
   [fabric probe](latency_budget.md#the-feed-trigger-in-rtl) checks each feed order's
   depth and requires a good ingress verdict before the last beat of each commit.

| Event on the card | Required timing in card cycles |
|---|---|
| Register write strobe | 6 or 7 after the later AXI-Lite address and data handshake |
| Host frame start | 12 or 13 after the `tx_head` handshake |
| Session end | Last stripped RX beat 13 after the frame stamp, then `flow_end` 3 later |
| Block lock | Fall 20 after the start of the line break, rise 69 after restoration |

The bench pins the reset and `host_clk` phases, including a different first host edge for
`synth_packed`, to keep the chosen starts clear of TX gearbox pauses that golden does
not model. The initial host delay depends on the cage because setup finishes at
a different phase. The bench checks that the two host fire strobes land 25 or 26 cycles
apart, on the last busy cycle or the first free cycle respectively.
The feed and its link break follow the selected cage. Session frames and TX stay on port 0.

The test-only `extra_delay` hook adds one cycle for each RX gearbox pause before the
decision. On lane 4 it first applies `lane4_delay` from `tb/lib/trig_feed.py`, taking the
later of the shifted deciding byte and the registered message head. Pauses count up to
the block each path needs. The two head registers keep advancing during a later gap.
The gate and log still use the IPv4 length to predict the verdict.
Separately, `FeedFrame.verdict_delay` adjusts the model's time
to clear poison for the RX pauses to the terminate block and the final beat alignment.
It defaults to zero. The bench checks this timing against the probe's actual FCS verdict.

For example, in the full `synth_packed` run on lane 4, confirmed message 303 fires at
cycle 138. The predicted verdict at 157 plus the two-cycle margin just meets the last
emitter beat at 159 on a quiet line. Four RX pauses put the first usable verdict at
161. The order must go out with a bad FCS and log `POISON_FCS`, even though the feed
frame was good. The comparison stays exact at zero slack.

### Trigger coverage and closure

`tb/lib/t2t_cover.py` samples observed records, order starts, feed bytes and host strobes.
Each combination of mode and start lane has its own directed L5 test in
`tb/l5_t2t/test_t2t_top_trigger.py`. Each must hit all 317 cells below. Shared bins count
once in the total of 1,185 distinct cells. No bins are excluded.

| Cross | Cells per slice | What is sampled |
|---|---:|---|
| X1 | 270 | A, E, C, D, P × first or later type offset modulo 8 × commit, FCS poison, rule failure, deadline, busy or no credit |
| X2 | 10 | First or later × deadline slack ≤ −2, −1, 0, +1 or ≥ +2 |
| X3 | 4 | Busy slack ≤ −1, 0, +1 or ≥ +2 |
| X4 | 18 | Eight risk gates for both trigger and host, plus host commit and busy |
| X5 | 9 | Gap, duplicate, heartbeat, both state lengths, link loss and three session ends |
| X6 | 3 | Untapped type, unarmed book or masked type, with no order or record |
| X7 | 3 | Host fire at trigger decision, at registered `go` or during an order |

Only decisions reaching a gate count towards its slack bins. X3 exercises the
`pending` and `ended` terms of `t2t_inflight.busy`. The L5 port stub masks the
`line_left` term, which `tb/l5_t2t/test_t2t_inflight.py` checks independently.
Each directed test dumps `coverage-<mode>-lane<lane>.yaml` in its simulation build
directory and calls `Coverage.closed` on its own slice. Random L5 and board runs write
separate counts. A hit in another run cannot fill a hole in the directed test.

### Adding a scenario

Add an entry to `tb/lib/scenarios.yaml`; `tb/lib/test_golden.py` runs each as a test case. It
needs a `name`, a `tier` and an `image`, one source of frames, and `expect`:

- `stream`: a hand-built feed. A message entry (`add`, `execute`, `execute_with_price`, `delete`,
  `trade`, `state`, with the fields that matter) is one packet in one frame; `packet` puts several
  in one; `seq`, `bad` and `times` change an entry; the other entries are the events above.
  `spacing` sets the idle cycles before each frame (default 1000).
- `synth`: a `tools/synth_titan_feed` configuration, plus `one_per_frame` and `spacing`. Rules name
  their book by rank (`book: 0` is the busiest), and are armed after the session's opening states.
- `capture`: a pcap under `TESTDATA_DIR` (`glob`, `limit`, `arm_after`). Books come from its Order
  Book Directory, and each order is one round lot. It is skipped without a capture.

Write the expectation from what the scenario is built to show, with the reasoning in a comment
(`reasons`, `msgs`, `events` as records per reason, `credits`, `host_frames_bad`, or a property of a synthetic feed such
as `rule_split`), not from a run's output. Every scenario's orders are also checked: checksums,
SEQ, IP ID, token and fields.

## TX pre-emption

With `preempt_en` set, a hot order can cut a host frame on port 0. In the model a hot
frame goes out immediately, so `MockNic.cut_host` selects the host frame to cut. The model
keeps the whole unstamped slot marked bad, counts all its bytes in `tx_bytes` and increments
`preemptions` and `tx_fcs_errors`. The MAC sends only the prefix followed by an error block
without an FCS. In both cases the cut leaves the flow unchanged and adds no retransmit entry.

In `preempted_host_frame` the bench stages the heartbeat in the TX ring and times the
`tx_head` write so the trigger catches it on the line. It checks the full slot at the ring
reader and the first one or two beats followed by the error on the wire. The probe checks
the four cycles from cut request to hot start and subtracts that delay when checking the
quiet-line budget.
