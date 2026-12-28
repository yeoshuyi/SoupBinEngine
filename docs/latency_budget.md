# Tick-to-trade latency budget

Clock cycles are 6.206 ns (161.13 MHz). The ranges come from `tb/top/test_latency_harness.py`:
- the real MAC/PCS RTL on the receive and transmit side;
- the decision stages between them modelled register by register;
- frames of 120–400 bytes starting in lane 0 or 4, 25 triggers per run;
- four read-clock offsets against the recovered receive clock (1 % fast, ±320 ppm, 0.5 % slow).

The test asserts the upper bounds, so a change that adds a register fails CI.

## Boundaries

| Name | From | To |
|---|---|---|
| wire | transceiver word holding the ingress start block | transceiver word holding the order's start block |
| trigger | transceiver word completing the block that holds frame byte 80 (last Order Book ID byte of an Add Order) | the same order word |
| fabric | first frame data out of the RX gearbox (BSP: RX MAC beat 0) | order start block registered for transmit (BSP: TX MAC sees tvalid) |

All three exclude the GTY transceiver's own latency, which is measured on hardware.

## Results (clock offsets within ±320 ppm and 1 % fast)

| Boundary | Low-latency, one flop | Low-latency, two flops | BSP MAC/PCS |
|---|---|---|---|
| wire | 18.0–20.0 cycles (112–124 ns) | 18.9–21.0 (118–130 ns) | 34.0–37.9 (211–235 ns) |
| trigger | 6.0–7.0 cycles (37–43 ns) | 6.9–8.6 (43–53 ns) | 22.0–24.9 (137–155 ns) |
| fabric | 14.0–16.0 cycles (87–99 ns) | 15.0–17.0 (93–105 ns) | 17.0–19.0 (106–118 ns) |

The one-flop synchroniser keeps fabric latency under 100 ns with registered `go`.
About 11 cycles of the wire time cover the first 88 bytes up to the trigger.
The TX gearbox can pause on a different cycle when the synchroniser depth changes.
With a read clock 0.5 % slow, beyond spec, the harness caps wire, trigger and fabric
at 21, 8 and 17 cycles with one flop, and 22, 9.2 and 18 cycles with two.

## The feed trigger in RTL

The first speculative Add Order in `tb/top/test_top_t2t_trigger.py` took **18 cycles
(111.708 ns) on the wire**. The test counts from the word sampling the first bit of the
ingress start block to the word registering the first bit of the order's start block.
It writes the point to `latency.json` in the port 0 simulation build directory.

This is one simulation point with the full `top_t2t` RTL, including the CAM, gates, registered
`go`, emitter and flow stamper between the two MAC paths. The 109-byte feed frame starts on
lane 0 of port 0, the 171-byte order leaves on the same port, and both lengths exclude FCS.
The recovered and transmit clocks run in phase, with no host traffic. The 100 ns budget
applies to the shorter **fabric** span in the table above.

The test selects the board setting `SYNC_STAGES=1`. Like `nic_core`, the generic `top_t2t`
defaults to two stages. The NIC board build constrains and checks the settling time for one
stage [as described below](#one-flop-synchroniser-mtbf). The default out-of-context flow
checks timing within each clock domain and omits that sign-off.

## Where the trigger-path cycles go (low-latency path)

| Step | Cycles |
|---|---|
| RX gearbox registers the block holding byte 80 (the reference point) | 0 |
| Descramble (combinational) and write into the clock-crossing FIFO | 1 (receive clock) |
| Write pointer synchroniser, phase dependent | 0–1 (one flop) or 1–2 (two flops) |
| Compare the last byte straight from the FIFO's early view, match register | 1 |
| Select the lowest hit, check gates and register `go`, flow, slot and length | 1 |
| Registered `go` drives `tstart`; start block into the scrambler register | 1 |
| TX gearbox register: the start block is in the transmitted word (+1 on a gearbox pause) | 1 |

The order emitter (`t2t_emit`) gives the early start: it drives `tstart` and beat 0 in the cycle
it gets `go`, without a register of its own, and holds `tstart` until the MAC starts. The feed
trigger registers `go` one cycle after deciding. Its log dates that `go` as fire, four cycles
after the ID beat or five after the last rule beat in confirmed mode. The host still dates
fire at its decision. See [trigger timing](t2t.md) for the two time bases.

Compared with the BSP path, the changes are:
- the descrambler has no register of its own;
- there is no XGMII decode, no hold-for-FCS and no FCS-delay stages on receive;
- no table read after the match costs a cycle: the flow and template slot come from the CAM's
  registers, and the rule row is read from distributed RAM in the same cycle (`t2t_rule_tbl`);
- the emitter requests the preamble as soon as it presents beat 0;
- one register stands between a transmit beat and the gearbox.

## Speculation deadline

A committed order must not leave before the ingress frame's FCS has been checked:
- the registered verdict is out at most 6 cycles after the beat with the frame's last FCS byte,
  counted as the card model counts (`tb/l0_eth/test_eth_rx_ll.py`), and the registered poison can
  use it a cycle later, 7 cycles after that beat;
- the poison decision is made on the emitter's last beat, ceil(length / 8) - 1 cycles after fire;
- with a 171-byte order in speculative mode, for an Add Order first in its packet, ingress frames
  of up to **232 bytes including FCS** pass the `DEADLINE` gate with `deadline_margin` 0, and up
  to **216 bytes** with the default margin of 2. Confirmed mode fires 3 cycles later for the same
  message, so its limits are 24 bytes higher.

A later message in the packet fires later, so its frame may be that much longer. Every cycle
saved on the trigger path moves the emitter's last beat earlier, so it shrinks these limits by
8 bytes.

The harness measures the boundary on its modelled pipeline, gearbox pauses included, and asserts
that frames of up to 237 bytes get the verdict before the order's last beat is handed to the MAC.
A registered poison needs it a cycle earlier, which takes 8 bytes off that: 229. The gate counts
no receive pause, so the last bytes under its margin 0 limit are not guaranteed; the default
margin keeps clear of them (see `docs/t2t.md`).

## Levers not yet taken

| Lever | Saves | Cost |
|---|---|---|
| Start the preamble on a partial match of the trigger bytes | 1 cycle on lane-0 frames | runt fragments on the wire when the last byte does not match |

Two levers are now taken, after measuring them on the board (`docs/mac.md`):
- **Transceiver buffer bypass** (`GT_BYPASS = 1`): 7.1 cycles (44 ns) less per transmit and
  receive pair; phase alignment completes cleanly on both cages.
- **One-flop synchroniser** (`SYNC_STAGES = 1`): 1.0 cycle (6.2 ns) less; MTBF signed off below.

The harness excludes the transceivers for both synchroniser depths.

## One-flop synchroniser MTBF

`report_synchronizer_mtbf` only recognises chains of two or more flops, so the one-flop build is
signed off from its routed settling time instead. For every pointer bit of the receive clock
crossing, the build writes to `settle.rpt` the time the synchroniser flop's path leaves of the
clock period. It then computes the MTBF of all the bits together and fails below the requirement
of 1000 years.

- **Constants:** on a two-flop build without the bound below, this report agrees with Vivado's
  own settling times to within 0.05 ns. Fitting Vivado's MTBF figures for that build's 161 MHz
  synchronisers (115 rows) gives a resolution time constant of 51.0 ps, with every row within a
  factor of 74 of the fit. With the bound, Vivado measures the first stage against 3.2 ns instead
  of the period, so its own settling times come out 3.0 ns short of the real ones (conservative).
- **Assumptions:** every bit toggles at 80 M/s (the fastest pointer bit toggles at half the clock
  rate), the factor of 74 counts against us, and 0.05 ns is taken off every settling time.
- **Settling time is held by constraint.** The path after each first synchroniser flop is bounded
  to 3.2 ns, which leaves at least 3.0 ns of the 6.206 ns period. Without the bound, placement
  alone moved the worst bit between builds from 3.02 ns to 2.28 ns, and the MTBF from about 10^12
  to 10^6 years.
- **Current default build:** the worst bit has 3.50 ns, and the two crossings together give an
  MTBF of 3.4 x 10^16 years.
- **FIFO data:** the LUTRAM data is read as soon as the pointer has crossed, so that path is held
  to one clock period by constraint (it routes in about 3 ns).
