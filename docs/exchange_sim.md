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
