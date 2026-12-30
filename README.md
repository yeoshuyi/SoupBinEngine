<!-- SPDX-License-Identifier: MIT -->
<div align="center">

# SoupBinEngine

**A speculative cut-through tick-to-trade engine for SGX derivatives on the Alibaba AS02MC04 SmartNIC**

[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg?style=flat-square)](LICENSE)
[![ci](https://img.shields.io/github/actions/workflow/status/yeoshuyi/SoupBinEngine/ci.yml?branch=main&label=ci&style=flat-square)](https://github.com/yeoshuyi/SoupBinEngine/actions/workflows/ci.yml)
[![10GBASE-R](https://img.shields.io/badge/ethernet-10GBASE--R-0A7BBB.svg?style=flat-square)](docs/mac.md)
[![Part XCKU3P](https://img.shields.io/badge/part-XCKU3P--FFVB676-blue.svg?style=flat-square)](https://github.com/yeoshuyi/AS02MC04-BSP)
[![Vivado 2025.1](https://img.shields.io/badge/Vivado-2025.1-ED1C24.svg?style=flat-square)](docs/dependencies.md)
[![SystemVerilog](https://img.shields.io/badge/language-SystemVerilog-8A2BE2.svg?style=flat-square)](rtl)
[![cocotb + Verilator](https://img.shields.io/badge/tests-cocotb%20%2B%20Verilator-2E8B57.svg?style=flat-square)](tb)

[Hardware](#hardware) · [Status](#status) · [Latency](#latency) · [Usage](#usage) · [Layout](#repository-layout) · [Docs](#docs) · [Handbook (PDF)](docs/handbook/main.pdf) · [Attribution](ATTRIBUTION.md) · [BSP](https://github.com/yeoshuyi/AS02MC04-BSP)

</div>

---

## About

SoupBinEngine turns an AS02MC04 (an AMD Kintex UltraScale+ XCKU3P with two SFP28 cages) into a
tick-to-trade engine for the SGX Titan derivatives platform:

- **In:** Titan ITCH market data (MoldUDP64 over UDP multicast) on SFP0, 10GBASE-R.
- **Out:** Titan OUCH orders (SoupBinTCP over TCP) on the same port, SFP0. SFP1 is spare
  ([port roles](docs/ports.md)).
- **Feed trigger:** in speculative mode an armed Order Book ID can start an order before the rule checks finish. The checks
  run while the frame is on the wire, and a failed check poisons it with a bad FCS, so the exchange
  drops it. Sequence numbers, order tokens and arming credits only advance on frames that commit.
- **Host:** owns TCP setup, login and table contents, and drains a fixed-format event log. It
  talks to the trading block over PCIe (XDMA). The NIC-only builds support PCIe or JTAG.

The design is built bottom-up from small, generic SystemVerilog modules, each with its own cocotb
test. Hot-path tests also check latency in cycles. The Ethernet layer is our own low-latency 10GBASE-R
MAC/PCS: it hands received bytes to the decision logic as they come off the line, and starts a
transmit frame before its contents are final.

```mermaid
flowchart LR
    sfp0([SFP0<br/>market data]) --> gtrx[GTY RX<br/>buffers bypassed]
    gtrx --> rxpcs[RX PCS<br/>gearbox · block lock<br/>descrambler]
    rxpcs --> cdc[66-bit clock<br/>crossing]
    cdc --> rxmac[RX MAC<br/>deframer · early<br/>lane view]
    rxmac --> parse[parse<br/>MoldUDP64 · ITCH]
    parse --> trig[book ID match<br/>trigger rules]
    trig --> risk[risk gate<br/>fire]
    rxmac -. FCS verdict .-> risk
    risk --> txmac[TX MAC<br/>early start · poison]
    txmac --> txpcs[TX PCS<br/>scrambler · gearbox]
    txpcs --> gttx[GTY TX<br/>buffers bypassed]
    gttx --> sfp0o([SFP0<br/>orders])
```

The [PCIe trading image](docs/nic.md#tick-to-trade-over-pcie) connects this path in
`top_t2t_pcie`. The console runs the rules on the FPGA with `--hw --executor card`.

## Hardware

| | |
|---|---|
| **Board** | [Alibaba AS02MC04](https://github.com/yeoshuyi/AS02MC04-BSP), Kintex UltraScale+ XCKU3P |
| **Network** | Two SFP28 cages at 10 Gb/s each, with both lab roles on SFP0 |
| **Host access** | PCIe via XDMA or JTAG on the bench |

## Status

✅ verified on hardware · 🚧 in progress · 📋 planned

| Feature | Status |
|---|:---:|
| [Port 0 against an Intel X520](docs/evidence/port0_duplex_jtag.log) over JTAG | ✅ ARP, ping, SoupBinTCP login, OUCH stamping and hand-back, four CRC drops and matching order books |
| [Web console over PCIe](docs/evidence/console_hw_host_rules.log) | ✅ One hour of trading against the lab exchange with host rules |
| [On-card trading block](docs/evidence/console_hw_card_rules.log) | ✅ One hour of the console with the rules on the card: 611 orders, all accepted and filled, and a replay on the model matched all 52,586 of the card's decisions |
| [Live book over PCIe](docs/evidence/stage4_host_book.log) | ✅ 1,000,044 messages at 8,000 frames/s, every frame and the book equal to the capture, no ring drops |
| [TCP hand-off under load](docs/evidence/stage3_flow_handoff.log) | ✅ 200 hand-offs to the card and back against the kernel TCP stack, no SEQ gap or reset |
| [Feed decode on the board](rtl/l4_proto/feed_rx.sv) | 📋 Simulation matches the Python decoder; the trading image leaves the decoder out |
| [Cable self-loop](https://github.com/yeoshuyi/SoupBinEngine/issues/11) | 📋 Direct wire-to-wire measurement |
| [Protocol layouts](docs/specs/VERSIONS.md) | 📋 Field checks against the exchange specifications |

Open work is tracked in the [issues](https://github.com/yeoshuyi/SoupBinEngine/issues).

## Latency

All figures are cycles of the 161.13 MHz datapath clock (6.206 ns), with 64 bits per cycle.

**On the board** ([docs/mac.md](docs/mac.md)), from a start block leaving the transmit MAC to the
same block arriving out of the receive clock crossing, through both transceivers in near-end PMA
loopback. Each variant was measured over 20 transceiver resets and about 143 million frames.

| Transceiver buffers | Receive synchroniser | Loop latency | Mean |
|---|---|---|---|
| used | two flops | 20–23 cycles (124–143 ns) | 134 ns |
| **bypassed** | **one flop** | **13–14 cycles (81–87 ns)** | **84 ns** |

**In simulation** ([docs/latency_budget.md](docs/latency_budget.md)), the real MAC/PCS RTL on both
sides with the decision stages modelled register by register (two-flop synchroniser, transceivers
excluded). CI checks the upper bounds below. In a separate stress test with the read clock
0.5% slow, the low-latency path allows one extra cycle.

| Boundary | Low-latency MAC/PCS | BSP MAC/PCS |
|---|---|---|
| Wire to wire in the fabric | 18–20 cycles (112–124 ns) | 34–38 cycles (211–235 ns) |
| Trigger byte to order start block | 6–7 cycles (37–43 ns) | 22–25 cycles (137–155 ns) |

Adding the measured transceivers to the fabric figure gives an estimated 150–160 ns wire to wire.
About 11 cycles of that is the 88 bytes up to the trigger byte arriving on the line.

## Usage

See [dependencies](docs/dependencies.md) for the simulation tools and Python environment.
Board tests also need Vivado 2025.1 and a JTAG cable on the board's header.
The [AS02MC04 BSP](https://github.com/yeoshuyi/AS02MC04-BSP) submodule describes the board.

**1. Set up.**

```bash
git clone --recurse-submodules https://github.com/yeoshuyi/SoupBinEngine.git
cd SoupBinEngine
make venv                    # Python tools, cocotb and the test dependencies in .venv
make help                    # list targets and build settings
```

**2. Check it without hardware.** This is what CI runs.

```bash
make lint                    # Verilator lint, testbench coverage, ruff, mypy, shellcheck
make gen-check               # generated register files match their YAML
make sim                     # cocotb testbenches, in parallel
make test-sw                 # host software and tool tests
```

**3. Build and test on the board.** Bitstreams are loaded over JTAG only, so a power cycle restores
whatever is in flash; the configuration flash is never written. Put the JTAG cable's serial in an
untracked `local.mk` (`JTAG_SERIAL := <serial>`; `make hw-scan` lists the cables).

```bash
make eth-ll-bit              # bring-up bitstream, low-latency MAC/PCS on both cages (~10 min)
make hw-eth-ll               # load it and run the link test in transceiver loopback (~1 min)
make hw-eth-ll-latency       # measure the loop latency through the transceivers (~2 min)
make nic-bit                 # the two-port NIC, host over JTAG
make nic-pcie-bit            # the same with PCIe as the host channel
make nic-bit FLOWS=16        # build the JTAG image with an order port
make t2t-pcie-bit            # tick-to-trade over PCIe (FLOWS=16, FEED_PORT=0)
```

To use the NIC as a Linux network interface, [set up the TAP devices](docs/host.md#a-port-as-a-network-interface)
and run `make nic-tap`. This optional bridge loads the default JTAG image and runs until Ctrl-C.

For the duplex test, load the 16-flow JTAG image on the card. Cable SFP0 to the partner NIC
and start the exchange daemon with capture enabled as described in
[the test setup](tests/hw/port0_duplex.py). The test uses the running image.

```bash
make hw-port0-duplex         # exercise port 0 and save the log and packet capture
```

The default build bypasses the transceiver buffers and uses the one-flop synchroniser.
`GT_BYPASS=0` and `SYNC_STAGES=2` select the other variants; pass the same settings to every target.
Logs from the board are kept in [`docs/evidence/`](docs/evidence).

**4. Watch the loop in a browser.** The console shows the books, the sessions, the rules, the
capture and the card's telemetry, and serves them over Tailscale
([docs/console.md](docs/console.md)). By default it runs the exchange and the card model in one
process. To run rules on the FPGA, build the PCIe image with `make t2t-pcie-bit`, load it
over JTAG and start the exchange daemon on the partner NIC. For the lab socket in the guide,
use `--hw --executor card --exchange unix:/run/soupbin/exch.sock`. To run the rules on the
host, use `--executor host`, which also works with `make nic-pcie-bit FLOWS=16`.

```bash
.venv/bin/python -m sw.apps.console --mock --self-test   # check the loop locally and exit
.venv/bin/python -m sw.apps.console --host 127.0.0.1     # open the printed URL on this machine
```

**5. Change a register map or a protocol layout.** Edit `csr/<block>.yaml` or
`proto/<protocol>.yaml`, then run `make gen`. It regenerates the AXI4-Lite block, the Python map and
the block's cocotb test ([docs/registers.md](docs/registers.md)), or the RTL offset package and the
Python field tables ([docs/protocols.md](docs/protocols.md)).

## Repository layout

```text
rtl/
  l0_eth/        low-latency 10GBASE-R MAC/PCS, receive and transmit
  l1_line/       line side: frame timestamps, receive classifier, transmit mux and pre-emption
  l1_host/       host frame rings, receive and transmit
  l2_pkt/        packet helpers for the hot path: parsers, framer, taps, checksums, stamping, templates
  l2_flow/       TCP flow hand-off: the flow table, stamper and host commands
  l3_infra/      AXI4-Lite front ends, FIFOs, rings, event log, latency probes, timestamps
  l4_proto/      MoldUDP64 receive, sequence checks and Titan ITCH field taps
  l5_t2t/        banked tables, risk checks, host fire, order emission and event log
  top/           feed and trading block integration with the NIC
  nic/           the two-port NIC: one cage's datapath, and both cages behind the host map
  common/        shared packages
  csr/           register blocks generated from csr/
  proto/         protocol offset packages generated from proto/
  board/         board tops and the transceiver wrapper
tb/              cocotb testbenches, one per module, mirroring rtl/; models in tb/lib/
csr/             register maps (YAML), the source of rtl/csr/ and sw/hal/regmaps/
proto/           protocol layouts (YAML), the source of rtl/proto/ and sw/proto/fields/
constraints/     timing constraints on top of the BSP board files
ip/              transceiver wizard configurations
scripts/         Vivado build and timing scripts
tests/hw/        board tests, over JTAG and PCIe
sw/hal/          the NIC driver, register access, bus backends (PCIe, JTAG, simulation, mock card)
sw/proto/        protocol field model, generated field tables, MoldUDP64/ITCH/SoupBinTCP/OUCH codecs
sw/pktio/        raw frames per port, the TAP bridge, pcap files, Ethernet/IPv4/UDP framing
sw/flow/         userspace TCP client that hands its connection to the card and takes it back
sw/apps/         host programs: the web console, t2ttop, rule sets, the order session (SoupBinTCP/OUCH), t2tlog
sw/strategy/     the strategy API and the example BBO lifter
sw/book/         host order book built from the ITCH feed
tools/           register and protocol generators, synthetic SGX feed, lab exchange, SystemVerilog lint, test map
docs/            design notes, latency budget, registers, hardware evidence
bsp/             AS02MC04 board support package (git submodule)
```

Every module `rtl/**/<name>.sv` has a `tb/**/test_<name>.py`; `make lint` fails if one is missing.

## Docs

| Document | Contents |
|----------|----------|
| [dependencies.md](docs/dependencies.md) | Tools for simulation, board builds and the handbook |
| [Handbook (PDF)](docs/handbook/main.pdf) | Protocols, hardware and software with decoded board captures. The [LaTeX source](docs/handbook) builds with `docs/handbook/build.sh`. |
| [mac.md](docs/mac.md) | The BSP MAC/PCS baseline stage by stage, and the loop latency measured on the board |
| [latency_budget.md](docs/latency_budget.md) | Tick-to-trade budget, where the cycles go, the speculation deadline, one-flop synchroniser MTBF |
| [nic.md](docs/nic.md) | The two-port NIC: datapath, host channels (JTAG, PCIe), address map, frame rings, resets, match table |
| [host.md](docs/host.md) | Host software: the bus backends, the NIC driver, the mock card, the TAP bridge, t2tlog |
| [flow.md](docs/flow.md) | The TCP flow hand-off: the flow table, ownership, the stamper, the order port |
| [t2t.md](docs/t2t.md) | The tick-to-trade block: registers, tables, the trigger, send modes, timing, the log |
| [t2tctl.md](docs/t2tctl.md) | Rule sets: the JSON format, validation, compiling, applying by bank swap, the host executor |
| [console.md](docs/console.md) | The web console over Tailscale, the [t2ttop dashboard](docs/console.md#t2ttop), the API and the runtime. |
| [strategy.md](docs/strategy.md) | The strategy API, the example BBO lifter and the end-to-end loop in mock mode |
| [ports.md](docs/ports.md) | Port roles: the feed and the order sessions share SFP0; the lab profile |
| [exchange_sim.md](docs/exchange_sim.md) | The lab exchange: matching engine, market data, order sessions, other players |
| [order_session.md](docs/order_session.md) | The host's order sessions: login, hand-off to the card, tokens, order state |
| [packet.md](docs/packet.md) | Packet helpers for the hot path: parser, framer, taps, checksums, ASCII counter, stamper, template emitter |
| [feed.md](docs/feed.md) | Feed receive on the card: MoldUDP64 sequence tracking, the ITCH field taps, the decode on the feed port (`top_feed`) and pcap replay |
| [registers.md](docs/registers.md) | Register map format, the generator and access from Python |
| [protocols.md](docs/protocols.md) | Protocol layouts, generated offsets and field tables, codecs, the synthetic feed |
| [order_book.md](docs/order_book.md) | The host order book: why it lives on the host, sequencing, snapshots, updates for strategy logic |
| [specs/VERSIONS.md](docs/specs/VERSIONS.md) | Which specification version each protocol layout is checked against |
| [evidence/](docs/evidence) | Logs from runs on the board |

## Test data

Market data captures are licensed and are never committed. Point `TESTDATA_DIR` at them; tests that
need them are skipped when it is unset, and everything else runs on synthetic data. When `NIGHTLY_RUNNER` is set to `true`,
a [nightly job](.github/workflows/nightly.yml) on a self-hosted runner replays the captures through the decode
([pcap replay](docs/feed.md#replaying-pcap-files)). Orders go to the SGX test environment only
after a mock exchange, and never to production without sign-off.

## Acknowledgements

SoupBinEngine is the companion to the [AS02MC04 BSP](https://github.com/yeoshuyi/AS02MC04-BSP), by
the same author. The BSP provides the board constraints, the build flow, the board-test helpers and
the library modules used here, and the receive and transmit PCS stages started from its code. The
BSP credits the community reverse-engineering of the board it draws on. The
[Attribution](ATTRIBUTION.md) page lists every file derived from the BSP, the standards and
specifications the design follows, and the tools and libraries the build and tests use.

## License

MIT, see [LICENSE](LICENSE).
