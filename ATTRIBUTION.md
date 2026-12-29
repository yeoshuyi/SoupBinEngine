<!-- SPDX-License-Identifier: MIT -->
# Attribution

SoupBinEngine is built on the [AS02MC04 BSP](https://github.com/yeoshuyi/AS02MC04-BSP), by the same
author and under the same MIT licence. This page lists:
- what comes from the BSP;
- the standards and specifications the design follows;
- the tools and libraries the build and the tests use.

No third-party code is copied into this repository. The one exception is the port lists in
`tb/stubs/ip_stubs.sv`, taken from the instantiation templates Vivado generates for the IP cores,
so lint and simulation can elaborate the board top.

## The AS02MC04 BSP

- **Repository:** [yeoshuyi/AS02MC04-BSP](https://github.com/yeoshuyi/AS02MC04-BSP), included as the
  `bsp/` submodule
- **Author:** Yeo Shu Yi (also the author of SoupBinEngine)
- **Licence:** MIT

**Used as it is**, through the submodule:
- the board constraint fragments (clocks, SFP transceivers and sideband signals);
- the Vivado non-project build flow, and the JTAG and AXI Tcl helpers the board tests use;
- library RTL: `bsp_sync_bit`, `bsp_cdc_gray_count`, `bsp_crc32_word`, and the test-frame generator
  and checker (`bsp_eth_pkt_gen`, `bsp_eth_pkt_check`);
- the unmodified BSP MAC/PCS (`bsp_eth_mac_pcs`), the baseline the low-latency MAC/PCS is measured
  against;
- the Xilinx primitive port stubs used for linting and simulation;
- the JTAG-to-AXI IP configuration of the BSP's Ethernet example.

**Copied and changed.** Each of these files keeps the BSP's MIT header and names its source:

| File | Derived from | Changes |
|---|---|---|
| `rtl/l0_eth/eth_rx_gearbox.sv` | `lib/rtl/bsp_baser_rx_gearbox.sv` | 64-bit datapath only |
| `rtl/l0_eth/eth_block_lock.sv` | `lib/rtl/bsp_baser_block_lock.sv` | one block per cycle |
| `rtl/l0_eth/eth_rx_descramble.sv` | `lib/rtl/bsp_baser_descrambler.sv` | one block per cycle, optional output register |
| `rtl/l0_eth/eth_tx_scramble.sv` | `lib/rtl/bsp_baser_scrambler.sv` | one block per cycle |
| `rtl/l0_eth/eth_tx_gearbox.sv` | `lib/rtl/bsp_baser_tx_gearbox.sv` | 64-bit datapath only |
| `rtl/board/top_eth_ll.sv` | `examples/eth_sfp/rtl/as02mc04_eth_sfp.sv` | 10GBASE-R only, low-latency MAC/PCS, latency meters, frame injector |
| `rtl/board/gt_sfp_pair.sv` | `examples/eth_sfp/rtl/as02mc04_eth_sfp.sv` | transceiver buffer bypass, per-channel receive clocks |
| `ip/gt_sfp_config.tcl` | `examples/eth_sfp/ip/gt_sfp.tcl` | 10GBASE-R only, buffer-bypass variant |
| `tests/hw/eth_ll.tcl` | `tests/eth_sfp.tcl` | 10GBASE-R only, for the low-latency bring-up design |

**Board knowledge.** Everything known about the AS02MC04 (pinout, clocks, transceiver placement,
quirks) comes from the BSP. The BSP in turn credits the community reverse-engineering it draws on
in its own [ATTRIBUTION.md](https://github.com/yeoshuyi/AS02MC04-BSP/blob/main/ATTRIBUTION.md).
Those credits carry over to this project.

## Standards and specifications

| Document | Used for |
|---|---|
| IEEE 802.3, clause 49 (64b/66b PCS for 10GBASE-R) | The low-latency MAC/PCS: block types, scrambler, block lock |
| MoldUDP64 and SoupBinTCP specifications (Nasdaq, public) | `proto/moldudp64.yaml`, `proto/soupbintcp.yaml` |
| Genium INET ITCH and OUCH (Nasdaq technology on which SGX Titan is built) | Baseline layouts in `proto/sgx_titan_itch.yaml` and `proto/sgx_titan_ouch.yaml` |
| SGX Titan ITCH & GLIMPSE and OUCH specifications (SGX) | The layouts are checked against these; versions are recorded in [docs/specs/VERSIONS.md](docs/specs/VERSIONS.md) |

The SGX specifications and any SGX market data are licensed by SGX. They are not included in this
repository. The protocol layouts here are written from the field tables, not copied from the
documents.

## Tools and libraries

Used to build and test the design. They are not included in this repository; `uv` and the
container image install them.

| Project | Licence | Used for |
|---|---|---|
| [cocotb](https://www.cocotb.org/) | BSD-3-Clause | Every testbench |
| [cocotb-coverage 2.0](https://github.com/mciepluc/cocotb-coverage) | BSD-2-Clause | Functional coverage of feed triggers |
| [python-constraint 1.3.1](https://github.com/python-constraint/python-constraint) | BSD | Constraint solver used by cocotb-coverage |
| [cocotbext-axi](https://github.com/alexforencich/cocotbext-axi) and [cocotbext-eth](https://github.com/alexforencich/cocotbext-eth), by Alex Forencich | MIT | AXI4-Lite and AXI4-Stream bus models in the testbenches |
| [Verilator](https://www.veripool.org/verilator/) | LGPL-3.0-only or Artistic-2.0 | Lint and simulation |
| [pytest](https://pytest.org/) and pytest-xdist | MIT | Test runner |
| [Scapy](https://scapy.net/) | GPL-2.0-only | Imported only by test files, as an independent check of the frames and pcap files the host code builds |
| [PyYAML](https://pyyaml.org/) | MIT | Reading the register and protocol descriptions |
| [PyArrow](https://arrow.apache.org/docs/python/) | Apache-2.0 | Writing tick-to-trade log records to Parquet |
| [Ruff](https://docs.astral.sh/ruff/), [mypy](https://mypy-lang.org/), types-PyYAML | MIT, MIT, Apache-2.0 | Python lint, formatting and type checks |
| [ShellCheck](https://www.shellcheck.net/) (through shellcheck-py) | GPL-3.0 (shellcheck-py: MIT) | Shell script lint |
| [uv](https://docs.astral.sh/uv/) | MIT or Apache-2.0 | Python environment |
| AMD Vivado ML Standard 2025.1 and its IP cores (transceiver wizard, JTAG-to-AXI) | AMD licence | Synthesis, implementation and the board tests; the IP cores are generated at build time from the Tcl in `ip/` and the BSP, and are not committed |

## Trademarks

SGX, Nasdaq, AMD, Alibaba Cloud and the other product and company names here are trademarks of
their owners. They are used only to identify the hardware, software and protocols this project
works with. The project is not affiliated with or endorsed by any of these companies.

## Missing someone?

If something here draws on your work and isn't credited correctly, please open an issue.
