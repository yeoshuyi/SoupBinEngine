# TCP flow hand-off

Orders go to SGX over TCP, but the card does not run a TCP stack. The host does ARP, the handshake,
the SoupBinTCP login, retransmission and teardown through the NIC's slow path. Then it hands the
flow to the card. From then on the card owns the flow's sequence numbers and the Order Token, so
orders can leave without asking the host. Frames of the flow pass through the card in wire order,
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
1. finds a frame's flow by its 4-tuple;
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
in time. Instead every frame carries a tag: hot, stamp, counter, flow. The host sets it through its
ring, and the hot path by construction. The flow's state is read at the frame's first beat.

**Host frames on a flow the card owns** get the IP ID, SEQ, ACK and, with the counter flag, the
Order Token written in as they pass. Both checksums are fixed by adding the new values' words. The
contract, as for a template, is that the host leaves those fields zero and computes its checksums
that way.

The stamper also checks each frame as it passes. It poisons the frame (a bad FCS, so the exchange
drops it and the flow doesn't advance) if:
- its 4-tuple isn't the flow's;
- it has IPv4 or TCP options (the layout is fixed);
- it asks for the token but its message type isn't the configured one.

**Hot frames** pass untouched: they are stamped before they fire.

**Every tracked frame** reports its start and end to the flow table on the beats themselves, so
the table changes on the same clock edge. A frame of the same flow right behind it then reads the
new state, and an owner flip can't slip in under a frame that has started. A frame advances its
flow only if it reached the wire whole: not poisoned by its source or by the stamper, and not cut
by a pre-emption (the MAC's abort). SEQ advances by the payload, plus one for SYN or FIN.

**Timing.** The data path is combinational, so the stamper adds no cycle, including for hot frames
behind the mux. The TCP checksum's change is worked out over the two cycles after a frame's first
beat; the TCP checksum doesn't pass until beat 6.

**Tests.** The test drives a stamper and a real flow table through 400 frames:
- host frames with and without the token, and hot frames (some with the stamp bit set, which must
  change nothing);
- poisoned and cut frames;
- frames of flows the host owns;
- frames with one wrong field each: a stranger's 4-tuple, real IP options, an IHL of 6 alone, a TCP
  data offset of 6 alone, the wrong message type.

Every frame out must equal scapy's build with the expected values, poisoned exactly when it should
be. Every flow's SEQ, IP ID and token must end as the model's. The frames that went out whole must
carry SEQ without a gap and tokens that only go up.
