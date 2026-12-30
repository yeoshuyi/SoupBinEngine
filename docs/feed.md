# Feed receive

The market-data feed reaches the card as MoldUDP64 over UDP. This page covers the RTL that reads
it on the hot path, in `rtl/l4_proto/`: the packet headers (`moldudp64_rx`) and the fields of each
ITCH message (`sgx_titan_itch_taps`). The host's copy of the feed (`sw/book`) does its own
sequencing and recovery; the RTL only has to know, packet by packet, whether it can trust what
follows.

## MoldUDP64 receive

`moldudp64_rx` reads each packet's header from the frame stream and classifies it against a table
of sessions. It never holds a packet: on the hot path a held message is stale by the time it
could be acted on. It is two modules:

- `mold_hdr_tap` takes the session name, sequence number and message count with four field taps
  (`byte_tap_field`), at any alignment and with gaps between beats. A frame that ends before its
  header does gives no header, so a cut frame never reads the lanes past `tkeep`.
- `mold_seq_check` keeps, per session entry, the next expected sequence number and the last gap.
  It gives one event per header, two cycles after it.

The event is 4 cycles after the beat that holds the header's last byte:

| Event | When | With it |
|---|---|---|
| `NEW` | The sequence number is the next expected, or the entry learns it from this packet | |
| `GAP` | Ahead of the next expected (a heartbeat ahead is a gap too) | First missing number, count |
| `DUP` | Every message seen already | |
| `OVERLAP` | The leading messages seen already, the rest new | How many to skip |
| `LATE` | Out of order: the packet has messages from the session's last gap | |
| `END` | End of session (message count 0xFFFF) | |
| `UNKNOWN` | No entry holds the session name | |

**Gaps.** After a gap the tracker goes on at once from the packet's next sequence number, as the
host's `Sequencer.give_up()` does. The packet that would have filled the hole then arrives as
`LATE`, not as new messages. A late packet that also runs past the next expected number moves
nothing, so the packet after it reports a gap; that takes packet boundaries that change, as with
a re-send from another source. A gap or a late packet is what disarms the trigger; the host's
sequencer reorders, re-requests and rebuilds the book.

**The verdict.** The event comes before the frame's FCS is checked, and acting on it early fails
safe. The entry itself only moves when the frame's verdict is good (`end_valid` with `end_ok`), so
a corrupt sequence number never moves the tracker. A verdict waits while the frame's header is
still being read: it may come any time from the frame's last beat, but strictly before the next
frame's header begins. Nothing flags a verdict that comes later; it would apply to the next
frame's header. Only one verdict is kept while a header is in flight, so a runt frame whose
verdict comes within a few cycles of the previous frame's could overwrite it.

**The host** writes an entry's name, expected number and flags in the datapath clock. An entry
can learn its expected number from its first packet. A write drops any change still pending for
that entry, and clears its gap. A header compared in the same cycle as the write does not see
the entry written.

**Tests.**
- `tb/l4_proto/test_moldudp64_rx.py` sends 800 packets from the Python encoder
  (`sw/proto/moldudp64.py`) across five session names, one of them unknown. Packets come in order,
  ahead, behind, inside the last gap, as heartbeats and as ends of session. Some frames are cut, some
  verdicts are bad, and some payloads are shorter than the header. The events and the entries must
  match a Python model of the rules (`tb/lib/mold_rx.py`).
- With duplicates and overlaps but no gaps, the messages the events mark as new are exactly the
  ones `sw/book/sequencer.py` delivers.
- The event latency is checked at every alignment.
- `test_mold_hdr_tap.py` and `test_mold_seq_check.py` test the two parts on their own: every
  alignment, short and cut frames, `busy`, 3,000 random headers against the model, and a verdict
  that comes before its header's event.

## ITCH field taps

`sgx_titan_itch_taps` reads the hot-path fields of every SGX Titan ITCH message in a packet. The
fields are the message type, the Order Book ID, side, quantity, price, timestamp, second and
printable flag, wherever the type has them. The offsets come from the taps in
`proto/sgx_titan_itch.yaml` (see [protocols](protocols.md)). Quantity is `quantity` in an Add Order
or Trade and `executed_quantity` in an Order Executed. Price is `price` or `trade_price`. Nothing
in the module names an offset.

**The path.**
1. `msg_framer` finds the messages after the MoldUDP64 header.
2. `msg_head` gives each message's type byte in its beat. A cycle later, the type picks the offset
   set and arms a tap. The register between them is there for timing: the framer's length decode
   and the taps' arm logic don't fit in one 6.2 ns cycle together.
3. Three `byte_tap_msg` take the messages in turn and give one record each.

The record has the type, `m_present` (which taps the message has and holds), and the values. A
tap the message lacks reads 0. `m_state` marks an Order Book State (`O`) message that holds its
Order Book ID, so a truncated one can't disarm book 0. The trigger disarms the CAM entries armed
on that book. Up to two records come in a cycle, in stream order.

**Why three taps.** A message's fields are still being read when the next message starts, so one
tap is not enough. Two are not enough either. Take a Seconds message followed by two more: the
third type byte can arrive a cycle after the first. The first message's record comes 3 cycles
after its type byte, so its tap would be re-armed before the record is out. With three taps, a tap
is next armed three messages later. Messages are at least 4 bytes, so that type byte is 18 or more
bytes on: at least 2 beats, and after the beat holding the first message's last tapped byte.

**Latency.** A record comes 1 cycle after the beat holding the message's last tapped byte. It comes
no sooner than 3 cycles after the beat holding its type byte. The second bound keeps records in
order: a message's last tapped byte comes no later than the next message's type byte. For an Add
Order, the price ends 33 bytes into the message, 4 or 5 beats after the type byte, so only the
short messages (`T`, `S`, `O`, `R`, `G`) ever wait for the second bound.

**Frames a cycle apart.** The taps arm a cycle after the type byte's beat and take a field in that
beat from the block they keep. A beat of a new frame in between would replace that block, so frames
must be at least a cycle apart. At the MAC's output they always are: the 802.3 gap and preamble
(20 bytes) leave two blocks or more without a beat.

**Frames cut short.** Three cycles after a frame's last beat, every record of the frame is out. A
message still waiting then had a field past the frame's end. It is dropped (`dropped`), and the
next frame starts on the first tap. A field in the last beat's lanes past `tkeep` reads whatever
they hold. The frame's bad verdict rejects that frame downstream, as it does any action taken on
it before the FCS.

**Tests.** `tb/l4_proto/test_sgx_titan_itch_taps.py` sends 1,400 packets of random messages of
every type, built with the Python field model. Some messages are shorter than their layout, some
are longer, and some have unknown types. Messages start at every byte alignment, and every type is
seen in every lane.
- With gaps between beats, each message's record must match, in order and in the expected cycle.
  The values must be the ones `sw/proto/itch.py` decodes.
- With no gaps inside frames, frames one cycle apart and some frames cut short, the records must
  still match, and the messages cut inside their fields must be dropped.

## The decode on the feed port

`rtl/l4_proto/feed_rx.sv` is the whole decode for one hot receive stream. `hdr_parse_l2l4` reads
the Ethernet, IPv4 and UDP headers and gives the UDP payload's offset and length a cycle after the
beat with the UDP header's last byte. Both the MoldUDP64 receive and the ITCH taps take the payload
from there. A frame that is not UDP over IPv4, such as a SoupBinTCP session frame, gives no
payload, so neither block sees it. The frame's last beat carries the verdict: `tuser` set (a bad
FCS) keeps the session entry where it was. The records don't wait for the verdict; whatever acts
on them holds them against it.

`rtl/top/top_feed.sv` is `nic_core` with `feed_rx` on `hot_rx[FEED_PORT]`. `FEED_PORT` is a build
parameter, 0 by default; the match table decides which frames of that port reach the hot path, and
the other port's hot stream is unused. The session table's ports, events and records are
exposed for the testbench.

In `rtl/top/top_t2t.sv`, `FEED_PORT` also selects the trigger taps and supplies the
`feed_port` register. The decode above runs alongside the trigger. On the same port,
`line_classify` applies the match table to the MAC's aligned stream. For a hot feed packet,
`itch_trig_rx` uses that stream to locate the messages and the MAC's early window to compare
the Order Book ID as its last byte arrives. The [trading block](t2t.md) can start an order
on port 0 while the feed frame is still arriving. A bad ingress FCS poisons the order's FCS.

`tb/top/test_top_t2t_trigger.py` drives each feed port's receive SerDes in turn, with
starts on lanes 0 and 4. In speculative mode, a lane-0 Add Order on port 0 took
[18 cycles (111.708 ns)](latency_budget.md#the-feed-trigger-in-rtl) from its start block
to the order's start block in simulation.

**Tests.** `tb/top/test_top_feed.py` checks the decode log against the host software: for every
packet, the event the MoldUDP64 sequence model gives, and for every message, the record built from
`sw/proto/itch.py`'s decode. The card model (`sw/hal/mock_t2t.py`, `feed_packet` and `tap_fields`)
must read the same messages and trigger fields.
- `top_feed`, with FEED_PORT 0 and 1: the host sends a synthetic feed out of the other port, with
  gaps, duplicates, reordering and heartbeats, mixed with TCP and other frames the match table
  leaves to the host. The decoder must see exactly the feed.
- `tb/top/sim_wrap_feed.sv`, with FEED_PORT 0 and 1: the same decode behind plain AXI-Stream ports.
  It replays the beats from a file and writes the log itself, so no testbench code runs per
  cycle. Three sessions (one not in the session table), frames with a bad FCS, TCP and other frames
  share the feed port; another feed on the other port must not be decoded. `FEED_MESSAGES` sets
  the length: 1,000,000 by default, about 10 minutes per port; CI runs 100,000.
- `tb/top/test_top_t2t_golden.py` runs the feed scenarios through both MACs in speculative and
  confirmed mode. `GOLDEN_SYNTH_EVENTS` overrides the event count for each synthetic feed. The
  scenarios specify 300 or 600 events by default and CI uses 150. This bench shortens the
  token bucket and poison limiter periods and their matching waits to 10,000 cycles in both
  the RTL and the reference model. Set `GOLDEN_FULL_WAITS=1` for nightly runs with the original
  100,000 and 1,000,000 cycles respectively. `tb/lib/test_golden.py` always uses the original
  scenario values. `GOLDEN_LANE` selects start lane 0 or 4 and `GOLDEN_FEED_PORT`
  selects cage 0 or 1. Both default to 0. The [RTL replay](t2t.md#golden-replay-on-rtl)
  runs nightly at full size on lane 0, then on lane 4, then on lane 0 with feed port 1.
- `tb/top/test_top_t2t_trigger.py` checks both ports, both lanes and both modes at RX
  periods of 6206, 6204 and 6208 ps. `T2T_EXTRA_OFFSET=1` adds 6175 ps, with the TX
  clock about 0.5% slower than RX.
- The random test in `tb/l5_t2t/test_t2t_top_trigger.py` normally makes 150 draws per
  mode and lane, each sending one to three packets. `T2T_RANDOM_PACKETS` sets an exact
  packet count per slice instead. The PRNG seed is `T2T_RANDOM_SEED` (default 5) plus
  the start lane. Nightly logs the UTC date as the base seed. To repeat a run, use its
  logged value, for example:

  ```sh
  T2T_RANDOM_SEED=20261228 T2T_RANDOM_PACKETS=5000 \
    uv run pytest -q tb/l5_t2t/test_t2t_top_trigger.py
  ```

The hosted nightly job uses synthetic inputs only. It uploads the coverage YAML from
the board and L5 runs and each feed port's `latency.json`.

`tb/l4_proto/test_feed_rx.py` drives `feed_rx` alone with gaps between beats and also checks that
each event comes 4 cycles after the beat holding the MoldUDP64 header's last byte.

## Replaying pcap files

`tools/pcap_replay` sends the frames of a pcap file out of an interface. The X520's port 0
(`ens16f0`) sits in network namespace `exch`, cabled to the card's SFP0, so the sender runs in
there:

```bash
python -m tools.synth_titan_feed --out feed.pcap --events 100000
python -m tools.pcap_replay feed.pcap                    # the capture's own spacing
python -m tools.pcap_replay feed.pcap --topspeed         # as fast as the port takes them
python -m tools.pcap_replay feed.pcap --pps 50000 --loop 3
python -m tools.pcap_replay feed.pcap --multiplier 10 --dry-run   # print the command only
```

When tcpreplay is installed it does the sending, run as root with `ip netns exec`. Otherwise the
tool runs itself again inside the namespace and sends each frame on a raw packet socket, exactly as
the file holds it. It sleeps for long waits and spins for waits under a millisecond, because a sleep
oversleeps by tens of microseconds, and it reports how many frames went out late. `--iface` and
`--netns` pick another port (`--netns ''` for the current namespace).

For the [live book check](order_book.md#checking-a-replay), use the default multicast group
and UDP port 31002 so that traffic on the daemon's port 31001 stays separate. The short and
clean feeds contain duplicates and neighbour swaps that the sequencer can recover. The
impaired feed also loses packets and includes heartbeats, so it cannot supply a trusted book.

```bash
mkdir -p build/feed
python -m tools.synth_titan_feed --out build/feed/short.pcap --events 100000 \
    --port 31002 --duplicates 50 --reorders 50
python -m tools.synth_titan_feed --out build/feed/clean.pcap --events 1000000 \
    --port 31002 --duplicates 50 --reorders 50
python -m tools.synth_titan_feed --out build/feed/impaired.pcap --events 1002000 \
    --port 31002 --duplicates 50 --reorders 50 --gaps 50 --heartbeats 50
python -m tools.synth_titan_feed --count build/feed/clean.pcap
```

`--count` counts the ITCH messages actually in the file, including duplicates. A heartbeat
or end-of-session packet adds a frame and zero messages. The clean run delivers 1,000,044
messages after sequencing. With the default seed the captures have these sizes.

| Capture | Messages on wire | Frames | Mean bytes per frame without FCS |
|---|---:|---:|---:|
| Short | 100,979 | 5,638 | 840.78 |
| Clean | 1,000,890 | 55,803 | 843.01 |
| Impaired | 1,002,065 | 55,833 | 843.51 |

The testbenches read pcap files through `tools/pcap_replay/source.py`. `AxisSource` drives an
AXI-Stream receive port from the frames: back to back, a cycle or more apart, or at the file's own
spacing converted to clock cycles. `pcap_to_beats` writes the beats file that `sim_wrap_feed`
replays at simulator speed. A pcap file has no FCS and no record of damage, so `tuser` stays low.

**Tests.** `tools/pcap_replay/test_source.py` plays a synthetic feed's pcap file into `feed_rx` and
into `sim_wrap_feed`; each decode log must equal the host software's reading. With
`SOUPBIN_NETNS=1`, `test_replay.py` replays a feed from a namespace across a veth pair and captures
it on the other end, byte for byte.

**Nightly.** `.github/workflows/nightly.yml` runs the long replays on a self-hosted runner
labelled `testdata`, which holds the licensed captures: `test_top_feed.py` at a million messages
per port, and every `*.pcap` under the runner's `TESTDATA_DIR` through `sim_wrap_feed`. For a
capture, the session table holds its four busiest sessions, each learning its first sequence
number. The beats and log files go next to the capture and are deleted afterwards, so nothing
derived from it leaves the runner. The job is skipped unless the repository variable
`NIGHTLY_RUNNER` is `true`, and it has no pull request trigger.
