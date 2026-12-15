# Order sessions

`sw/apps/t2tsession` runs one partition's SoupBinTCP/OUCH session from the host, and hands its TCP
connection to the card so the card can trade on it. One `OrderSession` per partition; each wraps a
`TcpClient` (see [flow.md](flow.md)) on the order port, SFP0 (see [ports.md](ports.md)).

## Life of a session

1. **Log in.** `login()` connects if needed and asks for the server's session from
   `next_sequence`, so a session that logs in again gets back what it missed. After a logout or a
   lost connection, pass `login()` a new `TcpClient` (the same port is fine): the order table and
   the counters carry over, so the replay updates the orders. A rejected login raises
   `SessionError`.
2. **Hand off.** Once logged in, `hand_off(flows, flow)` flushes what the host has in flight and
   gives the connection to a card flow. From then on the card owns SEQ:
   - **Orders** go through the card's stamp (SEQ, ACK, IP ID, checksums) with the session's own
     token. The card's token counter belongs to its trigger.
   - **Heartbeats and cancels** go through the stamp too, without a token.
   - **Replies** still arrive on the host. The host reads them and keeps the card's ACK current.
3. **Take back.** `take_back()` returns the connection to the host, which carries on from the
   card's counter: past the tokens the trigger used.
4. **Log out**, or keep the session for the next run. `logout()` needs the connection back on the
   host, and closes it. The server says nothing after a logout: the cancels of orders left resting
   come in the replay of the next login.

The session sends a client heartbeat after a second without sending, on the host and on the card
alike. `server_silent` turns true after 15 s without hearing from the server.

## Tokens

Tokens are 14 decimal digits right after the OUCH message type. Each partition draws from its own
range of 10^12 (`token_base`), so tokens never repeat across partitions within a day. Within a
range:
- **The lower half** is counted by `next_token`: the host's orders on the host, and the card's
  counter while it owns the connection, which only the card's trigger uses.
- **The upper half** (`host_token`, from `token_base + HOST_TOKENS`) is for host orders sent
  while the card owns the connection. They carry their token, and the card sends them without
  stamping one.

So every token's owner is known when it is used. The trigger may fire at any moment, even
between a host order and its frame going out, and it changes nothing for the host's tokens.

- On the card, an order takes its token only once it is sent: a send that fails never reached
  the card, so the token is used again.
- On the card, a host frame can be cut short on the line when a hot frame takes it; the order
  never reaches the exchange. The exchange answers Enter Orders in the order of the stream, so
  a reply to a later host order on the card marks the earlier unanswered ones `UNSENT`, across
  hand-offs too (a login replays what was missed before anything new). The last one stays
  `SENT` until another host order on the card is answered.
- On the host, a send that raises is still queued and retransmitted by TCP, so the order is
  filed all the same.

## Order state

The session keeps a table of the orders it sent, updated from the replies:

| Reply | Effect |
|---|---|
| `order_accepted` | `LIVE` if the order rests, `DONE` if it never rested (an IOC) |
| `order_rejected` | `REJECTED`, with the reject code |
| `order_executed` | a `Fill`; `DONE` once the whole quantity has traded |
| `order_canceled` | `DONE`, with the reason (user, replaced, not filled, session end) |

The card's trigger sends orders the host never filed. The tokens the card's counter gave while
it owned the connection form a range the session knows. The first reply for a token in that
range files the trigger's order, marked `by_trigger`:
- from an Accepted, with its book, side, quantity, price and time in force;
- from a Rejected, which carries only the token, with those fields empty.

Its fills then follow as for any other order, including replies that arrive after the take-back.
Fills are filed once per order and execution number, so a login that asks for messages already
read does not count a fill twice. A self-trade fills both of its orders.

Every OUCH reply is also kept in order in `replies`. Replies for other tokens the session did not
send in this run, replayed after a login, are kept there but change no order.

## Testing

`tools/mock_titan/lab.py` runs the whole lab in one process: the NIC model's port 0 cabled to the
lab exchange (see [exchange_sim.md](exchange_sim.md)). `sw/apps/t2tsession/test_session.py` covers:
- two partitions trading through the card, their tokens unique;
- heartbeats on the host and on the card;
- a cancel on the card, take-back, and a new login from the same port replaying the stream;
- every order state;
- a refused login.
