# SPDX-License-Identifier: MIT
# Copyright (c) 2026 AS02MC04-BSP contributors
# Derived from AS02MC04-BSP examples/pcie_dma/ip/xdma_0.tcl: the same PCIe Gen3 x8 endpoint
# (quad 225, lane order "Top", 256-bit AXI at 250 MHz, one H2C and one C2H channel), with the
# AXI4-Lite master on BAR 0 widened to 2 MB, enough for the NIC's address map (nine 128 KB windows).
# The module keeps the BSP's name, xdma_0, so its port stub serves lint and simulation.
# Class code 05/80/00 (other memory controller), as in the BSP from v0.1.0: the IP's default,
# 07/00/01, is a 16450 serial port, which the host's 8250_pci driver would try to claim.
create_ip -name xdma -vendor xilinx.com -library ip -module_name xdma_0 -dir $::bsp_ip_dir -force
set ip [get_ips xdma_0]
set_property -dict {CONFIG.mode_selection Advanced CONFIG.en_gt_selection true} $ip
set_property -dict [list \
    CONFIG.pl_link_cap_max_link_width {X8} \
    CONFIG.pl_link_cap_max_link_speed {8.0_GT/s} \
    CONFIG.ref_clk_freq {100_MHz} \
    CONFIG.select_quad {GTY_Quad_225} \
    CONFIG.lane_order {Top} \
    CONFIG.xdma_rnum_chnl {1} CONFIG.xdma_wnum_chnl {1} \
    CONFIG.axilite_master_en {true} CONFIG.axilite_master_size {2} CONFIG.axilite_master_scale {Megabytes} \
    CONFIG.pf0_device_id {9038} \
    CONFIG.pf0_base_class_menu {Memory_controller} CONFIG.pf0_sub_class_interface_menu {Other_memory_controller} \
    CONFIG.pf0_class_code_base {05} CONFIG.pf0_class_code_sub {80} CONFIG.pf0_class_code_interface {00} \
    CONFIG.cfg_mgmt_if {false} \
] $ip
