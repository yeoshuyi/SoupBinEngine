// Test harness: line_mux (3 inputs) in front of the low-latency MAC/PCS, whose receiver gets the
// transmitter's line back (the testbench closes the serial loop), so every frame the mux sends,
// cuts or poisons is judged by what arrives. Each frame's tag is checked as the MAC takes it.

`default_nettype none

module line_mux_on_mac (
    input  wire               clk,
    input  wire               rst,
    input  wire               rx_clk,
    input  wire               rx_rst,
    input  wire  [63:0]       serdes_rx_data,
    output logic [63:0]       serdes_tx_data,
    input  wire               preempt_en,

    input  wire  [2:0][63:0]  s_axis_tdata,
    input  wire  [2:0][7:0]   s_axis_tkeep,
    input  wire  [2:0]        s_axis_tvalid,
    output logic [2:0]        s_axis_tready,
    input  wire  [2:0]        s_axis_tlast,
    input  wire  [2:0]        s_axis_tuser,
    input  wire  [2:0][7:0]   s_axis_ttag,
    input  wire               s0_tstart,
    output logic              s0_started,
    output logic [2:0][31:0]  stall_cycles,
    output logic [31:0]       preemptions,

    output logic              block_lock,
    output logic [63:0]       m_axis_rx_tdata,
    output logic [7:0]        m_axis_rx_tkeep,
    output logic              m_axis_rx_tvalid,
    output logic              m_axis_rx_tlast,
    output logic              m_axis_rx_tuser,
    output logic              fcs_valid,
    output logic              fcs_bad,
    output logic              tx_started,
    output logic              tx_aborted,
    // The mux's output as the MAC takes it, to check the tags.
    output logic              mux_take,
    output logic              mux_last,
    output logic [7:0]        mux_tag
);

    logic [63:0] tx_tdata;
    logic [7:0]  tx_tkeep;
    logic        tx_tvalid, tx_tready, tx_tlast, tx_tuser, tx_tstart;

    logic [7:0] tx_ttag;
    assign mux_take = tx_tvalid && tx_tready;
    assign mux_last = tx_tlast;
    assign mux_tag  = tx_ttag;

    line_mux #(.N(3), .TAG_W(8)) mux_i (
        .clk(clk), .rst(rst), .preempt_en(preempt_en),
        .s_axis_tdata(s_axis_tdata), .s_axis_tkeep(s_axis_tkeep), .s_axis_tvalid(s_axis_tvalid),
        .s_axis_tready(s_axis_tready), .s_axis_tlast(s_axis_tlast), .s_axis_tuser(s_axis_tuser),
        .s_axis_ttag(s_axis_ttag), .s0_tstart(s0_tstart), .s0_started(s0_started),
        .m_axis_tdata(tx_tdata), .m_axis_tkeep(tx_tkeep), .m_axis_tvalid(tx_tvalid),
        .m_axis_tready(tx_tready), .m_axis_tlast(tx_tlast), .m_axis_tuser(tx_tuser),
        .m_axis_ttag(tx_ttag), .m_axis_tstart(tx_tstart), .m_started(tx_started),
        .m_aborted(tx_aborted),
        .stall_cycles(stall_cycles), .preemptions(preemptions)
    );

    eth_mac_pcs_ll mac_i (
        .clk(clk), .rst(rst), .rx_clk(rx_clk), .rx_rst(rx_rst),
        .serdes_rx_data(serdes_rx_data), .serdes_tx_data(serdes_tx_data),
        .block_lock(block_lock), .cdc_overflow(), .sof(), .bad_block(),
        .early_valid(), .early_bytes(), .early_prev(), .early_blk(), .early_shift(),
        .early_last(), .early_n(),
        .m_axis_rx_tdata(m_axis_rx_tdata), .m_axis_rx_tkeep(m_axis_rx_tkeep),
        .m_axis_rx_tvalid(m_axis_rx_tvalid), .m_axis_rx_tlast(m_axis_rx_tlast),
        .m_axis_rx_tuser(m_axis_rx_tuser), .fcs_valid(fcs_valid), .fcs_bad(fcs_bad),
        .s_axis_tx_tdata(tx_tdata), .s_axis_tx_tkeep(tx_tkeep), .s_axis_tx_tvalid(tx_tvalid),
        .s_axis_tx_tready(tx_tready), .s_axis_tx_tlast(tx_tlast), .s_axis_tx_tuser(tx_tuser),
        .s_axis_tx_tstart(tx_tstart), .tx_start_ready(), .tx_started(tx_started),
        .tx_aborted(tx_aborted)
    );

endmodule

`default_nettype wire
