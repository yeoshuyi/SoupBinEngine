# Constraints of nic_core with FLOWS > 0, on top of nic_core.xdc: the retransmit ring's counts cross
# to the host clock Gray-coded, every bit within one period of the faster host clock of the others.
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/g_flows.retx_head_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/g_flows.retx_head_cdc_i/dst_gray_meta_reg[*]}] 4.0
set_bus_skew -from [get_cells {nic_i/g_port[0].port_i/g_flows.retx_over_cdc_i/src_gray_reg[*]}] \
    -to [get_cells {nic_i/g_port[0].port_i/g_flows.retx_over_cdc_i/dst_gray_meta_reg[*]}] 4.0
