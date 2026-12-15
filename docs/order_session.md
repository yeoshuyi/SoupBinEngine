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
   - **Orders** go through the card's stamp: the host sends each with its Order Token zeroed, and
     the card fills in the next token from its counter.
   - **Heartbeats and cancels** go through the stamp too, without a token.
   - **Replies** still arrive on the host. The host reads them and keeps the card's ACK current.
3. **Take back.** `take_back()` returns the connection to the host, which carries on from the
   card's counter. The card stamps one token per order it sends, the trigger's and the host's.
   Fewer tokens than host orders means some never went out (a frame cut short on the line), and
   `take_back()` raises.
4. **Log out**, or keep the session for the next run. `logout()` needs the connection back on the
   host, and closes it. The server says nothing after a logout: the cancels of orders left resting
   come in the replay of the next login.

The session sends a client heartbeat after a second without sending, on the host and on the card
alike. `server_silent` turns true after 15 s without hearing from the server.

## Tokens

Tokens are 14 decimal digits right after the OUCH message type. The session predicts the token the
card will stamp, so it files each order under that token before the reply comes back. While the
card owns the connection, though, the trigger may send orders of its own at any moment, even
between the host reading the counter and its frame going out. So the session does not predict:
an order entered on the card has an empty `token` until the exchange accepts it. On the host, a send
that raises is still queued and retransmitted by TCP, so the order is filed all the same. Each
partition draws from its own range (`token_base`): with 10^12 per partition, tokens never repeat
across partitions within a day.

## Order state

The session keeps a table of the orders it sent, updated from the replies:

| Reply | Effect |
|---|---|
| `order_accepted` | `LIVE` if the order rests, `DONE` if it never rested (an IOC) |
| `order_rejected` | `REJECTED`, with the reject code |
| `order_executed` | a `Fill`; `DONE` once the whole quantity has traded |
| `order_canceled` | `DONE`, with the reason (user, replaced, not filled, session end) |

The tokens the card stamped while it owned the connection form a range the session knows. The
exchange answers in the order the card stamped, so the first reply for a token in that range
belongs to one of two orders:
- **The oldest host order still waiting**, if the Accepted matches it: book, side, quantity,
  price and time in force. A waiting host order passed over this way never went out, and becomes
  `UNSENT`.
- **Otherwise the trigger's order**, filed from the Accepted and marked `by_trigger`.

Either way, its fills follow as for any other order, including replies that arrive after the
take-back. Two cases are worth knowing:
- A Rejected reply carries only the token. It goes to the oldest waiting host order if there is
  one, and otherwise to the trigger.
- A trigger order identical to a waiting host order may be told apart the wrong way round. That
  is harmless to the books, but the `by_trigger` marks may be swapped.

Fills are filed once per execution number, so a login that asks for messages already read does
not count a fill twice.

Every OUCH reply is also kept in order in `replies`. Replies for other tokens the session did not
send in this run, replayed after a login, are kept there but change no order.

## Testing

`tools/mock_titan/lab.py` runs the whole lab in one process: the NIC model's port 0 cabled to the
lab exchange (see [exchange_sim.md](exchange_sim.md)). `sw/apps/t2tsession/test_session.py` covers:
- two partitions trading through the card, their tokens predicted and unique;
- heartbeats on the host and on the card;
- a cancel on the card, take-back, and a new login from the same port replaying the stream;
- every order state;
- a refused login.
