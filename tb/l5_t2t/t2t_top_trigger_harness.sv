// Test wrapper: the receive MAC's deframer and FCS check in front of t2t_top's trigger taps, as
// nic_port gives them, so that the early window, the aligned stream and the verdict come as on the
// card. The test drives the blocks and the class flag, which the NIC port takes from
// line_classify, and stands in for the order port.

`default_nettype none

module t2t_top_trigger_harness #(
    parameter int unsigned FEED_PORT = 0,
    parameter int unsigned FLOWS     = 16
) (
    input  wire         clk,
    input  wire         rst,   // the order port's line-side reset
    input  wire  [63:0] now,   // the card's cycle count

    // the register window (csr/t2t.yaml)
    input  wire  [8:0]  s_axil_awaddr,
    input  wire         s_axil_awvalid,
    output logic        s_axil_awready,
    input  wire  [31:0] s_axil_wdata,
    input  wire  [3:0]  s_axil_wstrb,
    input  wire         s_axil_wvalid,
    output logic        s_axil_wready,
    output logic [1:0]  s_axil_bresp,
    output logic        s_axil_bvalid,
    input  wire         s_axil_bready,
    input  wire  [8:0]  s_axil_araddr,
    input  wire         s_axil_arvalid,
    output logic        s_axil_arready,
    output logic [31:0] s_axil_rdata,
    output logic [1:0]  s_axil_rresp,
    output logic        s_axil_rvalid,
    input  wire         s_axil_rready,
    output logic        busy,

    // port FEED_PORT's cage, as blocks into the deframer, and the class of its frames
    input  wire         in_blk_valid,
    input  wire  [1:0]  in_header,
    input  wire  [63:0] in_payload,
    input  wire         trig_class_valid,
    input  wire         trig_class_hot,

    // the order port's hot input (nic_port)
    output logic [63:0] hot_tx_tdata,
    output logic [7:0]  hot_tx_tkeep,
    output logic        hot_tx_tvalid,
    input  wire         hot_tx_tready,
    output logic        hot_tx_tlast,
    output logic        hot_tx_tuser,
    output logic        hot_tx_tstart,
    input  wire         hot_tx_started,
    output logic [3:0]  hot_tx_flow,
    output logic        hot_tx_ctr,
    output logic        hot_tx_stamp,

    // the order port's feedback
    input  wire         tx_seq_valid,
    input  wire  [31:0] tx_seq,
    input  wire         hot_tx_end,
    input  wire         hot_tx_poisoned,

    // the order port's flows and the ports' links
    /* verilator lint_off UNUSEDSIGNAL */  // the flows not built
    input  wire  [15:0] flow_owned,
    /* verilator lint_on UNUSEDSIGNAL */
    input  wire         flow_end_valid,
    input  wire  [3:0]  flow_end_flow,
    input  wire  [63:0] flow_end_ts,
    input  wire  [1:0]  block_lock
);

    logic        trig_sof, trig_early_valid, trig_early_shift, trig_early_last;
    logic [63:0] trig_early_bytes, trig_early_prev, trig_rx_tdata;
    logic [11:0] trig_early_blk;
    logic [2:0]  trig_early_n;
    logic [7:0]  trig_rx_tkeep;
    logic        trig_rx_tvalid, trig_rx_tlast, trig_rx_tuser, trig_fcs_valid, trig_fcs_bad;

    eth_rx_deframe u_deframe (
        .clk, .rst, .lock(1'b1), .in_valid(in_blk_valid), .in_header, .in_payload,
        .sof(trig_sof), .bad_block(), .early_valid(trig_early_valid),
        .early_bytes(trig_early_bytes), .early_prev(trig_early_prev), .early_blk(trig_early_blk),
        .early_shift(trig_early_shift), .early_last(trig_early_last), .early_n(trig_early_n),
        .m_axis_tdata(trig_rx_tdata), .m_axis_tkeep(trig_rx_tkeep),
        .m_axis_tvalid(trig_rx_tvalid), .m_axis_tlast(trig_rx_tlast), .m_axis_tuser(trig_rx_tuser)
    );

    eth_rx_fcs u_fcs (
        .clk, .rst, .s_axis_tdata(trig_rx_tdata), .s_axis_tkeep(trig_rx_tkeep),
        .s_axis_tvalid(trig_rx_tvalid), .s_axis_tlast(trig_rx_tlast),
        .s_axis_tuser(trig_rx_tuser), .fcs_valid(trig_fcs_valid), .fcs_bad(trig_fcs_bad)
    );

    t2t_top #(.FEED_PORT(FEED_PORT), .FLOWS(FLOWS)) u_t2t (.*);

endmodule

`default_nettype wire
