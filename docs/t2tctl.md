# t2tctl: rules for the tick-to-trade block

`sw/apps/t2tctl` turns rules people write into the block's tables ([t2t.md](t2t.md)), puts them
live, and runs them. The console's rules editor works through it.

## Rule sets

A rule set is JSON: globals and an ordered list of rules (`ruleset.py`). Unknown keys and values
of the wrong JSON type are refused.

```json
{
  "globals": {"arm_all": true, "max_quantity": 1000, "max_notional": 2000000},
  "rules": [
    {"name": "lift-sima", "order_book_id": 7, "flow": 0, "types": "A", "sides": "S",
     "price_max": 1002, "order": {"side": "B", "quantity": 1, "price": 1002, "time_in_force": 3},
     "credits": 2, "mode": "speculative", "rearm": true}
  ]
}
```

| Rule field | Meaning |
|---|---|
| `order_book_id`, `flow` | the book it arms, and the card flow (order session) its order goes out on |
| `types`, `sides` | the tapped ITCH types (`AECDP`) and message sides (`BS`) that trigger it |
| `price_min`/`price_max`, `quantity_min`/`quantity_max` | bounds on the message's price and quantity |
| `order` | the OUCH Enter Order sent: side, quantity, price, time in force (0 day, 3 IOC, 4 FOK) |
| `credits` | orders it may commit before it disarms; 1 is one-shot |
| `mode` | `speculative` (send at once, poison if the rule fails) or `confirmed` (wait for the fields); one mode per flow |
| `rearm` | take its credits back when the book returns to continuous trading |

The globals are the block's settings (`arm_all`, `deadline_margin`, the watchdog, buckets,
poison limiter, `max_outstanding`, `disarm_ports`), plus two host-side limits: `max_quantity`
and `max_notional` (quantity times price, in price units) per order.

The first rule matching both the Order Book ID and the ITCH message type wins. If its other
checks fail, the block does not try a later rule.

## Validation

`validate(rules, card)` lists every problem; nothing is applied while there are any. It checks:
- field ranges, the globals against their register fields included;
- unique names;
- one mode per flow;
- no two rules for one book that take the same type: the first one would always take it, so
  the second could never fire on it (`T2t.write_cam` refuses such a CAM image too);
- the rule count against the CAM and template slots;
- that each rule's flow is up on the card (owned, session open);
- the order limits;
- with the host book's directory, that the book exists and the quantity is in whole lots.

## Compiling and applying

`compile_image(rules, framers)` builds every table row. Rule `i` is CAM entry `i` and template
slot `i`. A flow's framer is its session's `TcpClient.stamped_frame`: the frame the card sends,
with SEQ, ACK, IP ID, checksums and the Order Token left for the stamper. The first 48 bytes are
the flow's header row and the rest is the template.

`Controller.apply(image)` makes an image live in one bank swap. The tables are written to the
shadow bank and swapped, so a trigger sees the old image or the new one, never a mix. Credits
sit beside the banks, though, so:
- an entry whose rows change is disarmed before the swap and gets its new credits after it;
- an entry whose rows, credits and mode all stay the same keeps the credits it has left, so
  re-applying a rule set after a trade does not hand the spent credits back. Changing a rule's
  `credits` (to 0, to disarm it) or its `mode` sets its credits afresh.

`apply(image, keep_spent=True)` is for a strategy that moves its limits as the market moves. A
changed rule with the name of one in the live image starts with its credits less what that rule
has spent. The controller reads the remaining credits immediately before disarming the entry.
An order fired between those two accesses can escape the count.

`apply` refuses an image larger than the block and builds every register word before its first
write, so a value that does not fit changes nothing. It writes only the global registers whose
value changes: a write of `hb_timeout` restarts the watchdog's count, so re-applying the same
watchdog with each new limit would hide a heartbeat that has stopped.

The controller also covers:
- **KILL:** `kill`, `unkill`.
- **Credits:** `rearm`, `disarm_all`.
- **Re-arming after a state change:** `on_update` with the host book's updates. The card
  disarms a book's entries on every Order Book State message, and a rule with `rearm` gets its
  credits back when the book is continuous again.
- **The log:** `drain` reads it, tallies each rule's outcomes and keeps the disarm events;
  `rule_stats` reports per rule (`RuleStats`: credits left, triggers, commits, poisoned, and
  the gates that held the rest).

## Executors

The same image runs in two places:
- **On the block, over a `CsrBus`:** the card over PCIe or JTAG, or `MockNic(t2t=True)`.
- **The host executor** (`host.py`), for a card without the trigger RTL. It runs the card model
  on the feed frames the host receives. Its orders go out through the order sessions on the
  host rather than the card's stamper. A poisoned order is simply not sent. It is slower, but
  it trades the same rules with the same gates, counters and log.

The host executor takes the feed's group and UDP port and passes only those frames to the
block, as the card's match table does. Feed it the feed received so far before applying rules.
Otherwise the opening Order Book State messages, read late, disarm the new rules. For the same
reason, give the controller a book's state update after the block has seen the message.
