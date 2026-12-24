# Feed receive

The market-data feed reaches the card as MoldUDP64 over UDP. This page covers the RTL that reads
it on the hot path, in `rtl/l4_proto/`. The host's copy of the feed (`sw/book`) does its own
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
that entry, and reports `UNKNOWN`.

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
