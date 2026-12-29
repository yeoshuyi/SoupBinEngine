# Entry points. `make help` lists them.

SHELL  := /bin/bash
PYTHON ?= .venv/bin/python

# Board-specific settings (for example JTAG_SERIAL) go in an untracked local.mk.
-include local.mk
VIVADO_SETTINGS ?= /tools/Xilinx/2025.1/Vivado/settings64.sh
JTAG_SERIAL     ?=
export VIVADO_SETTINGS JTAG_SERIAL

SH_SRC := $(shell git ls-files '*.sh' 2>/dev/null)
PY_DIRS := $(wildcard tools sw tb)
# Test folders that exist so far; pytest fails on a missing path.
SIM_DIRS := $(wildcard tb)
SW_DIRS := $(wildcard sw tools)

.PHONY: help venv lint lint-py lint-sh lint-sv tb-map gen gen-check sim test-sw hw-scan ooc \
	eth-ll-bit hw-eth-ll hw-eth-ll-latency nic-bit nic-pcie-bit t2t-pcie-bit nic-tap as02dma hw-port0-duplex

help:
	@echo "make venv          create .venv with the simulation and dev tools (uv sync)"
	@echo "make lint          Verilator lint, testbench map, ruff, mypy, shellcheck"
	@echo "make gen           regenerate register blocks (csr/*.yaml) and protocol tables (proto/*.yaml)"
	@echo "make gen-check     fail if any generated file differs from its YAML"
	@echo "make sim           cocotb testbenches (pytest tb/)"
	@echo "make test-sw       host software and tool tests (pytest sw/ tools/)"
	@echo "make hw-scan       list JTAG cables and find the AS02MC04 (read-only)"
	@echo "make ooc MOD=<m>   out-of-context place and route of one module at 161.13 MHz"
	@echo "                   OOC_IMPL=explore or timing enables physical optimization"
	@echo "make eth-ll-bit    build the bring-up bitstream (SYNC_STAGES=1|2, GT_BYPASS=1|0)"
	@echo "make hw-eth-ll     load it over JTAG and run the PMA loopback link test (~1 min)"
	@echo "make hw-eth-ll-latency  measure loop latency on the board (RESETS=20, ~2 min)"
	@echo "make nic-bit       build the two-port NIC bitstream (SYNC_STAGES, GT_BYPASS as above;"
	@echo "                   FLOWS=16 makes port 0 an order port with 16 TCP flows)"
	@echo "make nic-pcie-bit  the NIC with PCIe (XDMA) as the host channel"
	@echo "make t2t-pcie-bit  tick-to-trade over PCIe (FLOWS=16, FEED_PORT=0)"
	@echo "make nic-tap       load the NIC over JTAG and bridge its ports to TAP devices sbe0/1"
	@echo "make hw-port0-duplex  port 0 against the exchange daemon on the partner NIC (JTAG, ~1 min)"
	@echo "make as02dma       build the BSP's PCIe driver library (for the PCIe host backend)"
	@echo "Variables: JTAG_SERIAL=$(or $(JTAG_SERIAL),<auto>)  SYNC_STAGES=$(SYNC_STAGES)  GT_BYPASS=$(GT_BYPASS)"
	@echo "           VIVADO_SETTINGS=$(VIVADO_SETTINGS)"

venv:
	uv sync

lint: tb-map lint-sv lint-py lint-sh

tb-map:
	$(PYTHON) -m tools.check_tb_map.check_tb_map

lint-sv:
	$(PYTHON) -m tools.lint_sv.lint_sv

lint-py:
	$(PYTHON) -m ruff check .
	$(PYTHON) -m ruff format --check .
	@if [ -n "$(PY_DIRS)" ]; then $(PYTHON) -m mypy $(PY_DIRS); fi

lint-sh:
	@if [ -n "$(SH_SRC)" ]; then .venv/bin/shellcheck $(SH_SRC); fi

gen:
	$(PYTHON) -m tools.csrgen.csrgen
	$(PYTHON) -m tools.protogen.protogen

gen-check:
	$(PYTHON) -m tools.csrgen.csrgen --check
	$(PYTHON) -m tools.protogen.protogen --check

sim:
	$(if $(SIM_DIRS),$(PYTHON) -m pytest -n auto $(SIM_DIRS),@echo "sim: no testbenches yet")

test-sw:
	$(if $(SW_DIRS),$(PYTHON) -m pytest $(SW_DIRS),@echo "test-sw: no tests yet")

hw-scan:
	@$(MAKE) -s -C bsp hw-scan

# Clock ports of MOD, each constrained to 161.13 MHz (CLOCKS="clk rx_clk" for two).
CLOCKS ?= clk
# Keep strategy reports separate from the default timing figures.
OOC_IMPL ?=
OOC_OUT = build/ooc/$(MOD)$(if $(OOC_IMPL),/$(OOC_IMPL))
ooc:
ifneq ($(OOC_IMPL),$(filter explore timing,$(firstword $(OOC_IMPL))))
	$(error OOC_IMPL must be empty, explore or timing)
endif
	@test -n "$(MOD)" || { echo "usage: make ooc MOD=<module> [CLOCKS=<ports>]"; exit 2; }
	@mkdir -p $(OOC_OUT)
	@cd $(OOC_OUT) && . $(VIVADO_SETTINGS) >/dev/null && \
		vivado -mode batch -nojournal -nolog -notrace -source $(CURDIR)/scripts/ooc_timing.tcl \
		-tclargs $(MOD) . $(if $(OOC_IMPL),-impl $(OOC_IMPL) )$(CLOCKS) > vivado.out 2>&1; status=$$?; \
		grep -E '^(OOC|ERROR)' vivado.out; exit $$status

# Bring-up bitstream with the low-latency MAC/PCS, one build directory per variant.
SYNC_STAGES ?= 1
GT_BYPASS   ?= 1
FLOWS       ?= 0
ETH_LL_OUT  := build/hw/eth_ll_sync$(SYNC_STAGES)$(if $(filter 1,$(GT_BYPASS)),_byp)
VIVADO_BATCH = . $(VIVADO_SETTINGS) >/dev/null && vivado -mode batch -nojournal -nolog -notrace
eth-ll-bit:
	@mkdir -p $(ETH_LL_OUT)
	@cd $(ETH_LL_OUT) && $(VIVADO_BATCH) -source $(CURDIR)/scripts/build_eth_ll.tcl \
		-tclargs . $(SYNC_STAGES) $(GT_BYPASS) > vivado.out 2>&1; status=$$?; \
		grep -E '^(BSP|ETH-LL-BUILD|ERROR|CRITICAL)' vivado.out; exit $$status

# The two-port NIC bitstream, one build directory per variant (same settings as eth-ll-bit).
NIC_VARIANT := sync$(SYNC_STAGES)$(if $(filter 1,$(GT_BYPASS)),_byp)$(if $(filter-out 0,$(FLOWS)),_flows$(FLOWS))
NIC_OUT := build/hw/nic_$(NIC_VARIANT)
NIC_PCIE_OUT := build/hw/nic_pcie_$(NIC_VARIANT)
nic-bit:
	@mkdir -p $(NIC_OUT)
	@cd $(NIC_OUT) && $(VIVADO_BATCH) -source $(CURDIR)/scripts/build_nic.tcl \
		-tclargs . $(SYNC_STAGES) $(GT_BYPASS) jtag $(FLOWS) > vivado.out 2>&1; status=$$?; \
		grep -E '^(BSP|NIC-BUILD|ERROR|CRITICAL)' vivado.out; exit $$status

nic-pcie-bit:
	@mkdir -p $(NIC_PCIE_OUT)
	@cd $(NIC_PCIE_OUT) && $(VIVADO_BATCH) -source $(CURDIR)/scripts/build_nic.tcl \
		-tclargs . $(SYNC_STAGES) $(GT_BYPASS) pcie $(FLOWS) > vivado.out 2>&1; status=$$?; \
		grep -E '^(BSP|NIC-PCIE-BUILD|ERROR|CRITICAL)' vivado.out; exit $$status

FEED_PORT ?= 0
t2t-pcie-bit: FLOWS = 16
T2T_PCIE_OUT = build/hw/t2t_pcie_sync$(SYNC_STAGES)$(if $(filter 1,$(GT_BYPASS)),_byp)_flows$(FLOWS)_feed$(FEED_PORT)
t2t-pcie-bit:
	@mkdir -p $(T2T_PCIE_OUT)
	@cd $(T2T_PCIE_OUT) && . $(VIVADO_SETTINGS) >/dev/null && \
		nice -n 19 vivado -mode batch -nojournal -nolog -notrace -source $(CURDIR)/scripts/build_t2t.tcl \
		-tclargs . $(SYNC_STAGES) $(GT_BYPASS) $(FLOWS) $(FEED_PORT) > vivado.out 2>&1; status=$$?; \
		grep -E '^(T2T-PCIE-BUILD|ERROR|CRITICAL)' vivado.out; exit $$status

as02dma:
	$(MAKE) -s -C bsp/sw/as02dma BUILD=$(CURDIR)/build/as02dma $(CURDIR)/build/as02dma/libas02dma.so

nic-tap:
	$(PYTHON) -m sw.pktio.tap --serial "$(JTAG_SERIAL)" --bitstream $(NIC_OUT)/top_nic.bit

hw-port0-duplex:
	$(PYTHON) -m tests.hw.port0_duplex --serial "$(JTAG_SERIAL)" --log docs/evidence/port0_duplex_jtag.log \
		--pcap build/port0_duplex.pcap

hw-eth-ll:
	@$(VIVADO_BATCH) -source $(CURDIR)/tests/hw/eth_ll.tcl -tclargs $(ETH_LL_OUT)/top_eth_ll.bit 2>&1 \
		| grep -E '^(INFO: [^[]|PASS|FAIL|BSP)'; exit $${PIPESTATUS[0]}

hw-eth-ll-latency:
	@$(VIVADO_BATCH) -source $(CURDIR)/tests/hw/eth_ll_latency.tcl \
		-tclargs $(ETH_LL_OUT)/top_eth_ll.bit 2>&1 \
		| grep -E '^(INFO: [^[]|PASS|FAIL|BSP)'; exit $${PIPESTATUS[0]}
