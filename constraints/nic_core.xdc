# Shared by top_nic, top_nic_pcie and top_t2t_pcie. The tick-to-trade build rewrites nic_i/
# to t2t_i/u_nic/ for the nested nic_core. All three instantiate the transceivers as gt_i
# and add their own pins and clocks.

# The system clock, the shared transmit clock and each channel's recovered receive clock are
# unrelated. Static signals cross through bsp_sync_bit; counters and FIFO pointers are Gray-coded.
# The system clock is asynchronous to all transceiver clocks, and the two recovered clocks to each
# other. Between the transmit clock and a recovered clock, the receive clock crossing (eth_rx_cdc)
# also carries LUTRAM data that the read side uses as soon as the write pointer has crossed,
# possibly after a single synchroniser flop. Those paths must stay timed, and asynchronous clock
# groups would override any max delay on them, so every path between the two clocks is bounded to
# one period instead (as Xilinx's asynchronous FIFO does for its distributed RAM).
set gt_tx_clk  [get_clocks -of_objects [get_pins -hierarchical -filter {NAME =~ gt_i/* && REF_PIN_NAME == TXOUTCLK}]]
set gt_rx_clk0 [get_clocks -of_objects [get_pins -filter {REF_PIN_NAME == O} -of_objects [get_cells {gt_i/g_rx_userclk[0].*}]]]
set gt_rx_clk1 [get_clocks -of_objects [get_pins -filter {REF_PIN_NAME == O} -of_objects [get_cells {gt_i/g_rx_userclk[1].*}]]]
set_clock_groups -asynchronous \
    -group [get_clocks -include_generated_clocks clk_100m] \
    -group [get_clocks -include_generated_clocks [list $gt_tx_clk $gt_rx_clk0 $gt_rx_clk1]]
set_clock_groups -asynchronous -group $gt_rx_clk0 -group $gt_rx_clk1
set_max_delay -datapath_only -from $gt_rx_clk0 -to $gt_tx_clk 6.206
set_max_delay -datapath_only -from $gt_rx_clk1 -to $gt_tx_clk 6.206
set_max_delay -datapath_only -from $gt_tx_clk -to $gt_rx_clk0 6.206
set_max_delay -datapath_only -from $gt_tx_clk -to $gt_rx_clk1 6.206

# Gray-coded crossings of the host rings' indices and counters, to and from the host clock (100 MHz
# over JTAG, 250 MHz over PCIe): every bit within one period of the faster clock of the others.
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/host_rx_i/head_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/host_rx_i/head_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/host_rx_i/drops_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/host_rx_i/drops_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/host_rx_i/oversize_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/host_rx_i/oversize_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/host_rx_i/tail_cdc_i/cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/host_rx_i/tail_cdc_i/cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/host_tx_i/head_cdc_i/cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/host_tx_i/head_cdc_i/cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/host_tx_i/tail_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/host_tx_i/tail_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/host_tx_i/bad_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/host_tx_i/bad_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[1].port_i/host_rx_i/head_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[1].port_i/host_rx_i/head_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[1].port_i/host_rx_i/drops_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[1].port_i/host_rx_i/drops_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[1].port_i/host_rx_i/oversize_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[1].port_i/host_rx_i/oversize_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[1].port_i/host_rx_i/tail_cdc_i/cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[1].port_i/host_rx_i/tail_cdc_i/cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[1].port_i/host_tx_i/head_cdc_i/cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[1].port_i/host_tx_i/head_cdc_i/cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[1].port_i/host_tx_i/tail_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[1].port_i/host_tx_i/tail_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[1].port_i/host_tx_i/bad_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[1].port_i/host_tx_i/bad_cdc_i/dst_gray_meta_reg[*]}] 4.0

# The traffic counters' snapshots (cdc_snapshot): hold is still from the request until the
# destination has taken it, at least two synchroniser cycles later, so every bit within one period
# of the faster host clock is safe. The request and acknowledgement cross through ASYNC_REG pairs.
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/stats_cdc_i/hold_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/stats_cdc_i/snap_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[1].port_i/stats_cdc_i/hold_reg[*]}] \
    -to [get_cells {nic_i/g_port[1].port_i/stats_cdc_i/snap_reg[*]}] 4.0

# The receive clock crossing's pointers; their sources come from the synchroniser's fan-in, because
# synthesis may merge a pointer's Gray MSB with its binary MSB.
set_bus_skew -from [all_fanin -startpoints_only -only_cells -flat [get_pins {nic_i/g_port[0].port_i/mac_i/rx_i/cdc_i/wr_sync_reg[0][*]/D}]] \
    -to [get_cells {nic_i/g_port[0].port_i/mac_i/rx_i/cdc_i/wr_sync_reg[0][*]}] 5.0
set_bus_skew -from [all_fanin -startpoints_only -only_cells -flat [get_pins {nic_i/g_port[0].port_i/mac_i/rx_i/cdc_i/rd_sync_reg[0][*]/D}]] \
    -to [get_cells {nic_i/g_port[0].port_i/mac_i/rx_i/cdc_i/rd_sync_reg[0][*]}] 5.0
set_bus_skew -from [all_fanin -startpoints_only -only_cells -flat [get_pins {nic_i/g_port[1].port_i/mac_i/rx_i/cdc_i/wr_sync_reg[0][*]/D}]] \
    -to [get_cells {nic_i/g_port[1].port_i/mac_i/rx_i/cdc_i/wr_sync_reg[0][*]}] 5.0
set_bus_skew -from [all_fanin -startpoints_only -only_cells -flat [get_pins {nic_i/g_port[1].port_i/mac_i/rx_i/cdc_i/rd_sync_reg[0][*]/D}]] \
    -to [get_cells {nic_i/g_port[1].port_i/mac_i/rx_i/cdc_i/rd_sync_reg[0][*]}] 5.0

# Settling time of the receive crossing's first synchroniser flops (see constraints/eth_ll.xdc and
# docs/latency_budget.md): at least 3.0 ns of the period left for settling.
set_max_delay -from [get_cells {nic_i/g_port[0].port_i/mac_i/rx_i/cdc_i/wr_sync_reg[0][*]}] 3.2
set_max_delay -from [get_cells {nic_i/g_port[0].port_i/mac_i/rx_i/cdc_i/rd_sync_reg[0][*]}] 3.2
set_max_delay -from [get_cells {nic_i/g_port[1].port_i/mac_i/rx_i/cdc_i/wr_sync_reg[0][*]}] 3.2
set_max_delay -from [get_cells {nic_i/g_port[1].port_i/mac_i/rx_i/cdc_i/rd_sync_reg[0][*]}] 3.2

# The receive clock crossing's LUTRAM data is read only after its write pointer has crossed; the
# path is bounded to one period above. Its reader is the deframer.
# Its readers are the deframer and, through the start-of-frame pulse, the frame stamp and its queue.
create_waiver -type CDC -id {CDC-1} \
    -from [get_pins -hierarchical -filter {NAME =~ *mac_i/*cdc_i/mem_reg*/CLK}] \
    -to [get_pins -hierarchical -filter {NAME =~ *rx_i/deframe_i/* || NAME =~ *port_i/ts_i/* || NAME =~ *port_i/stamps_i/*}] \
    -description {FIFO data: read after its Gray pointer has crossed; max delay one period}
create_waiver -type CDC -id {CDC-13} \
    -from [get_pins -hierarchical -filter {NAME =~ *mac_i/*cdc_i/mem_reg*/CLK}] \
    -to [get_pins -hierarchical -filter {NAME =~ *port_i/stamps_i/*}] \
    -description {FIFO data: read after its Gray pointer has crossed; max delay one period}

# With SYNC_STAGES = 1 the receive crossing's pointers pass through one synchroniser flop, which
# report_cdc does not recognise; the build signs them off from their settling time (settle.rpt).
# A pointer's Gray MSB may be merged with its binary MSB (rd_ptr_reg / wr_ptr_reg).
create_waiver -type CDC -id {CDC-1} \
    -from [get_pins -hierarchical -filter {NAME =~ *rx_i/cdc_i/*_gray_reg*/C || NAME =~ *rx_i/cdc_i/*_ptr_reg*/C}] \
    -to [get_pins -hierarchical -filter {NAME =~ *rx_i/cdc_i/*_sync_reg*/D}] \
    -description {One-flop pointer synchroniser, signed off from its routed settling time}
create_waiver -type CDC -id {CDC-4} \
    -from [get_pins -hierarchical -filter {NAME =~ *rx_i/cdc_i/*_gray_reg*/C || NAME =~ *rx_i/cdc_i/*_ptr_reg*/C}] \
    -to [get_pins -hierarchical -filter {NAME =~ *rx_i/cdc_i/*_sync_reg*/D}] \
    -description {One-flop pointer synchroniser, signed off from its routed settling time}
