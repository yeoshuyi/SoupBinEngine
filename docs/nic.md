# The two-port NIC

`top_nic` turns the AS02MC04 into a two-port 10GbE NIC on the low-latency MAC/PCS:
- By default, both cages route incoming frames to their host receive rings. A full ring or
  an oversized frame causes a drop.
- The host selects the transmit cage by writing to that port's ring.

The diagram shows the interfaces in `nic_core`. The NIC tops (`top_nic` and `top_nic_pcie`)
leave the hot receive outputs unconnected and the hot transmit inputs idle. A rule that sends
traffic only to the hot output therefore loses that traffic on these builds. Use the mirror bit
to keep a host copy. The [tick-to-trade build](#tick-to-trade-over-pcie) connects the trigger and order path.

```text
            ┌──────────────────────────── nic_port (one per cage) ──────────────────────────────┐
 SFP rx ──► │ MAC/PCS ─► FCS strip ─► classifier ─┬─► host receive ring ──────────────────────► │ ──► host
            │   (start stamp travels with frame)  └─► hot output (market data, for the hot path) │
 SFP tx ◄── │ MAC/PCS ◄─ transmit mux ◄─┬─ hot input (orders: priority, early start, may cut)   │
            │                           └─ host transmit ring ◄─────────────────────────────────│ ◄── host
            └───────────────────────────────────────────────────────────────────────────────────┘
```

| Module | What it does |
|---|---|
| `rtl/nic/nic_port.sv` | One cage's datapath, as above |
| `rtl/nic/nic_core.sv` | Both cages, the registers (`csr/nic.yaml`) and the host's AXI-Lite address map |
| `rtl/board/top_nic.sv` | Adds the transceivers, with JTAG-to-AXI as the host channel |
| `rtl/board/top_nic_pcie.sv` | Adds the transceivers, with PCIe (XDMA) as the host channel |
| `rtl/board/top_t2t_pcie.sv` | Wraps `top_t2t` with the same PCIe and transceiver interfaces |
| `rtl/l3_infra/axi_to_axil.sv` | The XDMA's DMA bursts as 32-bit AXI-Lite lanes, in address order |
| `rtl/l3_infra/axil_arbiter.sv` | The BAR and DMA masters taking turns on `nic_core`'s host port |

## Host channels

`nic_core` has one 32-bit AXI-Lite host port and does not depend on what drives it.
- **JTAG (`top_nic`):** a JTAG-to-AXI master in the 100 MHz system clock. It is AXI-Lite, so each
  32-bit word is its own transaction of about 5 ms: under 1 KB/s, enough for bring-up, registers,
  ping and session control.
- **PCIe (`top_nic_pcie`):** an XDMA endpoint (Gen3 x8, AXI4 memory-mapped), with the host clock its
  250 MHz AXI clock. The host reaches the same address map two ways:
  - **BAR 0** (2 MB, the XDMA's AXI-Lite master), for registers and small accesses;
  - **DMA** (the XDMA's 256-bit AXI4 master), for ring data. `axi_to_axil` splits each beat into
    32-bit lanes in address order, so a wide ring word still lands with its top lane.

  `axil_arbiter` takes turns between them. A DMA read fetches whole 32-byte beats, and the register
  block has unmapped holes, so DMA is for the ring windows; registers go over the BAR. Every lane
  goes through AXI-Lite, which caps DMA at a few hundred MB/s. That is ample for the feed copy, and
  a native wide port to the rings is the upgrade if it ever isn't.

## Host address map

The host bus is 32-bit AXI-Lite, in 128 KB windows:

| Address | Contents |
|---|---|
| `0x00000` | Registers (`sw/hal/regmaps/nic.py`; the 1 KB block repeats up to `0x10000`) |
| `0x10000` | The SYSMONE4's DRP: DRP register `n` at `0x10000 + 4 n`, low 16 bits (repeats every 1 KB) |
| `0x20000 + p × 0x80000` | Port `p` receive ring data: slot `s`, word `k` at `8 × (256 s + k)` (read) |
| `0x40000 + p × 0x80000` | Port `p` receive ring headers: slot `s` at `16 s` (read) |
| `0x60000 + p × 0x80000` | Port `p` transmit ring data (write) |
| `0x80000 + p × 0x80000` | Port `p` transmit ring headers (write) |
| `0x120000` | The tick-to-trade block, in designs that have it ([t2t.md](t2t.md); the 512-byte block repeats through its window). Otherwise DECERR |
| `0x140000` | Port 0's [retransmit ring](flow.md#the-retransmit-ring) in designs with flows (read-only; the 32 KB ring repeats through its window, writes DECERR). Otherwise DECERR |

Each ring has 64 slots of 2 KB. A 64-bit data word or a 128-bit header is written 32 bits at a time,
low lane first and top lane last. The write lands when its top lane arrives.

## Frame header

| Bits | Field | Meaning |
|---|---|---|
| 15:0 | `length` | Frame length in bytes, without the FCS |
| 16 | `bad` | Received: bad FCS, or the frame was cut short |
| 17 | `poison` | To send: send it with a bad FCS |
| 19:18 | `port` | Received: the cage it came from |
| 23:20 | `flow` | To send, with `stamp`: the TCP flow it belongs to |
| 24 | `ctr` | To send, with `stamp`: it carries the flow's counter |
| 25 | `stamp` | To send: stamp it for its flow if the card owns the flow ([flow.md](flow.md)) |
| 127:64 | `ts_sof` | Received: the time its start block arrived, in 161.13 MHz cycles |

## Moving frames

Ring indices count frames and wrap at 128 (twice the slot count), so a full ring and an empty one
look different. Only ever advance the indices the host owns.

**To receive:**
1. Read `rx_head[p]`.
2. For each slot from your tail up to it, read the header, then `ceil(length / 8)` data words.
3. Write the new tail to `rx_tail[p]`, which frees those slots.

If the ring is full when a frame arrives, the frame is dropped and counted in `rx_drops[p]`. A frame
longer than 2 KB is dropped and counted in `rx_oversize[p]`.

**To send:**
1. Check `tx_tail[p]` for free slots.
2. Write the frame's data words, then its header.
3. Write the new head to `tx_head[p]`. Several frames can be handed over at once.

The frame goes out with no gap inside it. `tx_tail[p]` shows when its slot is free again. A slot
with a length of 0, or more than 2 KB, is skipped and counted in `tx_bad[p]`.

## Traffic counters and SYSMON

From register map version `0x00010001`, each port counts frames, bytes and bad frames each way
(`rx_frames`, `rx_bytes`, `rx_fcs_errors`, `tx_frames`, `tx_bytes`, `tx_fcs_errors`, at
`0x380 + 0x20 p`). The receive side counts every frame past the MAC, before the match table, so a
frame the ring drops still counts; bytes leave out the FCS. `rx_fcs_errors` counts frames with a bad
FCS or cut short. The transmit side counts what enters the MAC: `tx_fcs_errors` counts poisoned
frames and frames cut for the hot path, and a cut frame's bytes stop at the cut. The 32-bit
counters wrap; the byte counters are 64 bits in two halves, read high, low, then high again until
the high half holds still (`Nic.traffic`).

The counters live in the line clock and reach the host as whole snapshots (`cdc_snapshot`, a
toggle handshake), a few cycles behind. A Gray-coded crossing cannot carry a byte counter, which
steps by up to 8 a cycle. `preemptions` crosses the same way.

The board tops tie a SYSMONE4 to the DRP window, in its default continuous sequence. Registers
`0x00`, `0x01`, `0x02` and `0x06` hold the temperature, VCCINT, VCCAUX and VCCBRAM (UG580);
`Nic.sysmon` converts them. On an older bitstream both return `None`.

`sw/hal/nic.py` does exactly this over any bus ([host.md](host.md)). `tb/nic/test_nic_core.py` runs it
against the RTL for a pcap round trip between the two cages.

## Resets

Each ring's indices live in two clock domains. The host owns `tx_head` and `rx_tail`; the line side
owns the ring writer's head and the ring reader's tail. They reset only together, so neither side
ever sees the other's index jump:
- **A host reset** (power-on, or on PCIe a hot reset) resets the indices on both sides.
  `ring_reset_bridge` runs a handshake into the line clock, and `status.ring_reset` reads 1 until
  both sides are back to 0 and the crossings between them have settled. Frames queued but not yet
  sent are dropped. `sw.hal.nic.Nic` waits for the bit before it touches the rings.
- **A line reset alone** (the transceivers: `ctrl.gt_reset`, or the transmit PLL losing lock) keeps
  every index. A frame being received is dropped. A frame being sent goes again from its start once
  the line is back, so nothing queued is lost or sent twice. Frames already on the wire are lost.

## Match table

Eight entries, four per port, each with:
- an enable bit;
- a value and a mask for the destination MAC, ethertype, IP protocol, destination IP and UDP/TCP
  destination port;
- a sink set: bit 0 the host ring, bit 1 the hot output;
- a mirror bit, which also sends a matching frame to the host.

The lowest matching entry wins. A frame no entry matches goes to the host. With every entry
disabled, which is the reset state, the NIC delivers everything to the host.

The table crosses into the line clock through per-bit synchronisers. Change an entry while the
traffic it matches is quiet, or one frame may be routed by a half-written entry.

## Building

```bash
make nic-bit              # build/hw/nic_sync1_byp/top_nic.bit (SYNC_STAGES, GT_BYPASS as eth-ll-bit)
make nic-pcie-bit         # build/hw/nic_pcie_sync1_byp/top_nic_pcie.bit, PCIe as the host channel
make nic-bit FLOWS=16     # build/hw/nic_sync1_byp_flows16/top_nic.bit: port 0 an order port
```

With `FLOWS` above 0, port 0 becomes an order port: a flow table of that many TCP flows, set up
through the `flow_*` registers, and a stamper between its transmit mux and its MAC
([flow.md](flow.md)). Without it the registers read as a table of 0 flows.

Both use `constraints/nic_core.xdc` for `nic_core` and the transceivers, plus their own pins and
clocks (`nic.xdc`, `nic_pcie.xdc`).

The build runs the same sign-off checks as the bring-up design:
- every bus-skew constraint must match its crossing;
- the receive synchroniser's MTBF must meet the requirement.

Board tests need the card in a PCIe slot and cables to the X520. The PCIe image also needs the
slot: on the riser the board has no PCIe reference clock.

### Tick-to-trade over PCIe

`make t2t-pcie-bit` builds `build/hw/t2t_pcie_sync1_byp_flows16_feed0/top_t2t_pcie.bit`
with the defaults below. Changing a parameter selects a separate build directory.

| Make variable | Default | Effect |
|---|---|---|
| `SYNC_STAGES` | 1 | One or two receive synchroniser stages |
| `GT_BYPASS` | 1 | Bypass the transceiver buffers (0 keeps them) |
| `FLOWS` | 16 | TCP flows on order port 0, from 1 to 16 |
| `FEED_PORT` | 0 | Listen for triggers on port 0 or 1 |

BAR 0 and DMA share the XDMA's 250 MHz host bus. Window 9 crosses into the line clock
through `axil_cdc`. A BAR read at `0x120000` or the low word of a DMA beat there returns
the [trading block](t2t.md) ID `0x54325431`.

Synthesis removes the entire separate `feed_rx` decoder, including its session table,
because the board top uses none of its outputs. The trigger decodes the feed directly
from the MAC taps. Its decode feeds the CAM and the event log, where the host can read
the Order Book ID and the outcome of each logged decision.

`scripts/build_t2t.tcl` runs physical optimisation before and after routing and applies
the NIC sign-off checks. Record passing results in `docs/evidence/top_t2t_build.log`,
including setup and hold slack by clock, utilisation, bus skew, CDC and synchroniser MTBF.
