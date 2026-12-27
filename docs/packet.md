# Packet helpers

The hot path's view of a frame, built from the receiver's lane-0 aligned stream (`rtl/l2_pkt`).

## Header parser

`hdr_parse_l2l4` reads a frame's Ethernet, IPv4 and UDP or TCP headers as the beats arrive.

| Header | What it gives |
|---|---|
| Ethernet (`eth_parse`) | Destination, source, one optional 802.1Q tag, the ethertype, where the next header starts |
| IPv4 (`ipv4_parse`) | Every field, options included in the length; whether the header checksum is right; whether the packet is a fragment; where the next header starts |
| UDP or TCP (`l4_parse`) | Ports and checksum; the UDP length, or the TCP sequence, ack, header length, flags, window and urgent pointer; where the payload starts |

**Timing.** A header's `valid` rises in the cycle after the beat that brings its last byte. Its
fields come with it, and both hold until the next frame's first beat, so they can be used at
`tlast` and after. A header that is absent, cut short by the end of the frame, or longer than the
window never becomes valid.

**How it works.**
- The frame's first 80 bytes are kept in a register window as they arrive, with a count of the
  bytes seen. Each layer's decoder reads the window at the offset the layer below gives.
- Those offsets are registered. Each is known at least two beats before the header that needs it is
  complete, so this costs no latency and keeps the decode logic shallow.
- The IPv4 checksum is summed as the header streams in, four words a beat, and folded once at the
  end. Adding up to 30 words in one cycle at the end of the header would not meet timing at
  161 MHz.

**Limits.**
- IPv4 needs ethertype 0x0800 behind at most one VLAN tag.
- UDP and TCP are parsed only when the packet is not a fragment: a later fragment has no UDP or TCP
  header, and a first one may be cut short.
- 80 bytes holds a tagged frame with a 20-byte IPv4 header and a TCP header with 20 bytes of
  options. Longer headers are not parsed; `WIN` can be raised.

**Tests.**
- Each decoder runs on random frames, cut at random lengths, with stale bytes beyond those seen.
- The streaming test checks every cycle of 600 frames with gaps and null last beats: each output
  must equal the model for the bytes seen so far, which pins the latency to the cycle.
- The model (`tb/lib/l2l4.py`) is itself checked against scapy.
- The frames cover tags, IPv4 options with random bytes, fragments, bad checksums, UDP, TCP with
  options, ICMP, ARP and IPv6.
- `make ooc MOD=hdr_parse_l2l4` synthesises it alone in Vivado and checks timing at 161.13 MHz.

## Message framer

`msg_framer` finds the messages in a payload of length-prefixed records as it streams. MoldUDP64
has a 20-byte header, then a 2-byte length before each message. The framer marks every lane of the
beat on the bus, in the same cycle:

| Output | Meaning |
|---|---|
| `lane_msg` | The lane holds a message byte (not a length, the payload header or what follows) |
| `lane_off` | Its offset in that message: 0 is the first byte, such as an ITCH message type |
| `lane_idx` | The record's index in the payload |
| `rec_valid`, `rec_start`, `rec_len`, `rec_idx` | Records whose length completed in this beat |

A field tap can therefore latch a field by its offset in the message, at any alignment, with no
extra cycle.

**Lengths that land close together.** Even an empty record takes `LEN_W` bytes for its length.
The framer can therefore announce up to `ceil(8/LEN_W)` records per 8-byte beat (four for
MoldUDP64), including one whose length began in the previous beat. Only a record that runs past
the payload sets `error`. Framing stops and `error` stays high for the rest of that frame.

**Timing.** The framer tracks the next length and the payload end relative to the next beat,
along with the next record index and the index and byte offset of any message still in progress.
It decodes eight fixed windows in parallel, one for each lane where a length could end, using
bytes from the previous beat as needed. The saved length position selects the first window.
Each selected length gives the distance to the next window, so only the selection bits pass
between slots. The last accepted record determines where the next length starts.

The payload offset arrives from the header parser one cycle after the UDP header ends, so the
first length must start at least 16 bytes into the payload.

**Tests.**
- At each of eight alignments, 64 pairs of short messages precede a run of empty records and a
  nonempty record. These cases exercise every slot, up to eight records for a 1-byte length.
- Another 500 random frames per layout cover gaps, cuts mid-message and payload overruns.
- The layouts use 1-, 2-, 3- and 4-byte lengths after 16, 20, 20 and 24 header bytes respectively.
- `make ooc MOD=msg_framer` meets timing at 161.13 MHz.

## Field taps

`byte_tap_field` latches one field of up to 8 bytes as its bytes go by. `byte_tap` holds N of them
with a table of offset sets.

**The input** is the frame as 8-byte blocks, each with the frame index of its lane 0. It can be
the aligned stream (index 8k) or the deframer's early view, where a frame that starts in lane 4
has lane 0 at 8k − 4. The taps work on either, at any alignment.

**Arming.**
- A tap is armed with the frame position of the field's first byte.
- It keeps the last two blocks it saw, so the field's bytes may be in the block on the bus, the
  block before it, or still to come. A capture completes even if no block follows, at the end of a
  frame.
- `valid` pulses with the value (first byte most significant) the cycle after the block holding
  the last byte.
- If a byte went by more than a block before the arm, `missed` pulses instead.

**Offset sets.** `byte_tap` takes a message reference: its start, its length and a selector, which
the protocol wrapper derives from the message type. Every field in the selected set that fits inside
the message is armed at its offset, and `present` says which. A new reference cancels whatever the
previous message left unfinished, so a field's `valid` always belongs to the latest message. The
tables (`WIDTHS`, `OFFS`) are packed parameters with room for 16 fields in 16 sets, for a generator
to fill from `proto/*.yaml`.

**Tests.**
- Frames arrive as aligned blocks, or the early view with a lane-0 or lane-4 start, with gaps.
- Each field is armed while its bytes are still to come, on the bus, a block late, after the frame
  has ended, or too late.
- The tap model (`tb/lib/taps.py`) gives the exact cycle of each `valid` or `missed`.
- The `byte_tap` test uses an ITCH-shaped table: four fields in three layouts, a selector past the
  table, lengths that cut fields off, and up to three messages per frame.

**One record per message.** `byte_tap_msg` is a `byte_tap` that waits for all of a message's
fields and gives them together, with a tag carried from the reference (the type byte, for ITCH).
The record comes in the cycle of the last field's `valid`, but no sooner than 2 cycles after the
reference. A field can't arrive sooner than that, so a message with no fields gives its record no
earlier than one with fields would. That keeps records in stream order when a short message
follows a longer one. A reference or a flush while a message is waiting drops it (`dropped`).

**First bytes.** `msg_head` turns the framer's records into references. A record is announced in
the beat where its length completes, and its first byte (an ITCH type byte) is in that beat, or in
lane 0 of the next one. `msg_head` gives up to two first bytes a beat, with each record's offset and
length, in the beat that carries them. A third in one beat needs records of 3 bytes or less: it is
dropped and `lost` pulses. A first byte past the end of a frame cut short gives nothing.

**Tests.**
- `test_msg_head.py` plays the framer over 400 frames of records from 0 to 60 bytes, with gaps and
  cut frames. Each beat's heads must be the expected ones, in order, including records whose first
  byte waits a beat and the third that is lost.
- `test_byte_tap_msg.py` runs 300 frames with the same tables as the `byte_tap` test. Each record
  must come in the cycle the tap model gives, with its fields and values. References and flushes
  that come before a record must drop it.

## Checksums

**`csum16`** sums the Internet checksum (RFC 1071) of a byte range of a frame as it streams. It is
armed with the range's start (any byte alignment), its length and an initial value such as a
pseudo-header sum. `arm` applies to the frame in progress, or to the next one if it comes between
frames or with a frame's last beat. It must come before the beat holding the range's first byte.

The words are summed on the frame's even-offset grid, and a range starting at an odd byte gets its
result byte-swapped: a ones'-complement sum doesn't depend on byte order, so this equals the sum
paired from the range's first byte. `done` comes the cycle after the beat holding the range's last
byte, with the sum and the checksum field's value.

**`csum_incr`** updates a checksum for changed words without summing again, by RFC 1624's equation
3: HC′ = ~(~HC + Σ~m + Σm′). It is combinational, for N words. Unlike equation 2, it never turns a
checksum into 0x0000 by mistake.

**Tests.** Both are checked against a full recomputation in Python (`tb/lib/csum.py`):
- `csum16`: 430 ranges at every alignment, armed in each of the three ways, with gaps. 30 of the
  ranges are picked so that the fold carries, which random data rarely does.
- `csum_incr`: 3,000 updates of 1 and 4 words, including unchanged words, all-ones and nearly-zero
  data.

## ASCII counter

The OUCH Order Token is 14 ASCII characters that must never repeat within a trading day, so the
per-order counter is kept as ASCII digits (`ascii_counter`), decimal or upper-case hex. The host
loads a starting value, such as a session prefix and a count, and every committed order steps it.

With the digits come their contribution to the TCP checksum:
- `sum` is the ones'-complement sum of the digits on the checksum grid. A template's partial
  checksum leaves the token out, and the FPGA adds `sum` to it. `ODD` says whether the token's
  first byte is at an odd grid position.
- `delta` is the change from the previous value, for a frame that already carries the old token:
  the checksum becomes ~(~HC + delta).

A step past the highest value wraps to zero and sets `wrapped`, since a token would then repeat. A
load with a character that isn't a digit sets `load_bad` and the digits to zero.

**Timing.** The step's carry chain, the digit sum and the delta don't fit one 161 MHz cycle at 14
digits. So the next value is precomputed after each change: `ascii` changes the cycle after `inc`
or `load`, and `sum`, `delta` and `ready` follow two cycles later. A token steps once per order, so
`inc` at most every third cycle costs nothing.

**Tests.** 14 decimal digits, 6 hex, 1 decimal and 3 hex, at both grid parities. 1,500 random steps
and loads each, near the wrap and with bad characters. Each must give the model's digits, sum,
delta and flags, with `ready` exactly three cycles later. The sum and delta are also checked by
what they are for: a template's sum plus `sum`, and an old checksum moved by `delta`, must both
equal the frame's checksum recomputed.

## Field stamper

`field_stamp` overwrites up to four fields of a frame as it passes, and fixes the checksums that
cover them: SEQ, ACK, IP ID and the Order Token under the IPv4 and TCP checksums.

**How.** The values come with the frame and are taken with its first beat:
- `new_value`, what to write;
- `old_value`, what the frame holds there (zeros for a template built with a partial checksum);
- `stamp_en`, which fields to stamp.

From them, each checksum's change, Σnew + Σ~old (RFC 1624), is worked out by the cycle after the
first beat. A checksum is then fixed as it passes, so it may come before the fields it covers, as the
TCP checksum (byte 50) comes before an OUCH token (byte 58). A field that only partly covers a 16-bit
word, at an odd distance from the checksum's start or of odd width, takes that word out with its full
16-bit complement.

The stream passes through with `tready` honoured and no added cycle; only stamped bytes and their
checksums change. The layout is set by packed parameters: field offsets (from byte 8) and widths
(1–16 bytes), and checksum offsets (even, from byte 16), range starts and the fields each covers.

**Tests.**
- **TCP order frames built by scapy:** old values, or zeros under a partial checksum. Random fields
  are stamped under random back-pressure. Every frame out must equal scapy's own rebuild, checksums
  included.
- **A layout with fields at odd distances and odd widths,** checked against the Python checksum.

## Template emitter

`tpl_emit` streams a host-built frame from template RAM when the trigger fires. This standalone
helper stores whole frames. The trading block uses `t2t_emit` instead. It reads the first 48
bytes from the flow's header row and the remaining bytes from a banked template, then asks
`flow_stamper` to stamp the frame.

- **Templates:** `SLOTS` slots of `SLOT_WORDS` 64-bit words in block RAM, each with a length,
  written by the host. Wait for the frame to finish before rewriting its slot.
- **Fire:** `fire` with a slot starts its frame. `tvalid` and word 0 come the next cycle, straight
  from the block RAM's output register, which is the "fire and word 0 in one register" step of
  the latency budget.
- **Stream:** the words follow with no gap to `tlast`, as `line_mux` requires. On back-pressure the
  RAM simply isn't read, so its output holds. `tkeep` on the last beat comes from the length.
- **Stamp list:** up to four entries given with `fire` (offset, 1–8 bytes, value) are overwritten
  as their bytes pass. The checksums over them are the caller's; `field_stamp` and `csum_incr`
  exist for that.
- **Refusals:** a fire while busy, or for a slot of length 0 or longer than a slot, is refused and
  pulses `rejected`.

**Tests.** Random templates, rewritten between frames and including lengths that must be refused.
Fires with random stamp lists, some reaching past the frame's end, and fires while busy. The sink
back-pressures at random. Every frame must be its template with the stamps applied, `tvalid` must
come with word 0 exactly the cycle after the fire and stay high to `tlast`, and every refusal must
pulse.
