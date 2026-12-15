# Console runtime

The console shows the whole loop live and drives it: the exchange and its players, the order
sessions, the books and the card's rules. `sw/apps/console/runtime.py` runs the loop, and
`server.py` serves it to a browser.

## Run

```bash
python -m sw.apps.console                         # mock mode, on this machine's Tailscale IPv4
python -m sw.apps.console --host 127.0.0.1        # local only; reach it through an SSH tunnel
python -m sw.apps.console --executor host --seed 7 --speed 2
```

It prints the address to open, with a random access token:

```text
console: http://100.73.23.111:8410/?token=Qm8w...
```

The page trades, so the server is careful about who reaches it:
- **Token:** API calls and every POST carry it in an `X-Token` header. Only the page and the
  event stream take it in the query string, since a link and `EventSource` cannot set headers.
  The page moves the token out of the address bar as it loads, and keeps it for the tab, so a
  reload works.
- **Host header:** a request whose Host is not the address the server listens on is refused, so
  a page on another site cannot reach it through DNS rebinding. `--allow-host` adds a name, such
  as the machine's MagicDNS name.
- **Address:** by default it listens on the Tailscale IPv4 only. It will not listen on every
  address (0.0.0.0, `::`, or any other spelling of them) without `--allow-any`, since the traffic
  is plain HTTP. With it, give `--allow-host` for the name the page is opened by, because no
  browser sends 0.0.0.0 as its Host.

## The page

The page has no outside resources: its style and script are inline. It follows the stream and
shows:
- a status bar that stays on top: the KILL button, KILL state and its typed clearing, disarm
  all, the mode, which executor runs the rules, the model time, the watchdog and the heartbeat;
- the sessions;
- each order book from the host's copy and from the exchange, side by side, with the match flag
  and a depth chart;
- the latest trades, with who was on each side;
- the rules, the trigger's outcome counters and the exchange's checks;
- the simulator: each bot's switch and rate, a restart with a new seed or executor, an order
  from the other player, an order of our own, and the strategy and heartbeat switches;
- the console's log and the errors.

## API

GETs answer JSON. POSTs take a JSON object and answer `{"ok": true, "result": ...}`.

| Request | Body | Does |
|---|---|---|
| `GET /api/snapshot` | | The latest snapshot |
| `GET /api/stream` | | Server-sent events: a `snapshot` event, at most ten a second, with the snapshot's version as its id. A reconnect with `Last-Event-ID` gets only newer ones |
| `POST /api/kill` | | KILL |
| `POST /api/unkill` | `{"confirm": "CLEAR KILL"}` | Clears KILL |
| `POST /api/disarm` | | Disarm all |
| `POST /api/strategy`, `/api/heartbeat` | `{"on": bool}` | The switches |
| `POST /api/bot` | `{"name", "enabled"?, "rate_hz"?}` | A bot |
| `POST /api/player_order` | `{"order_book_id", "side", "quantity", "price", "time_in_force"?}` | An order from the other player |
| `POST /api/order` | the same, with `"partition"` | An order of our own; the result is its token |
| `POST /api/cancel` | `{"partition", "token"}` | Cancels one of ours |
| `POST /api/rules` | `{"rules": <rule set JSON>}` | A fixed rule set ([format](t2tctl.md)) |
| `POST /api/reset` | `{"seed", "executor": "model" \| "host"}` | A new runtime. The old one carries on if the new one cannot be built, and a restart is refused while KILL is set. Snapshot versions carry on from the old runtime's, so the stream follows across it |

Errors:
- a missing or wrong token, or a foreign Host, gives 403;
- a bad value gives 400;
- an unknown path gives 404;
- a command the runtime refuses gives 409 with its `error`. For a rule set, that includes its
  `problems`;
- anything else gives 500, and its traceback goes to the server's log.

## One owner thread

`Runtime` builds the loop and steps it a millisecond of model time at a time. One step:
1. runs the commands that came in;
2. steps the lab: the bots, the exchange, the virtual cable and the card model;
3. reads the port's receive ring once and routes each frame:
   - the feed goes to the host executor (if it runs the rules), then to the host's books;
   - each order session's segments go to its own TCP client, and ARP to all of them;
4. polls the sessions and passes fills to the strategy;
5. kicks the trigger's watchdog when a heartbeat is due;
6. drains the trigger's log into the outcome counters.

Only the owner thread touches the loop. Two sessions share port 0, and a client reading the ring
would take the other's frames, so each client gets a share of the port (`PortIo`) that the
runtime fills.

`run(seconds)` steps in the caller's thread, which then owns the runtime (the tests do this).
`start(speed)` steps in a thread of its own, paced to `speed` times real time, and `stop()` ends
it. If a step raises, the thread stops: the error is in the snapshot, waiting commands fail, new
ones are refused, and `start` can run it again.

## Commands

Other threads `submit` a command and get a `Ticket`; `wait()` returns its result once the owner
thread has run it, or raises what it raised. Each command is logged in the snapshot's `actions`,
refused ones too.

| Command | Does |
|---|---|
| `Kill` | Sets the trigger's sticky KILL. No fire leaves after the step it runs in. |
| `Unkill(confirm)` | Clears KILL; `confirm` must be the typed text `CLEAR KILL`. |
| `DisarmAll` | Takes every rule's credits. |
| `ApplyRules(rules)` | A fixed rule set in place of the strategy. A set that fails validation changes nothing: the result is its problems. A set without a watchdog gets the runtime's; one with a watchdog no longer than the heartbeat period is refused. |
| `SetStrategy(on)` | The strategy (the BBO lifter on every book) on or off. Off disarms every rule, so nothing trades at a limit the strategy no longer moves. On puts its rules back at once, from the current books and with a new budget, in place of any fixed set; a book not in continuous trading stays disarmed until it is. If the rules are refused (a flow down, no two-sided book), the strategy stays off, the rules on the block stay as they were, and the command fails with the reasons. |
| `SetBot(name, enabled, rate_hz)` | Switches a bot, or changes its rate. A refused command changes nothing. |
| `PlayerOrder(...)` | A manual order from the other player, entered at the exchange. |
| `SessionOrder(partition, ...)`, `SessionCancel` | An order of our own through a partition's session, through the card when it owns the connection. |
| `SetHeartbeat(on)` | Stops or restarts the heartbeat, to see the watchdog work. |

## Snapshots

`snapshot()` is the latest immutable view, published every `snapshot_every` steps;
`wait_snapshot(after)` waits for a newer one. A snapshot holds:
- the mode, the executor, KILL, the watchdog and the heartbeat count;
- each session's state, whether the card owns it, and its orders and fills;
- each book from the host's copy of the feed and from the exchange, and whether every level
  matches;
- each rule's credits and outcomes, the trigger's outcome counters, the bots and the exchange's
  checks (duplicate tokens, throttle breaches, malformed messages);
- the console's actions and the errors the sessions raised.

`to_dict()` gives it as plain data, for JSON.

## Modes and executors

| Mode | Exchange | Card |
|---|---|---|
| `mock` | The lab exchange, in process | The NIC model; the rules run on its trigger (`model`) or on the host executor (`host`) |
| `netns` | The exchange behind a TAP cable in a network namespace (#116) | As in mock |
| `hw` | The exchange on the X520 | The card over PCIe: its trigger (`card`) or the host executor (#118) |

The runtime is the host heartbeat: it kicks the watchdog every `heartbeat_ms` (100 ms) and sets
it to `watchdog_ms` (500 ms). A runtime that stalls stops the triggers.

The card model's clock follows the model time, so its watchdog and token buckets run in model
time.

The strategy trades in `confirmed` mode. In a busy book, a speculative fire that fails its rule
is poisoned, and the poison limiter then holds the fires that would match.

## Tests

`sw/apps/console/test_server.py` runs the server on localhost. It covers:
- the token rules and the Host check;
- the commands, rule sets and restarts, refused ones included;
- the stream: its resume, its keep-alives, a restart, and shutdown ending it;
- a log without the token;
- where it listens.

`sw/apps/console/test_runtime.py` runs the loop headless:
- 60 s of model time with the bots on: tokens unique, the throttle never exceeded, every fill
  matched to the exchange's and to a committed fire, and the host's books equal to the exchange's;
- the same with the host executor;
- KILL stopping every fire within one step, with both executors, and the typed confirmation;
- the watchdog without a heartbeat;
- the strategy switched off and on;
- fixed rule sets, and commands from another thread while the runtime runs.

The KILL, watchdog and strategy tests turn off every bot but the market maker. They offer a tick
under the strategy's limit, and check that such offers are lifted before they check that none
is.

The 60 s test also checks that the books match in every snapshot, not only the last.
