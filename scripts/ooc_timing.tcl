# Out-of-context synthesis, place and route of one module, to check its timing in isolation.
#   vivado -mode batch -source scripts/ooc_timing.tcl -tclargs <top> <out_dir> \
#       [-impl explore|timing] [clk_port ...]
# Every listed clock port gets the 161.13 MHz period. Inputs and outputs are constrained as if a
# register sat on the other side with INPUT_DELAY / OUTPUT_DELAY of routing, against the clocks of
# the registers each port reaches (inputs) or comes from (outputs), so paths through the ports are
# timed in every clock domain. Ports that reach no register are listed. Writes timing.rpt and
# utilization.rpt to <out_dir>; prints "OOC: <top> WNS=<ns> TNS=<ns>" and fails if WNS is negative.

set top     [lindex $argv 0]
set out_dir [file normalize [lindex $argv 1]]
set clocks  [lrange $argv 2 end]
set placement ""
if {[lindex $clocks 0] eq "-impl"} {
    switch -- [lindex $clocks 1] {
        explore { set placement Explore }
        timing  { set placement ExtraTimingOpt }
        default { error "OOC: expected -impl explore or -impl timing" }
    }
    set clocks [lrange $clocks 2 end]
}
if {[llength $clocks] == 0} { set clocks {clk} }

set root    [file normalize [file join [file dirname [info script]] ..]]
set part    xcku3p-ffvb676-1-e
set period  6.206
set io_delay 1.0

file mkdir $out_dir
set_part $part
set pkgs [lsort [glob -nocomplain [file join $root rtl * *_pkg.sv]]]
set mods [lsort [glob -nocomplain [file join $root rtl * *.sv]]]
foreach f $pkgs { read_verilog -sv $f }
foreach f $mods { if {[lsearch $pkgs $f] < 0} { read_verilog -sv $f } }
foreach f [lsort [glob [file join $root bsp lib rtl *.sv]]] { read_verilog -sv $f }

synth_design -top $top -part $part -mode out_of_context -flatten_hierarchy rebuilt
foreach c $clocks {
    create_clock -name $c -period $period [get_ports $c]
}
# Several clocks are independent (recovered RX vs local TX); crossings are checked by report_cdc
# in the full build, not by setup timing here.
if {[llength $clocks] > 1} {
    set groups {}
    foreach c $clocks { lappend groups -group [get_clocks $c] }
    set_clock_groups -asynchronous {*}$groups
}
# The clocks of the registers a port feeds (input) or is fed from (output). With the clocks in
# asynchronous groups, a port delay against any other clock would leave its paths untimed.
proc port_clocks {port} {
    if {[get_property DIRECTION $port] eq "IN"} {
        set pins [all_fanout -quiet -from $port -endpoints_only -flat]
    } else {
        set pins [all_fanin -quiet -to $port -startpoints_only -flat]
    }
    set cells [get_cells -quiet -of_objects $pins]
    if {[llength $cells] == 0} { return {} }
    return [get_clocks -quiet -of_objects [get_pins -quiet -of_objects $cells -filter {IS_CLOCK}]]
}
set data_in  [get_ports -filter {DIRECTION == IN} -quiet]
set data_out [get_ports -filter {DIRECTION == OUT} -quiet]
foreach c $clocks { set data_in [lsearch -all -inline -not -exact $data_in [get_ports $c]] }
set unclocked {}
foreach name [concat $data_in $data_out] {
    set p [get_ports $name]
    set port_clks [port_clocks $p]
    if {[llength $port_clks] == 0} { lappend unclocked $p; continue }
    foreach c $port_clks {
        if {[get_property DIRECTION $p] eq "IN"} {
            set_input_delay -clock $c -add_delay $io_delay $p
        } else {
            set_output_delay -clock $c -add_delay $io_delay $p
        }
    }
}
if {[llength $unclocked]} { puts "OOC: ports reaching no register (untimed): [lsort $unclocked]" }

opt_design
if {$placement eq ""} {
    place_design
    route_design
} else {
    place_design -directive $placement
    phys_opt_design -directive AggressiveExplore
    route_design -directive AggressiveExplore
    if {[get_property SLACK [get_timing_paths -max_paths 1 -setup]] < 0} {
        phys_opt_design -directive AggressiveExplore
    }
}
report_timing_summary -max_paths 10 -file [file join $out_dir timing.rpt]
report_utilization -file [file join $out_dir utilization.rpt]
set wns [get_property SLACK [get_timing_paths -max_paths 1 -setup]]
set tns 0.0
foreach p [get_timing_paths -max_paths 1000 -setup] {
    set s [get_property SLACK $p]
    if {$s < 0} { set tns [expr {$tns + $s}] }
}
puts "OOC: $top WNS=$wns TNS=$tns"
if {$wns < 0} { error "OOC: $top misses timing at $period ns" }
