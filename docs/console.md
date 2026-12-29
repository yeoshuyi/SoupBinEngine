# Console runtime

The console shows the whole loop live and drives it: the exchange and its players, the order
sessions, the books and the card's rules. `sw/apps/console/runtime.py` runs the loop, and
`server.py` serves it to a browser.

## Run

```bash
python -m sw.apps.console                         # mock mode, on this machine's Tailscale IPv4
python -m sw.apps.console --host 127.0.0.1        # local only; reach it through an SSH tunnel
python -m sw.apps.console --executor host --seed 7 --speed 2
python -m sw.apps.console --mock --self-test      # check it all on localhost, then exit
python -m sw.apps.console --exchange unix:/run/soupbin/exch.sock  # show a daemon's status
python -m sw.apps.console --netns --exchange unix:/run/soupbin/exch.sock  # trade the daemon
python -m sw.apps.console --hw --exchange unix:/run/soupbin/exch.sock --executor card  # rules on the FPGA
```

It prints the address to open, with an access token. The token is random unless the
`CONSOLE_TOKEN` environment variable sets it, which keeps an open page's link good across
restarts. `--token` sets it too, but it then shows in `ps`.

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

## t2ttop

The read-only dashboard defaults to `http://<this machine's Tailscale IPv4>:8410`.
If Tailscale has no address, the dashboard falls back to `http://127.0.0.1:8410`.
For a console started with `--host 127.0.0.1`, use `--url http://127.0.0.1:8410` even
when Tailscale is up. For a remote console, pass its base URL without the page's query
string. A MagicDNS name in the URL requires `--allow-host` with that name on the console.

```bash
python -m sw.apps.t2ttop                          # use the console's CONSOLE_TOKEN
python -m sw.apps.t2ttop --url http://100.73.23.111:8410 --interval 1
python -m sw.apps.t2ttop --token-file ./console.token --once
```

Set `CONSOLE_TOKEN` in the dashboard's environment or put the token alone in a private file.
`--token-file` takes precedence. The client sends the token in the `X-Token` header on GETs
to `/api/snapshot`, `/api/telemetry` and `/api/rules`. It never prints the token.

The header shows the mode, executor, kill switch, watchdog, heartbeat and frame count.
Below it are sessions by partition, instruments by symbol and Order Book ID (OBID) with
arming state, credits and rule outcomes, recent disarms, trigger counters, latency and
the latest actions and errors. The latency panel shows p50, p99 and maximum times in
nanoseconds from ingress to fire, from ingress to order out and from tick to trade on
the wire. Recent host orders also get a summary of their total latency and a histogram
in microseconds. A dash means no data. Short terminals lose the bottom panels first.

The screen refreshes every 0.5 seconds by default. Press `q` to quit. Use `--once` for one
plain-text frame. It exits with status 0 on success or 1 if the fetch fails.

## The page

The page has no outside resources: its style and script are inline. It follows the stream and
shows:
- a status bar that stays on top: KILL and its typed clearing, disarm all, the mode and
  executor, the model time, the watchdog, and the strategy and heartbeat switches;
- each order book from the host's copy and from the exchange, side by side, with a match flag
  and a depth chart;
- the latest trades, with the owner on each side;
- the sessions, the rules and the trigger's outcome counters, with re-arm and top-up for a rule;
- the rules editor, described below;
- an order form: as the other player at the exchange, or from our own session;
- the bots, each with a switch and a rate, and a restart with a new seed or executor;
- the telemetry and the capture, described below;
- the exchange's checks, the console's log and the errors.

## Telemetry

`GET /api/telemetry` gathers one view in the runtime's thread, and the page polls it once a
second while it is shown:
- **Card:** the NIC's and the trigger's register map versions and geometry, the transceivers'
  PLL, the FPGA's temperature and supplies (SYSMON), and each port's link (block lock, LOS,
  module, TX fault), traffic (frames, bytes and FCS errors each way) and counters (receive drops,
  oversize frames, bad transmits, preemptions), with the free and waiting ring slots. A bitstream
  without the traffic counters and SYSMON shows them as absent. In hw mode PCIe identity and link
  come from sysfs.
- **Flows:** each order session's flow, and whether the card owns it.
- **Our orders:** each session's latest orders, their status and whether the trigger sent them.
- **Risk:** KILL, arm-all, the watchdog and the time since its last kick, the poison limiter,
  each flow's token bucket and outstanding orders, each rule's credits, and the latest disarm
  events from the trigger's log.
- **Trigger outcomes:** the block's counts by reason since this run started.
- **Latency:** from the trigger's log, the ingress frame's start to the fire and to the order
  frame's last beat; and tick-to-trade on the wire, from the capture time of the feed packet
  that carried the triggering message (by its MoldUDP64 sequence number) to that of the order
  segment the card sent (by its TCP sequence number). Each shows min, median, p99 and max.
  With `--executor card` the log comes from the FPGA. With `--executor host` the trigger
  model predicts the cycle counts.
- **Order latency:** each order the host executor sends, timed on the exchange's side of the
  wire and plotted live (the latest 500 as stacked bars, and the spread of all kept ones).
  With the card or model executor, the page hides the per-order plots and table and shows a
  note explaining that orders bypass the host decision. For host orders, the daemon stamps
  both ends with the kernel's clock: the feed packet leaving the partner NIC and
  the order arriving back on it, matched by the packet's MoldUDP64 sequence and the order's
  token. The host stamps the two points between with the same clock (the daemon runs on the
  same machine), which splits the total into three legs: feed to host (fibre, the card's receive
  path, the DMA ring and the host's poll of it), the host's decision, and the order back to the
  wire (the session, the card's send path, fibre). The timestamps are software ones, taken where
  the kernel sees the frame, not on the fibre itself.
- **Exchange:** its checks, each participant's orders, fills and traded quantity, ours marked,
  and the partner's receive CRC errors.

With `--exchange unix:PATH` the exchange part also carries the status of an exchange daemon
(`docs/exchange_sim.md`), read from its control socket outside the runtime's thread, or why it
could not be read. In mock mode the console's card still trades its in-process lab, and the bot
and order controls drive that lab. With `--netns` the daemon is the counterparty (see Modes).

In mock mode the card and the timing are models, and the view says so (`"modelled": true`): the
log's cycles come from the card model, and the lab steps a millisecond at a time, so the wire
tick-to-trade is a whole number of steps. The partner's CRC errors there are the cable model's
count of the poisoned frames it dropped. In hw mode they come from the partner interface's
statistics.

The card counts each committed order of a flow as outstanding until the host reports it done,
and with `max_outstanding` set it stops firing at that count. The runtime reports each order
the trigger sent as soon as it ends: done or rejected.

## Self-test

`--mock --self-test` runs a console of its own on 127.0.0.1 for 10 s of model time with the bots
and the strategy's rules, then checks:
- the page and the token;
- the snapshot: sessions open, books matching, trades, no errors, clean exchange checks;
- the stream's snapshot event;
- the capture's rows and its pcap;
- the rules: live, committing, and validating clean;
- the telemetry: link up, commits, latency, our fills;
- KILL set and cleared;
- every control: heartbeat, bots, a player order, a host order and its cancel, disarm,
  the strategy, PUT rules and globals, re-arm and top-up;
- last, a reset to a new seed.

It prints a line per check and exits 0 only if every one passes.

## Rules editor

The editor works on the rule set as JSON, in the format `t2tctl` reads ([format](t2tctl.md)).
- **Load live** fills it with the live set: the strategy's, or the last fixed set applied.
- **Validate** runs the same checks as applying, against the card as it is now (the flows whose
  session is open, the books, the block's limits), and changes nothing. It shows each problem
  with the rule it belongs to, and what the set would change against the live one: rules added
  or removed, and each field that differs (`order.price`, `credits`, a global).
- **Apply** makes the set live in one bank swap and turns the strategy off. A set with problems
  is refused and nothing changes; the page shows the validator's reasons.
- **Globals** is a form of the live set's globals. Applying it applies the live rules with the
  new globals, checked like any set. The API changes only the globals it is given.

The diff matches rules by name. A rule moved to another place in the list shows no change, but
it takes another of the card's entries, so it starts again with its configured credits.

`GET /api/rules` says where the live set came from: `strategy` (its rules, also once it is
switched off and they are disarmed), `fixed` (a set applied through the editor or the API) or
`none`.

A set without a watchdog (`hb_timeout` 0) gets the runtime's, since the runtime is the heartbeat.

The rules table picks a rule to re-arm (its configured credits again) or top up (credits added
to what it has left, up to the card's 255). Re-arm, top-up and the globals form work on a fixed
set only: while the strategy owns the rules, it sets their credits itself.

## Capture

For the input frames, register writes and trigger decisions from a single run, see
[Recording card decisions](card_replay.md).

`capture.py` decodes every frame the runtime sees, from up to three sources:
- `cable`: both directions on the virtual cable between the card and the exchange;
- `host`: what the card passed up to the host through its receive ring;
- `wire` (netns or hw mode, with the daemon's `--capture`): the exchange's own copy from its AF_PACKET
  socket, stamped by its kernel as each frame arrived or left.

Each frame becomes a row with a one-line summary, its layers and its bytes. The layers go as
deep as the frame does: Ethernet, ARP or IPv4, UDP or TCP, then MoldUDP64 and its ITCH messages,
or SoupBinTCP and its OUCH messages.

A login's password shows as `*****` in the decoded fields. The decoder also blanks it in the
bytes the row keeps, by its place in the stream, so it is not in the hex view or a pcap file
either. Each stream remembers where its last few passwords were, so a login split over frames,
or sent again, is blanked in every frame that carries any of it, frames with a bad FCS too.
Only a bad frame holding part of a login the stream never saw begin is beyond it.

A frame that cannot be decoded still gets a row, with the error in its layers: frames come off
the wire, and the decoder runs in the runtime's own thread, so one must never stop the loop. Such a
row keeps no bytes.

The order sessions run over TCP, so a SoupBinTCP packet can be split across segments, and one
segment can carry several. The decoder reassembles each direction of each connection by sequence
number:
- a segment that repeats bytes already seen decodes only its new bytes;
- a gap, or a connection joined after its SYN, drops any partial packet held and starts again
  at the next segment.
- a frame with a bad FCS, such as a poisoned fire, is decoded on its own and never joins the
  stream, since the far end drops it and the next frame reuses its sequence numbers;
- SYN, RST and FIN start or end a stream, and at most 256 are followed at once.

The rows go into a ring of the latest 5000. Rows are numbered from 1 and the numbers are never
reused, so a reader asks for the rows after the last number it saw. A restart numbers the new
runtime's rows on from the old one's, like the snapshot versions.

The page polls the ring twice a second and keeps the latest 300 rows that pass its filters. A
row shows its layers and a hex dump when picked. The panel can pause, and can download the
filtered rows as a pcap file with nanosecond timestamps, which Wireshark opens.

## API

GETs answer JSON. POSTs take a JSON object and answer `{"ok": true, "result": ...}`.

| Request | Body | Does |
|---|---|---|
| `GET /api/snapshot` | | The latest snapshot |
| `GET /api/capture` | | Capture rows as `{"total", "rows"}`. `after=N` gives the rows numbered above N, oldest first; without it, or with an N above the total (from before the server restarted), the latest. `limit` (default 200, at most 1000), and the filters `protocol`, `direction`, `source`, `flow` (a substring such as `:4000`) and `book` |
| `GET /api/capture.pcap` | | The ring's rows that pass the same filters, as a pcap file |
| `GET /api/stream` | | Server-sent events: a `snapshot` event, at most ten a second, with the snapshot's version as its id. A reconnect with `Last-Event-ID` gets only newer ones |
| `POST /api/kill` | | KILL |
| `POST /api/unkill` | `{"confirm": "CLEAR KILL"}` | Clears KILL |
| `POST /api/disarm` | | Disarm all |
| `POST /api/strategy`, `/api/heartbeat` | `{"on": bool}` | The switches |
| `POST /api/bot` | `{"name", "enabled"?, "rate_hz"?}` | A bot |
| `POST /api/player_order` | `{"order_book_id", "side", "quantity", "price", "time_in_force"?}` | An order from the other player |
| `POST /api/order` | the same, with `"partition"` | An order of our own; the result is its token |
| `POST /api/cancel` | `{"partition", "token"}` | Cancels one of ours |
| `GET /api/telemetry` | | The telemetry view (above); 409 while the runtime is stopped |
| `GET /api/rules` | | The live rule set: `{"source": "strategy" \| "fixed" \| "none", "rules", "stats"}`, with each rule's credits, triggers, committed and poisoned counts |
| `PUT /api/rules` (or `POST`) | `{"rules": <rule set JSON>}` | Applies a fixed rule set ([format](t2tctl.md)); 409 with its `problems` if refused |
| `POST /api/rules/validate` | `{"rules": ...}` | Checks a set without applying it: `{"problems", "changes"}` against the live set |
| `PUT /api/rules/globals` (or `POST`) | `{"globals": {...}}` | The live fixed set with the named globals changed; the others are kept |
| `POST /api/rules/rearm` | `{"names"?: [...]}` | Gives rules (all, without `names`) their configured credits |
| `POST /api/rules/topup` | `{"name", "credits"}` | Adds credits to a rule |
| `POST /api/reset` | `{"seed", "executor": "model" \| "host" \| "card"}` | Restarts with an executor valid for the current mode. KILL blocks a restart. Snapshot versions continue across the restart. A daemon runtime releases its sessions before the replacement starts |

Errors:
- a missing or wrong token, or a foreign Host, gives 403;
- a bad value gives 400;
- an unknown path gives 404;
- a command the runtime refuses gives 409 with its `error`. For a rule set, that includes its
  `problems`, each `{"rule", "message"}`;
- a PUT to a path other than the rules gives 405;
- anything else gives 500, and its traceback goes to the server's log.

## One owner thread

`Runtime` builds the loop and steps it a millisecond of model time at a time. One step:
1. runs the commands that came in;
2. steps the lab: the bots, the exchange, the virtual cable and the card model;
3. reads the port's receive ring once and routes each frame:
   - the feed goes to the host executor (if it runs the rules), then to the host's books;
   - each order session's segments go to its own TCP client, and ARP to all of them;
4. polls the sessions, passes fills to the strategy, and reports the trigger's ended orders
   done;
5. kicks the trigger's watchdog when a heartbeat is due;
6. drains the trigger's log into the outcome counters and the latency samples.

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
| `ValidateRules(rules)` | The checks `ApplyRules` runs, without applying: a `Proposal` of problems and changes against the live set. |
| `GetRules` | The live set, where it came from, and each rule's counts. |
| `Rearm(names)`, `TopUp(name, credits)`, `SetGlobals(globals)` | Credits and globals of a fixed set; refused while the strategy owns the rules. |
| `SetStrategy(on)` | The strategy (the BBO lifter on every book) on or off. Off disarms every rule, so nothing trades at a limit the strategy no longer moves. On puts its rules back at once, from the current books and with a new budget, in place of any fixed set; a book not in continuous trading stays disarmed until it is. The budget (20 orders per book) also comes back every `--budget-period` seconds (60 by default; 0 keeps it to one per trading phase), so the card keeps trading a book that never leaves continuous trading at no more than that rate. A disarm, by the card (watchdog, feed gap, book state, link or session) or by `DisarmAll`, holds the refills until the strategy is switched off and on again. If the rules are refused (a flow down, no two-sided book), the strategy stays off, the rules on the block stay as they were, and the command fails with the reasons. |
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
| `netns` | The exchange daemon in its network namespace, through its TAP | As in mock |
| `hw` | The exchange daemon on the partner NIC (X520), over the fibre | The PCIe trading block (`card`) or the host executor (`host`) |

The runtime is the host heartbeat: it kicks the watchdog every `heartbeat_ms` (100 ms) and sets
it to `watchdog_ms` (500 ms). A runtime that stalls stops the triggers.

The card executor uses the FPGA clock for the watchdog and token buckets. Simulated
triggers use the venue's clock, which follows model time in mock mode and wall time in
netns and hw modes.

### Netns mode

`--netns --exchange unix:PATH` runs the card model against the exchange daemon
(`docs/exchange_sim.md`), started with `--tap` (and `--capture` for the wire rows):

```bash
sudo scripts/exch_netns.sh up sbe0 --tap
sudo ip netns exec exch .venv/bin/python -m tools.mock_titan serve \
    --control /run/soupbin/exch.sock --tap sbe0 --capture sbe0
python -m sw.apps.console --netns --exchange unix:/run/soupbin/exch.sock
```

The runtime takes the daemon's TAP over the control socket and cables the card model's port 0
to it, so the sessions and the feed run over the kernel's TCP/UDP stack in the namespace. The
runtime steps on the wall clock (`--speed` is refused), waiting up to 1 ms on the TAP per step.
Every 20 ms it polls the daemon for its ladders, bots, stats, every fill and the wire frames.
The bot and order controls drive the daemon's players.

### Hw mode

`--hw --executor card` runs the rules on the FPGA. Build the
[PCIe trading image](nic.md#tick-to-trade-over-pcie) with `make t2t-pcie-bit` (feed on port 0),
load `top_t2t_pcie.bit` over JTAG and bind the card to `vfio-pci` as described in
[Over PCIe](host.md#over-pcie). After login the runtime hands each partition's session to
the card's flow table. It takes the sessions back before logging out on close or restart.

For host rules and host-owned sessions use `--executor host`, which also works with the
NIC-only image built by `make nic-pcie-bit FLOWS=16`. The `model` executor is available in
mock and netns modes only.

Connect port 0 by fibre to the partner NIC. Run the daemon with capture on that interface
and pass its control socket to the console.

```bash
sudo ip netns exec exch .venv/bin/python -m tools.mock_titan serve \
    --control /run/soupbin/exch.sock --capture ens16f0
sudo --preserve-env=CONSOLE_TOKEN .venv/bin/python -m sw.apps.console --hw \
    --exchange unix:/run/soupbin/exch.sock --pci 0000:01:00.0 --executor card
```

The console runs as root here. A guest without a virtual IOMMU binds the card in vfio no-IOMMU
mode, and the kernel opens a no-IOMMU group only for a process with `CAP_SYS_RAWIO`. Pass the
token through the environment (`sudo` drops it otherwise); on the command line `ps` would show
it. The card's receive ring fills while nothing reads it, so `rx_drops` counts every frame
received between the image load and the console's start. `tests/hw/console_soak.py` checks the
drops after the runtime starts draining.

The soak serves the console in hw mode with the host executor and checks it over a run:

```bash
sudo --preserve-env=CONSOLE_TOKEN .venv/bin/python -m tests.hw.console_soak \
    --exchange /run/soupbin/exch.sock --pci 0000:00:11.0 --seconds 3600 \
    --log docs/evidence/console_hw_host_rules.log -- --port 8410
```

It passes when the rules still fire at the end, nothing disarmed before its closing KILL, the
host's books equal the exchange's at the same feed message, no frame dropped at the card after
the start, tokens are unique with every fill matched and the throttle never exceeded, the
capture stayed live, and KILL stops the orders. `docs/evidence/console_hw_host_rules.log` is an
hour of it. The runtime kicks the host executor's 500 ms watchdog between steps. A stall
that long disarms every rule. The console logs any step past a quarter of the watchdog with
where its time went. Keep heavy jobs (synthesis, parallel test builds) off the machine during a
soak: the one stall seen, about 16 minutes into an earlier run, came while they ran.

### Recording and replaying the trigger

Run the soak in place of the console, since it serves the page itself. For a five-minute
rehearsal, give the netns daemon its own namespace and control socket so the board's
daemon keeps running undisturbed. Start the TAP and daemon in one terminal.

```bash
sudo scripts/exch_netns.sh up sbe0 --tap --ns exch2
sudo ip netns exec exch2 .venv/bin/python -m tools.mock_titan serve \
    --control /run/soupbin/exch2.sock --tap sbe0 --capture sbe0
```

In another terminal, point `--exchange` at that socket. The soak's `--netns` selects the
namespace for the feed drop and, in hw mode, the partner's CRC counters. It defaults to
`exch`. The model must replay exactly, with timing tolerance and receive offset both zero.

```bash
sudo --preserve-env=CONSOLE_TOKEN .venv/bin/python -m tests.hw.console_soak \
    --mode netns --executor model --netns exch2 --exchange /run/soupbin/exch2.sock \
    --seconds 300 --log /tmp/console_netns.log
```

For the board use `top_t2t_pcie` and the daemon with capture on `ens16f0` as above.
The card executor requires a timing tolerance in cycles. The
[board calibration](card_replay.md#calibration-on-the-board) gives two cycles for this
image. The receive offset defaults to the run's median. Use `--offset C` to fix it
at a signed value in cycles.

```bash
sudo --preserve-env=CONSOLE_TOKEN .venv/bin/python -m tests.hw.console_soak \
    --mode hw --executor card --tolerance 2 --seconds 3600 \
    --log docs/evidence/console_hw_card_rules.log
```

The soak pauses the bots for ten seconds, snapshots the trigger, then enables the bots.
The journal contains raw frames and trading state. It goes to `/var/tmp/console_soak/<UTC>`
unless you give `--journal DIR` with a fresh private directory. Halfway through, the soak
stops the heartbeat for two watchdog periods and checks that the strategy can trade again.
A run that ends before the watchdog check fails.
At the end, KILL must stop new commits while its counter rises. Book and error checks
finish before a temporary nftables rule in the selected namespace drops outgoing feed
packets for up to two seconds. Both executors fail the soak if the feed gap cannot be
tested. A missing `nft` fails the gap check. A missing namespace fails that check in
netns mode and fails earlier in hw mode when `crc_errors` reads the initial counters.

SIGTERM triggers cleanup. After a forced stop such as SIGKILL, check for leftover
`console_soak_*` tables with `ip netns exec exch nft list tables`. Delete only the
stopped run's table with `ip netns exec exch nft delete table ip console_soak_<pid>`,
substituting its PID and the selected namespace. Run both commands as root.

The soak then rearms under KILL, disarms every entry, checks both unkill confirmations
and stops the bots. On the board it compares poisoned frames with the change in
`ens16f0` receive CRC errors using `ethtool`. Add `--link-pull` for a prompted port 0
disarm check after recording. The default run needs no cable pull. Replay runs offline
after shutdown. Check the exit status and the final line, which alone says PASS or FAIL; the replay
report ends in `replay agrees` or `replay FAIL`.

### Hardware telemetry and sessions

`--pci` is optional: without it the first card is opened. The runtime sends and receives through the
card's rings over PCIe, and polls the daemon every 20 ms as in netns mode; the console runs on the
wall clock and sleeps up to 1 ms in a step when no frame waits in the card's ring. There is no cable
model, so the cable rows of the capture are absent and the daemon's `wire` rows are the record of
the fibre. The partner's receive CRC errors come from the daemon, which reads its capture
interface's statistics.

With `card`, telemetry reads the block's geometry, counters, KILL, arm state, credits and
watchdog over PCIe. At startup the runtime discards pending log records and reads the counters
as a baseline for this run's trigger counts. It tracks the time since its last kick and drains
the log for rule outcomes, disarm events and trigger latency. The daemon's `wire` rows supply the two
kernel timestamps for each matched commit. Without `--capture`, wire latency stays empty
and the card's log still supplies the fire and order-out times.

The daemon's exchange outlives a console, which shapes four things:
- **The feed so far.** A console that starts after the daemon replays the feed from its first
  message (`feed`, as a retransmission server answers), so its books and the directory are
  whole before it logs in.
- **Tokens and ports.** The exchange refuses a token it has seen today, and its kernel keeps
  the last run's connections in TIME_WAIT for a minute. So a run's token base moves on by 5000
  per millisecond of the day, and its local ports by two every 100 ms (through 10000 steps).
- **Earlier runs' fills and frames.** The venue starts its cursors where the daemon is when it
  attaches, so an earlier console's fills are not taken for this run's.
- **Closing.** A console logs its sessions out and releases the TAP or PCIe device on close
  or restart. A restart stops the old runtime first. If the new one cannot start, the page
  shows the old one stopped, with the reason.

The daemon's ladders come in 5 levels a side, so the book match flag compares that deep. They
are up to 20 ms old, so a busy book can show a mismatch for a moment; with the bots quiet, the
books match.

The strategy trades in `confirmed` mode. In a busy book, a speculative fire that fails its rule
is poisoned, and the poison limiter then holds the fires that would match.

## Tests

`sw/apps/console/test_capture.py` decodes the lab's traffic down to its ITCH and OUCH messages,
and checks the host's copies against the cable's. It also covers:
- TCP reassembly: split packets, several in one segment, resent and overlapping segments, gaps
  and connections joined midway;
- the ring, its numbering and filters, and the pcap file.

`sw/apps/console/test_telemetry.py` checks the view after a run with the bots and rules (every
commit timed on the wire too), the watchdog's age, the partner's CRC errors, the latency pairing,
the sysfs readers, the endpoint, and the self-test.

`sw/apps/console/test_rules_api.py` drives the rules editor's API: validation without a change,
problems with their rule, the diff, applying and a refused apply, top-up and re-arm and their
limits, the globals, and refusals while the strategy owns the rules.

`sw/apps/console/test_server.py` runs the server on localhost. It covers:
- the token rules and the Host check;
- the commands, rule sets and restarts, refused ones included;
- the stream: its resume, its keep-alives, a restart, and shutdown ending it;
- the capture API: its cursor, filters, refused queries, pcap download, and numbering across a
  restart;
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

`sw/apps/console/test_venue.py` runs the netns venue against the daemon on loopback, with a
datagram socket pair for the TAP: polling, each fill once, the ladders, bots, manual orders,
frames both ways through the cable, the feed replay, and a second venue refused while the first
holds the TAP. With `SOUPBIN_NETNS=1`, `tools/mock_titan/test_netns.py` reruns the loop above in
netns mode, with the daemon in a namespace of its own and a real TAP. It runs 30 s with the bots
on, then quiet, and checks tokens, the throttle, fills against commits, matched books and wire
rows both ways. KILL then stops the fires. After a close, a second console logs in at once and
has the directory from the replay.
