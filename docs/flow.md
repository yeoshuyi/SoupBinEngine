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
