# SPDX-License-Identifier: MIT
# Copyright (c) 2026 AS02MC04-BSP contributors
# Non-project flow adapted from bsp/scripts/tcl/as02mc04_build.tcl. bsp::build has no
# implementation directives and writes the bitstream before checking timing.
#   vivado -mode batch -source scripts/build_t2t.tcl -tclargs <out> <sync> <bypass> <flows> <feed>

set root [file normalize [file join [file dirname [info script]] ..]]
source [file join $root bsp scripts tcl as02mc04_build.tcl]
source [file join $root scripts signoff.tcl]
lassign $argv out sync bypass flows feed
if {$sync ni {1 2} || $bypass ni {0 1} || $feed ni {0 1} ||
    ![string is integer -strict $flows] || $flows < 1 || $flows > 16} {
    error "expected output directory, SYNC_STAGES (1|2), GT_BYPASS (0|1), FLOWS (1..16), FEED_PORT (0|1)"
}
set out [file normalize $out]
set top top_t2t_pcie
set ::bsp_ip_dir $out/ip
file mkdir $::bsp_ip_dir
cd $out
create_project -in_memory -part $bsp::part
set_property TARGET_LANGUAGE Verilog [current_project]
source [file join $root ip xdma_nic.tcl]
source [file join $root ip [expr {$bypass ? "gt_sfp_byp.tcl" : "gt_sfp.tcl"}]]
foreach ip [get_ips] {
    set_property GENERATE_SYNTH_CHECKPOINT false [get_files [get_property IP_FILE $ip]]
    generate_target all [get_ips $ip]
}

# Match tb/runner.py: pkt_pkg first, then the remaining packages by name, then the modules.
set rtl [file join $root rtl]
set sources [list $rtl/common/pkt_pkg.sv]
foreach f [lsort -index end [lmap path [glob $rtl/*/*_pkg.sv] {file split $path}]] {
    set pkg [file join {*}$f]
    if {$pkg ni $sources} { lappend sources $pkg }
}
foreach f [lsort [glob $rtl/*/*.sv]] {
    if {$f ni $sources && [file tail [file dirname $f]] ne "board"} { lappend sources $f }
}
lappend sources $rtl/board/gt_sfp_pair.sv $rtl/board/$top.sv
read_verilog -sv [concat $sources [lsort [glob $root/bsp/lib/rtl/*.sv]]]

foreach frag {config clk_sys clk_sfp_ref sfp_gt sfp_ctrl clk_pcie_ref pcie_perst pcie_gt} {
    read_xdc $root/bsp/board/xdc/$frag.xdc
}
# Only the NIC moves down a level. Keep the GT clocks and waivers at board scope.
foreach name {nic_core nic_flows} {
    set src [open $root/constraints/$name.xdc r]
    set dst [open $out/$name.xdc w]
    puts -nonewline $dst [string map {nic_i/ t2t_i/u_nic/} [read $src]]
    close $src
    close $dst
    read_xdc $out/$name.xdc
}
read_xdc $root/constraints/nic_pcie.xdc
read_xdc $root/constraints/t2t_pcie.xdc

synth_design -top $top -part $bsp::part -generic SYNC_STAGES=$sync \
    -generic GT_BUFFER_BYPASS=$bypass -generic FLOWS=$flows -generic FEED_PORT=$feed
opt_design
place_design -directive Explore
phys_opt_design -directive AggressiveExplore
route_design -directive Explore
phys_opt_design -directive AggressiveExplore

# Record the FIFO endpoints before waiving them, including physical optimisation replicas.
report_cdc -details -file $out/cdc_before_fifo_waivers.rpt
read_xdc $root/constraints/t2t_fifo.xdc
report_timing_summary -max_paths 10 -file $out/timing_summary.rpt
report_utilization -file $out/utilization.rpt
report_drc -file $out/drc.rpt
report_clock_interaction -file $out/clock_interaction.rpt
report_bus_skew -file $out/bus_skew.rpt
set wns [get_property SLACK [get_timing_paths -max_paths 1 -setup]]
set whs [get_property SLACK [get_timing_paths -max_paths 1 -hold]]
puts "T2T-PCIE-BUILD: $top WNS=$wns WHS=$whs"
if {$wns < 0 || $whs < 0} {
    foreach check {setup hold} {
        report_timing -$check -max_paths 10 -file $out/worst_$check.rpt
    }
    error "$top: timing not met"
}
if {[regexp {Slack \(VIOLATED\)} [report_bus_skew -return_string]]} {
    error "$top: bus skew violation, see bus_skew.rpt"
}
signoff $out $sync T2T-PCIE-BUILD
set fh [open $out/cdc.rpt r]
set cdc [read $fh]
close $fh
if {[regexp -line {^\s*CDC-[0-9]+\s+Critical\s+[1-9]} $cdc]} {
    error "$top: unwaived critical crossings, see cdc.rpt"
}
write_bitstream -force $out/$top.bit
puts "T2T-PCIE-BUILD: done $out/$top.bit"
