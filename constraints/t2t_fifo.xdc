# The feed port's deframer drives early_valid and sof straight from the receive FIFO. As for
# the deframer itself (nic_core.xdc), the Gray write pointer must cross before the word is used.
# The one-period RX-to-TX max delay still times the data, enables and synchronous resets,
# including the table swap inhibited by an open feed frame. Match the reviewed pins and
# their replicas only. cam_valid enables d_obid, so its data pins must stay unwaived.
set fifo_clocks [get_pins -hierarchical -filter {NAME =~ t2t_i/u_nic/*/mac_i/*cdc_i/mem_reg*/CLK}]
create_waiver -type CDC -id {CDC-1} -from $fifo_clocks \
    -to [get_pins -hierarchical -filter {
        (REF_PIN_NAME == D || REF_PIN_NAME == CE || REF_PIN_NAME == R) &&
        (NAME =~ t2t_i/u_t2t/u_front/frame_ts_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/cur_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/h1_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/h2_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/is_fresh_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/lb_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/rec_idx_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/rec_price_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/rec_quantity_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/rec_side_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/rec_type_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/rec_valid_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/shift_q_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/want_id_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/want_id_reg*/R ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/want_rec_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_front/u_win/want_rec_reg*/R ||
         NAME =~ t2t_i/u_t2t/u_feed_open/closing_reg*/R ||
         NAME =~ t2t_i/u_t2t/u_feed_open/held_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_emit/emit_shadow_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_trigger/d_obid_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_trigger/d_valid_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_tables/FSM_onehot_state_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_tables/u_cam/*/match_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_tables/u_cam/*/ok_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_tables/u_cam/hit_bank_reg*/CE ||
         NAME =~ t2t_i/u_t2t/u_tables/*/live_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_tables/u_tpl_*/pending_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_tables/u_tpl_*/u_cdc/ack_t_reg*/D ||
         NAME =~ t2t_i/u_t2t/u_tables/u_tpl_*/u_cdc/result_hold_reg*/CE)
    }] -description {Early feed and swap logic read FIFO data after the pointer crosses}

# These are a frame-close shift register and field flags in the TX clock. Their synchronous
# reset/enable comes from the same qualified FIFO word. Its fan-out is safe because all
# readers sample in the same clock domain after the pointer has crossed.
set fifo_controls [get_pins -hierarchical -filter {
    NAME =~ t2t_i/u_t2t/u_feed_open/closing_reg*/R ||
    NAME =~ t2t_i/u_t2t/u_front/u_win/rec_has_price_reg*/CE ||
    NAME =~ t2t_i/u_t2t/u_front/u_win/rec_has_quantity_reg*/CE
}]
create_waiver -type CDC -id {CDC-10} -from $fifo_clocks -to $fifo_controls \
    -description {Frame-close reset and field enables use pointer-qualified FIFO data}
create_waiver -type CDC -id {CDC-11} -from $fifo_clocks -to $fifo_controls \
    -description {FIFO data fans out to synchronous controls in the same TX clock}
