# TCP flow hand-off

Orders go to SGX over TCP, but the card does not run a TCP stack. The host handles ARP, the TCP
handshake and the SoupBinTCP login through the NIC's slow path. It can then hand the flow to
the card while retaining responsibility for retransmission and teardown. The card owns the
flow's send sequence and the trigger's Order Token counter, so orders can leave without asking
the host. Frames of the flow pass through the card in wire order,
whether they come from the hot path or from the host.

## The flow table

`flow_table` (`rtl/l2_flow`) holds N flows. Each has:
- the TCP 4-tuple that identifies its frames;
- SEQ (the next sequence number to send), ACK and the IP ID;
- an app counter for the Order Token, with:
  - a payload offset and a width;
  - a format: big-endian binary, ASCII decimal (kept as BCD digits) or ASCII hex;
  - a type-byte match. An OUCH Cancel carries the token of the order it cancels, so only messages
    of the configured type, such as Enter Order, get a new one.

**Ownership.** The host writes a flow and asks for it to be handed over. A flip waits until no frame
of that flow is in progress, so a frame never starts under one owner and ends under the other.
While the card owns a flow, the host may only update ACK, which it tracks from inbound traffic.
Every other write is refused. To take the flow back, the host asks for the flip and then reads the
final SEQ, IP ID and counter.

**Frames.** The datapath:
1. selects the flow by the frame's tag (the stamper checks the 4-tuple as it stamps);
2. reads the state to stamp;
3. ends the frame.

A committed frame advances SEQ by its payload length, the IP ID by one, and the counter by one if it
carried the counter. A frame that ended in error, poisoned or pre-empted on the wire, changes
nothing, so the next frame goes out with the same numbers and the stream has no gap. A counter that
steps past its last value wraps and sets `wrapped`, because a token would then repeat.

**Tests.**
- **20,000 cycles of random traffic,** compared with a model of every flow each cycle:
  - host writes, some refused;
  - owner flips asked for during frames;
  - committed and errored frames;
  - lookups and reads;
  - counters in all three formats run to their wrap.
- **Mutation check:** each of these breaks the test:
  - a flip mid-frame;
  - owned flows left writable;
  - errored frames advancing;
  - the counter stepping on every frame;
  - decimal counting in hex;
  - the wrong lookup priority.

## The flow stamper

`flow_stamper` sits between the transmit mux and the MAC, so it sees every frame of the order port
in wire order. On the wire, the IP ID and the IP checksum come before the 4-tuple that names the
flow, and the TCP checksum comes before the token. So a frame can't be identified from its headers
in time. Instead every frame carries a tag: from the hot input, already stamped (hot), asking to be
stamped, counter, flow. The host sets it through its ring, and the hot path on its inputs. The
flow's state is read at the frame's first beat.

**Host frames tagged for stamping on a flow the card owns** get the IP ID, SEQ, ACK and, with the
counter flag, the Order Token written in as they pass (an untagged one passes untouched; see
Resending). Both checksums are fixed by adding the new values' words. The
contract, as for a template, is that the host leaves those fields zero and computes its checksums
that way.

The stamper also checks each frame as it passes. It poisons the frame (a bad FCS, so the exchange
drops it and the flow doesn't advance) if:
- its 4-tuple isn't the flow's;
- it has IPv4 or TCP options (the layout is fixed);
- it asks for the token but its message type isn't the configured one.

**Hot frames** either pass untouched, stamped before they fire, or ask to be stamped
(`hot_tx_stamp`). Those are treated exactly as host frames are, under the same contract and checks.

**Every tracked frame** reports its start and end to the flow table on the beats themselves, so
the table changes on the same clock edge. A frame of the same flow right behind it then reads the
new state, and an owner flip can't slip in under a frame that has started. A frame advances its
flow only if it reached the wire whole: not poisoned by its source or by the stamper, and not cut
by a pre-emption (the MAC's abort). SEQ advances by the payload, plus one for SYN or FIN.

**Timing.** The data path is combinational, so the stamper adds no cycle, including for hot frames
behind the mux. Since the bus feeds the MAC's transmit path directly, each beat's stamp bytes are
worked out one beat ahead and registered, and the beat itself only selects them. Before that, a
full build met timing by 34 ps on that path.

The tightest path left is the checksum fix: the checksum word on the bus, plus the change, into
the MAC's framing and scrambler. The NIC with 16 flows meets timing by 86 ps; without flows it has
0.74 ns. A register stage would fix it but cost hot frames a cycle, so if the transmit path grows,
the place to look first is the MAC's own input logic. The TCP checksum's change is worked out over the two cycles after a frame's first
beat; the TCP checksum doesn't pass until beat 6.

**Tests.** The test drives a stamper and a real flow table through 400 frames:
- host frames with and without the token, and hot frames (some with the stamp bit set, which must
  change nothing);
- poisoned and cut frames;
- frames of flows the host owns;
- resends of frames that went out earlier, with neither the stamp nor the hot bit;
- frames with one wrong field each: a stranger's 4-tuple, real IP options, an IHL of 6 alone, a TCP
  data offset of 6 alone, the wrong message type.

Every frame out must equal scapy's build with the expected values, poisoned exactly when it should
be. Every flow's SEQ, IP ID and token must end as the model's. The frames that went out whole must
carry SEQ without a gap and tokens that only go up. The flow table must hear of the stamped and hot
frames of the card's flows and of no others, so a stamper that tracks every frame of an owned flow
fails the test.

## On the order port

Built with `FLOWS` above 0 (`make nic-bit FLOWS=16`), port 0 of the NIC is an order port:

```text
 hot input ─────────(tag: flow, ctr, stamp)────┐
                                               ├─► transmit mux ─► flow_stamper ─► MAC
 host transmit ring ─(tag from the header)─────┘          ▲    │
                                                    st    │    │ frm_begin / frm_end
 host (flow_* registers) ─► flow_host ─► flow_table ◄─────┘◄───┘
```

- **The tag.** Every frame carries its tag through the mux on every beat: a parked first beat
  and a cut frame's closing beat included.
  - A host frame takes its tag from its ring header (`stamp`, `ctr`, `flow`).
  - The hot path names its flow, whether the frame carries the counter and whether it is to be
    stamped.
- **Feedback to the hot path.** `hot_tx_end` pulses when the MAC has taken the last beat of a hot
  frame, one cycle after it, with `hot_tx_poisoned` if the frame was poisoned. For a hot frame the
  stamper stamps, `hot_tx_seq_valid` pulses with `hot_tx_seq`, the TCP SEQ written into it, one
  cycle after the MAC takes its first beat. Host frames, frames already stamped and frames of
  flows the card does not own give no pulse.
  `flow_owned` marks the flows the card owns. `flow_watch` reads the port's stripped receive
  stream and reports the end of a card-owned session (RST, FIN or a SoupBinTCP End of Session) on
  `flow_end_*`.
- **Host commands.** The host drives the table from its own clock through `flow_host`, one
  command at a time:
  - set `flow_cmd` and `flow_value`, write `flow_go`, and wait for `flow_status.busy` to clear;
  - a write the table refuses (any field but the ACK while the card owns the flow) sets
    `flow_status.refused`;
  - a read leaves the field in `flow_rd`.

  `cdc_cmd` carries each command across the clocks with a request toggle, and carries its answer
  back with an acknowledge toggle. Each bus is sampled only after its toggle has crossed.
- **Resets.** The table resets with the rings, not with the line side. A transceiver reset keeps
  the flows, as it keeps the rings. It also abandons the frame in progress, which then advances
  no flow, and clears the table's mark of it, so a hand-over waiting for that frame goes ahead.
  A ring reset alone clears every flow. If it lands during a frame, that frame's end may still
  step the cleared entry; `set_up` rewrites every field anyway.
- **Flow numbers.** Every flow number must be below `FLOWS`. The driver checks the host's tags.
  An already stamped hot frame isn't checked against its flow's 4-tuple, so the hot path must keep
  to it.

### The host side

`sw.hal.flows.Flows` (`Nic.flows()`) wraps the registers:
- `set_up` writes a flow and enables it;
- `give` hands it to the card;
- `take_back` waits for the frame in progress, takes the flow back and returns its state.

The host carries on from that state, then writes it back before handing the flow over again.
`Nic.send(..., tags=[FlowTag(flow, ctr), ...])` sets each frame's tag.

A frame the card stamps is built with the IP ID, SEQ, ACK and token zero, and its checksums
computed that way.

### The retransmit ring

The card keeps a copy of every frame it commits on a flow it owns, if the frame takes sequence
space. This covers its own orders and the host frames it stamped, as they went on the wire,
without the FCS. A pure ACK takes no sequence space and is not kept. If the exchange misses a
segment, the host can resend it as sent, even a frame only the card built.
- The ring holds 128 slots of 256 bytes. A slot is a header word (length, flow, and whether the
  card sent it itself), then up to 248 bytes of frame.
- It is a history, not a queue: the newest frame overwrites the oldest. `retx_head` counts the
  frames written, so the host can tell when it has fallen more than a ring behind.
- A frame too long for a slot is counted in `retx_oversize` and not kept.
- The host reads the ring through its own window after the tick-to-trade block's.
  `Nic.retx_frames(since)` gives the frames written after the first `since`, oldest first: at
  most the newest 127, because the card may be writing the slot after them during the read.
  `Nic.retx_head()` gives the count alone. The driver reads each frame from the card once and keeps
  it, so several connections can follow the ring. A count that has gone back means the card was
  reset.

#### Resending

To resend, the host takes the ring's stamped copy, puts the current ACK number in it (a peer may
drop a segment whose ACK is too old), fixes the checksum, and sends it as an untagged frame.
Everything else is as it first went out: SEQ, IP ID and token. The stamper passes it as it is: the
flow's SEQ, IP ID and counter do not move, and the ring keeps no second copy.

### One rule for the hot path

This rule is for hot sources that send pre-stamped frames. The trading block's orders are not
pre-stamped: the stamper numbers them in line, at their first beat at the MAC, after any host frame
ahead of them, so the rule does not bind them.

A pre-stamped hot frame takes its numbers from the flow's state when it fires. If a host frame of
the same flow is ahead of it in the mux and reaches the wire whole, that frame advances the flow
after the hot frame was stamped. The two frames would then carry the same SEQ. So the hot path fires
on a flow only while the host has no frame of that flow queued, which is the normal case: once a
flow is the card's, the host sends on it only through the card's stamp. The one exception is a
resend of a ring copy, which advances nothing when it goes out. The test keeps to this rule too.

### Tests

`tb/top/test_top_flow.py` runs `nic_core` with 4 flows and a cable between its cages, driven by
the host driver over AXI-Lite:
- **Flow 0** is the card's. The host sends its frames with the stamped fields zero: some long
  (so a hot frame can cut them), some with the token, some heartbeats, some poisoned.
- **Flow 1** is the card's, and the hot path sends its frames, pre-stamped. Some are poisoned,
  and they pre-empt host frames on the wire.
- **Flow 2** is the host's. Its frames are tagged all the same and must pass untouched.
- **Hand-off.** Midway the host takes flow 0 back, carries on from what it reads, sends a few
  frames itself and hands the flow over again.

On port 1, the frames of flows 0 and 1 that arrive whole must carry:
- SEQ without a gap;
- IP IDs one apart;
- tokens rising by one;
- good checksums.

The card's final state must follow from those frames. The cut frames of flow 0 must number at
least three, and no more than the pre-emptions.

## The host's TCP client

`sw.flow.tcp.TcpClient` is a userspace TCP client on one NIC port. The host does the slow path:
- ARP, answering for its own address too;
- the handshake;
- sending, with go-back-N retransmission;
- teardown.

**Handing over.** `give_to_fpga(flows, flow, counter, token)` hands a quiet connection to a card
flow: everything sent must be acknowledged first, since the card keeps no copy of the host's data.
It writes SEQ, ACK, IP ID, the 4-tuple and the counter layout, then gives the flow to the card.

**While the card owns it.**
- By default, `send_order` zeroes the token bytes for the card to stamp. With `with_token=False`
  it preserves the payload and leaves the card's token counter alone. The host's
  [order session](order_session.md) uses this mode for its own orders, cancels and heartbeats.
  Either mode refuses frames over 248 bytes because the ring could keep no copy to resend.
- The host keeps receiving. For each segment from the exchange it writes the new ACK into the
  flow if it has changed, then sends its pure ACK through the card's stamp, because only the card
  knows SEQ.
- A segment that repeats bytes already taken and carries new ones after them gives up its new part.
- Whatever the exchange acknowledges, the host takes as acknowledged.

**Resending what was cut.** A host frame the card is to stamp can be cut short by a hot frame, or
poisoned by the stamper. It then takes no SEQ and is not in the ring, so the client keeps each one
that takes sequence space until the ring shows it (matching payloads, the token left out, oldest
first). It was cut if a later host frame of the flow shows first, or if the card took it from the
transmit ring 10 ms ago and the ring still does not show it. A frame still waiting in the transmit
ring is never taken for cut. A cut frame goes through the stamp again, with a new SEQ, and is
counted in `cut_resends`; `take_cut_resends()` hands the caller its payload, since it now follows
what was sent after it. After three resends it is given up, in `take_abandoned()`.

**Holes and host frames.** Frames overwritten in the ring leave a hole, which may hide host frames
that went out; sending one again would repeat it. A cut frame takes no SEQ, so a hole is committed
frames only. The pending host frames older than the next one the ring shows are taken as sent if
their lengths fill the hole exactly, no other pending frame could be the one shown, and the card
sent nothing of its own there (its frames each take a token, so the next one shown, or else the
flow's counter, tells). With none older, there is nothing to decide. In every other case the client
raises `TcpError`, resends nothing more and sends no new orders, as it does for good after a
damaged frame in the ring. `take_back()` raises it too, but still takes the flow back, leaving the
card's next token in `card_end` (`None` after a reset).

**Resending what the card sent.** `give_to_fpga` needs a card with a retransmit ring, and notes its
count before the card gets the flow. From then on every `poll()` reads the ring's new frames of the
flow and keeps them until they are acknowledged (`sw.flow.card_sent.CardSent`). They are resent as
described under Resending, with the current ACK, and counted in `card_retransmits`:
- after `rto` without an acknowledgement, everything outstanding (go-back-N);
- after three duplicate ACKs (the window unchanged, RFC 5681), the oldest at once, then the next one
  on each partial ACK (NewReno).

Two losses cannot be repaired, and raise `TcpError`. The connection is then finished; a new one has
to be made.
- A frame overwritten in the ring before the host read it leaves a hole in the stream that nobody
  has the bytes of. This is fatal if the exchange has not acknowledged it within `rto`. The host
  sees the hole as a jump in SEQ, or, when frames were overwritten with none of the flow's after
  them, from the flow's SEQ. So once the host has fallen more than 127 frames behind, a hole behind
  a lost frame, or a hole whose ACK was lost with nothing more to send, also ends the connection.
- A card reset takes the ring and the flow table with it. Every `poll()` checks that the card still
  owns the flow, since a reset card may already have written past the ring count the host knows.

**Taking back.** `take_back()` returns the next Order Token, and the client carries on from the
card's SEQ and IP ID:
1. It waits until the card has taken every frame it queued, and 10 ms more, sending nothing: a
   tagged frame that reached the stamper after the flip would go out unstamped, with SEQ 0. If the
   card takes longer than a second, `TcpError`, and the flow stays the card's.
2. It takes the flow back.
3. It reads the ring a last time and accounts for any overwritten frames as described above.
   Only then can it treat the remaining unaccounted host frames as cut.
4. What the card sent and the exchange has not acknowledged joins the host's own retransmission.
5. Holes in the stream are still checked by `poll()`.
6. Cut frames are sent from the host as new data. One that needs the card to write its token is
   given up.

If step 2 or 3 finds the connection lost (a reset card, or host frames that cannot be told apart),
`take_back()` raises and the client is `State.LOST`: it sends nothing more on the connection, not
even an ACK. A frame a full transmit ring refuses is not lost: a cut frame is offered again at the
next `poll()`, and at a take-back the host's retransmission sends it.

**Counters.** `Counter` gives the counter's layout and encodes its starting value: BCD digits for
decimal, the value itself for hex and binary.

### The NIC model

`MockNic(flows=N)` models the order port so the client can be tested without the card. Port 0's
frames pass a model of the stamper (`sw.hal.mock_flows`), which does:
- the same stamping and checksum fix as the RTL;
- the same checks and poisoning;
- the same bookkeeping.

`send_hot` stands in for the hot path. The model's tests compare its frames with the ones scapy
builds from the values the card should write.

### Tests

`sw/flow/test_tcp.py` runs the client against a minimal peer on the model's other port, cabled
back. The peer:
- takes data only in order;
- checks that every byte sent again matches what it already has;
- can drop segments.

The tests cover:
- a connect, 20 KB through 20 % loss with SEQ wrapping, data from the peer, and a close;
- a hand-over: orders stamped by the card with tokens in order, a heartbeat without one, and
  data from the exchange that the card's ACK must follow;
- a take-back, with the host carrying on;
- the refusals: handing over with data in flight, sending on a flow the card owns, a short
  order;
- an ARP timeout.

`sw/flow/test_card_resend.py` loses and cuts chosen frames between the two (`sw.pktio.loss`,
`MockNic.cut_host`) while the card owns the connection: each way of resending, the take-back, the
holes, a card reset and the refusals.
`sw/flow/test_card_sent.py` tests `CardSent` alone.

`sw/flow/test_packet.py` checks segments and ARP against scapy, and what parsing refuses.

`tools.seq_audit.audit(path, flow, marks)` reads the daemon's Ethernet pcap in capture order.
`flow` is `(card_ip, local_port, exchange_ip, session_port)`. The result has one stream per
direction (`forward` from the card and `reverse` from the exchange). Each lists the data
segments, IP IDs including pure ACKs, gaps, resends and resends with changed bytes. The audit
uses the IPv4 length and TCP data offset so padding and TCP options do not count as data.
Outgoing frames can be captured before checksum offload.

The SYN takes one SEQ. The audit tracks the next SEQ past the highest byte sent, across the
32-bit wrap. A segment starting ahead of it leaves a gap, even if the missing data arrives
later. For any overlap it checks each repeated byte against its first copy.

For each `Boundary(time_ns, seq)` in `marks`, the first card segment at or after that Unix
timestamp must start at the recorded SEQ. Its IP ID must follow the preceding card segment's
by one, modulo 65536. A missing neighbour or a mismatch appears in `boundary_errors`.
[The hand-off driver](order_session.md#repeated-hand-offs) records the marks and runs this
check. Run the offline tests with `nice -n 10 .venv/bin/python -m pytest -q tools/seq_audit`.
