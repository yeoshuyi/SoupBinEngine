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
   - **Heartbeats and cancels** use the same stamp without advancing the token counter.
     A Cancel carries the original order's token.
   - **Replies** still arrive on the host. The host reads them and keeps the card's ACK current.
3. **Take back.** `take_back()` returns the connection to the host, which carries on from the
   card's counter: past the tokens the trigger used.
4. **Log out**, or keep the session for the next run. `logout()` needs the connection back on the
   host, and closes it. The server says nothing after a logout: the cancels of orders left resting
   come in the replay of the next login.

The session sends a client heartbeat after a second without sending, on the host and on the card
alike. `server_silent` turns true after 15 s without hearing from the server.

## Tokens

Tokens are 14 decimal digits right after the OUCH message type. Each `OrderSession` defaults
to `token_base=1`. If you create sessions for multiple partitions, choose distinct bases and
allow room for both counters. The [console](../sw/apps/console/runtime.py) budgets 10^12
tokens per partition. The session does not stop `host_token` at the next partition's base.

- **The lower half** is counted by `next_token`: the host's orders on the host, and the card's
  counter while it owns the connection, which only the card's trigger uses.
- **The upper half** (`host_token`, from `token_base + HOST_TOKENS`) is for host orders sent
  while the card owns the connection. They carry their token, and the card sends them without
  stamping one.

A host order keeps its token even if the trigger fires before the frame goes out.
Only an order the card commits, fired by its trigger or by the host, advances its token counter.

- On the card, an order takes its token only once it is sent: a send that fails never reached
  the card, so the token is used again.
- If a hot frame cuts a host frame short, the client
  [retries it up to three times](#recovering-from-loss).
- On the host, a send that raises is still queued and retransmitted by TCP, so the order is
  filed all the same.

## Recovering from loss

The session does no resending of its own: its `TcpClient` does (see
[flow.md](flow.md#the-hosts-tcp-client)). While the card owns the connection:
- **Lost after it went out.** A frame the card sent, whether the trigger's order or a host order,
  Cancel or heartbeat it stamped, is resent from the card's retransmit ring: the copy as it went
  out, with the current ACK number. It keeps its SEQ and token, so the exchange takes it once.
- **Cut short on the line.** A host frame a hot frame cut never took a SEQ and is not in the ring.
  The client sends it again through the card's stamp, so it now follows whatever was sent after
  it. The one case where that matters is a Cancel that went out before the order it cancels: the
  exchange ignores it, so the session sends the Cancel again behind the resent Enter Order.
  Replace, once the session sends it, needs the same rule.
- **Cut every time.** After three resends the client gives the frame up, and the order is
  `UNSENT`: it never reached the exchange. The session carries on.
- **Lost for good.** A frame overwritten in the ring before the host read it, and not
  acknowledged, cannot be rebuilt, and a reset card has lost the flow: `poll()` raises `TcpError`
  and the connection is finished. So it is when frames were overwritten while host frames were
  unaccounted for and it cannot be told which of them went out: resending one that did would send
  the order twice. Call `take_back()` (which then raises `TcpError` too), then `login()` with a
  new `TcpClient`. A `take_back()` that fails like this closes the session: until that login it
  refuses orders and sends no heartbeat, since nothing says where the stream stands. The replay
  tells which orders reached the exchange. One that never did gets no reply and stays `SENT`:
  after such an error, treat an order still `SENT` once the replay is in as unconfirmed. Until
  that take-back the client refuses new orders too, since none sent could be checked.
- **A card reset** also takes the card's token count. The trigger may have used any of the
  hand-off's tokens, so `next_token` goes past all of them: later orders take host tokens, and the
  session refuses another hand-off.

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
- a refused login;
- a cut order sent again, and its Cancel.

`sw/apps/t2tsession/test_retransmit.py` loses and cuts chosen frames between a card with its
tick-to-trade block and the exchange: orders from the trigger and the host, heartbeats, replies
and acknowledgements, a take-back with a loss outstanding, a ring overrun, and 10 % random loss on
the order connections. `tb/lib/t2t_retx.py` is a shorter run of the same kind that any card can
be put through.

`sw/apps/t2tsession/test_retransmit_netns.py` runs the recovery against the exchange daemon's
kernel TCP instead, with the card model cabled to it through a TAP: a lost fired order, host order
and reply, a cut order, and a take-back with a loss outstanding. It is skipped without
`SOUPBIN_NETNS=1`, which needs `sudo -n`. Each test starts a daemon in a network namespace named
after the test process, so an exchange already running on the machine is not touched:

```
SOUPBIN_NETNS=1 PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider \
    sw/apps/t2tsession/test_retransmit_netns.py
```

### Repeated hand-offs

`tests.hw.flow_handoff` needs the trading image over PCIe, exclusive use of the card and the
exchange daemon capturing on `ens16f0`. Give `--feed` a synthetic multicast pcap on UDP 31002
and `--pps` half the measured sustainable feed rate in frames per second. For example, with
the paths and measured maximum in shell variables, run the short check first.

```
python -m tests.hw.flow_handoff --feed "$FEED" --pps "$((MAX_PPS / 2))" --short --cycles 10 \
    --pcap wire.pcap --log handoff.log
```

For the full run, replace `--short --cycles 10` with `--cycles 200`. The default is 200 cycles
for a full run and 10 with `--short`.
Fewer cycles require `--short`, which labels any success `SHORT PASS`. Only a successful run
of at least 200 cycles without `--short` ends in `PASS`. A failed run ends in `FAIL`.

Each cycle gives CARD01 to flow 0, sends a host order
through the stamp, fires one template from the host and waits for two stamped heartbeats.
The template has no feed triggers and receives one credit for the fire. After take-back the
host places another order, cancels all three and sends a heartbeat. CARD02 stays on flow 1.
The driver counts replay frames received on port 0 and logs each change of owner with its
Unix time in nanoseconds and next SEQ.

The driver drains the daemon's capture throughout the run. Allow space for the full replay
in the output pcap. It checks that both logins are still open, each token was accepted once,
and the daemon counted no new duplicate tokens, malformed orders or throttle breaches.
The receive ring must lose no frames and the peer's out-of-order queue, out-of-order drops,
established resets and aborts on data must show no increase. After the final cycle, the driver
stops generating heartbeats, takes back CARD02 and waits for both streams to be acknowledged.
It records their final SEQs before stopping capture. After logout the
[SEQ audit](flow.md#tests-1) checks both outbound streams and the SEQ and IP ID at every
change of owner.

The opt-in test uses a private TAP and daemon, MockNic and a short feed at 100 frames/s.
It has the same namespace prerequisites as the recovery tests above and needs tcpreplay.

```
SOUPBIN_NETNS=1 nice -n 10 .venv/bin/python -m pytest -q -s tools/seq_audit/test_handoff_netns.py
```

On the board, `docs/evidence/stage3_flow_handoff.log` records 200 cycles on the trading image
over PCIe against the kernel TCP stack on `ens16f0`. The X520 replayed the feed into port 0 at
4,000 frames/s throughout, and the host received 2,418,468 feed frames. CARD01 carried 200 host
orders, 200 card-stamped orders and 200 host fires of a card template, and all 600 tokens were
accepted once. The audit of the
daemon's capture found no gap, resend or changed byte on either session, and SEQ and IP ID ran
on across all 400 changes of owner. The ring dropped no frame, the peer's out-of-order, reset
and abort counters stayed at zero, and both sessions were still logged in at the end.
