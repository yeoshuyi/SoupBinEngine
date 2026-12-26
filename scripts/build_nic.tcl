# Build the two-port NIC bitstream with the BSP's non-project flow: top_nic (host over JTAG) or
# top_nic_pcie (host over PCIe).
#   vivado -mode batch -source scripts/build_nic.tcl -tclargs <out_dir> [SYNC_STAGES] [GT_BYPASS] [jtag|pcie]
#     [FLOWS]
# Defaults as for the bring-up design: a one-flop receive synchroniser, the transceiver buffers
# bypassed, JTAG, and no flows (FLOWS > 0 makes port 0 an order port with that many TCP flows).
# Besides the BSP reports, writes routed.dcp, cdc.rpt, mtbf.rpt and settle.rpt to <out_dir>, and
# fails if the sign-off checks do (scripts/signoff.tcl).

set root [file normalize [file join [file dirname [info script]] ..]]
source [file join $root bsp scripts tcl as02mc04_build.tcl]
source [file join $root scripts signoff.tcl]
set out    [file normalize [lindex $argv 0]]
set sync   [expr {[llength $argv] > 1 ? [lindex $argv 1] : 1}]
set bypass [expr {[llength $argv] > 2 ? [lindex $argv 2] : 1}]
set host   [expr {[llength $argv] > 3 ? [lindex $argv 3] : "jtag"}]
set flows  [expr {[llength $argv] > 4 ? [lindex $argv 4] : 0}]
if {$host ni {jtag pcie}} { error "host must be jtag or pcie, not $host" }
set top    [expr {$host eq "pcie" ? "top_nic_pcie" : "top_nic"}]

# Packages first, then the modules.
set sources [list \
    [file join $root rtl l1_line line_pkg.sv] [file join $root rtl l1_host host_pkt_pkg.sv] \
    [file join $root rtl l2_flow flow_pkg.sv]]
foreach dir {l0_eth l1_line l1_host l2_flow nic} {
    foreach f [lsort [glob [file join $root rtl $dir *.sv]]] {
        if {[lsearch $sources $f] < 0} { lappend sources $f }
    }
}
foreach m [list gt_sfp_pair $top] {
    lappend sources [file join $root rtl board $m.sv]
}
set infra {csr_axil cdc_hold_bus fifo_sync ram_dp ring_writer ring_reader ring_index_cdc \
           ring_reset_bridge axil_ring_port ts_counter cdc_cmd cdc_snapshot axil_null flow_watch ram_sdp \
           axil_cdc}
if {$host eq "pcie"} { lappend infra axi_to_axil axil_arbiter }
foreach m $infra {
    lappend sources [file join $root rtl l3_infra $m.sv]
}
lappend sources [file join $root rtl csr nic_csr.sv]
foreach m {bsp_sync_bit bsp_cdc_gray_count bsp_crc32_word bsp_axil_demux bsp_axil_drp} {
    lappend sources [file join $root bsp lib rtl $m.sv]
}
set gt_ip [file join $root ip [expr {$bypass ? "gt_sfp_byp.tcl" : "gt_sfp.tcl"}]]

if {$host eq "pcie"} {
    set host_ip  [file join $root ip xdma_nic.tcl]
    set host_xdc {clk_pcie_ref pcie_perst pcie_gt}
    set tag      NIC-PCIE-BUILD
} else {
    set host_ip  [file join $root bsp examples eth_sfp ip jtag_axi_0.tcl]
    set host_xdc {}
    set tag      NIC-BUILD
}

# Constraints of what only a design with flows has: a set_bus_skew that matches nothing fails.
set flow_xdc [expr {$flows > 0 ? [list [file join $root constraints nic_flows.xdc]] : {}}]

bsp::build -top $top \
    -generics [list SYNC_STAGES=$sync GT_BUFFER_BYPASS=$bypass FLOWS=$flows] \
    -sources $sources \
    -xdc [concat {clk_sys clk_sfp_ref sfp_gt sfp_ctrl} $host_xdc] \
    -extra_xdc [list [file join $root constraints nic_core.xdc] \
                     [file join $root constraints [expr {$host eq "pcie" ? "nic_pcie.xdc" : "nic.xdc"}]] \
                     {*}$flow_xdc] \
    -ips [list $host_ip $gt_ip] \
    -out $out

signoff $out $sync $tag
puts "$tag: done $out"
