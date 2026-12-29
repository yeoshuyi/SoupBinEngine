# Window 9 crosses between the XDMA clock and the transmit clock (asynchronous in nic_pcie.xdc).
# axil_cdc holds the command and result until the corresponding toggle has crossed two ASYNC_REG
# stages. Limit each bus's skew to one period of the faster clock, as for the NIC snapshots.
set_bus_skew -from [get_cells {t2t_i/u_cdc/cmd_q_reg[*]}] \
    -to [get_cells {t2t_i/u_cdc/cdc_i/dst_cmd_reg[*]}] 4.0
set_bus_skew -from [get_cells {t2t_i/u_cdc/cdc_i/result_hold_reg[*]}] \
    -to [get_cells {t2t_i/u_cdc/cdc_i/src_result_reg[*]}] 4.0
