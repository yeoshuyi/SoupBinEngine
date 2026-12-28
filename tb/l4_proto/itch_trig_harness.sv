// Test wrapper: the MAC's deframer in front of itch_trig_rx, so that the early window and the
// aligned stream come as eth_rx_ll gives them, for both start lanes. The test drives the class
// flag, which the NIC port takes from line_classify.

`default_nettype none

module itch_trig_harness (
    input wire        clk,
    input wire        rst,
    input wire [63:0] now,
    input wire        lock,
    input wire        in_blk_valid,
    input wire [1:0]  in_header,
    input wire [63:0] in_payload,
    input wire        trig_class_valid,
    input wire        trig_class_hot
);

    logic        trig_sof, trig_early_valid, trig_early_shift, trig_early_last;
    logic [63:0] trig_early_bytes, trig_early_prev, trig_rx_tdata;
    logic [11:0] trig_early_blk;
    logic [2:0]  trig_early_n;
    logic [7:0]  trig_rx_tkeep;
    logic        trig_rx_tvalid, trig_rx_tlast;
    wire         trig_fcs_valid = 1'b0, trig_fcs_bad = 1'b0;

    logic        in_valid, in_first, in_last;
    logic [3:0]  in_mask;
    logic [31:0] in_word;
    logic [5:0]  in_kind;
    logic [7:0]  msg_type, rec_type, rec_side;
    logic [15:0] msg_idx, rec_idx, ip_total_len;
    logic [11:0] msg_id_blk, msg_last_blk, rec_id_blk, rec_last_blk;
    logic        rec_valid, rec_has_quantity, rec_has_price, mold_valid, mold_dup;
    logic [63:0] rec_quantity, mold_seq, mold_ts, pkt_seq, pkt_ts, mold_next;
    logic [31:0] rec_price;

    eth_rx_deframe u_deframe (
        .clk, .rst, .lock, .in_valid(in_blk_valid), .in_header, .in_payload,
        .sof(trig_sof), .bad_block(), .early_valid(trig_early_valid),
        .early_bytes(trig_early_bytes), .early_prev(trig_early_prev), .early_blk(trig_early_blk),
        .early_shift(trig_early_shift), .early_last(trig_early_last), .early_n(trig_early_n),
        .m_axis_tdata(trig_rx_tdata), .m_axis_tkeep(trig_rx_tkeep),
        .m_axis_tvalid(trig_rx_tvalid), .m_axis_tlast(trig_rx_tlast), .m_axis_tuser()
    );

    itch_trig_rx u_rx (.*);

endmodule

`default_nettype wire
