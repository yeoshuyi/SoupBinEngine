// The trading block's top in the NIC: nic_core with port 0 as the order port, feed_rx on the hot
// receive stream of port FEED_PORT (as in top_feed), and the tick-to-trade block (t2t_top) behind
// the NIC's register window at 0x120000, its 512 bytes repeating through the window. The block
// runs in clk, so the window crosses into it (axil_cdc), held back while the block is busy. Port
// 0's hot input is the block's; port 1's is tied off. The session table's ports and the decode's
// events and records are plain ports in clk, for the testbench. Port FEED_PORT's trigger taps
// (nic_port's trig_*) feed the block's trigger. The window's crossing resets on both sides
// together, on a host reset (ring_reset_bridge), so a line reset alone leaves it in step; the block
// itself resets with rst, as port 0's line side does.
// axil_reset_answer, between the two, answers SLVERR for an access that rst takes from the block
// (it may or may not have taken effect) and holds new ones back while rst lasts, so the host's
// access completes without a host reset. The block's clock (now) is a ts_counter of its own on
// rst, so it counts as nic_core's does and compares with the flow ends' stamps.
// Parameters : SYNC_STAGES, FLOWS (port 0's flows, 1..16), FEED_PORT (0 or 1),
//              S (MoldUDP64 sessions)
// Latency    : receive: nic_port's path to hot_rx, then feed_rx. A host fire: axil_cdc's request,
//              then t2t_top's (axil_reset_answer adds none), then nic_port's transmit path.
//              Feed trigger to beat 0 follows t2t_top, including one cycle for registered go.
// Back-press.: as nic_core; none on the decode
// Resources  : nic_core, feed_rx, t2t_top, axil_cdc, axil_reset_answer, ring_reset_bridge,
//              ts_counter. 74,346 LUTs (74,344 with OOC_IMPL=explore), 54,364 flip-flops,
//              127.5 block RAMs and 1 URAM in both flows
// Timing     : out of context on the XCKU3P at 161.13 MHz. WNS in ns for clk, host_clk,
//              rx_clk[0] and rx_clk[1], respectively:
//              OOC_IMPL=explore   +0.024  +1.637  +2.540  +2.947
//              default OOC flow   +0.137  +1.817  +2.722  +2.729
//              Explore's tightest path runs from the watchdog to the disarm queue enable.
//              The default flow's tightest path runs from the feed parser to the Mold count tap.

`default_nettype none

module top_t2t
    import line_pkg::*;
    import host_pkt_pkg::*;
    import sgx_titan_itch_pkg::*;
#(
    parameter  int unsigned SYNC_STAGES = 2,
    parameter  int unsigned FLOWS       = 16,
    parameter  int unsigned FEED_PORT   = 0,
    parameter  int unsigned S           = 4,
    localparam int unsigned IW          = S > 1 ? $clog2(S) : 1
) (
    // ------------------------------------------------------------------ line side (clk)
    input  wire                 clk,
    input  wire                 rst,
    input  wire  [1:0]          rx_clk,
    input  wire  [1:0]          rx_rst,
    input  wire  [1:0][63:0]    serdes_rx_data,
    output logic [1:0][63:0]    serdes_tx_data,
    output logic [1:0]          block_lock,

    // ------------------------------------------------------------------ host side (host_clk)
    input  wire                 host_clk,
    input  wire                 host_rst,
    input  wire  [31:0]         s_axil_awaddr,
    input  wire                 s_axil_awvalid,
    output logic                s_axil_awready,
    input  wire  [31:0]         s_axil_wdata,
    input  wire  [3:0]          s_axil_wstrb,
    input  wire                 s_axil_wvalid,
    output logic                s_axil_wready,
    output logic [1:0]          s_axil_bresp,
    output logic                s_axil_bvalid,
    input  wire                 s_axil_bready,
    input  wire  [31:0]         s_axil_araddr,
    input  wire                 s_axil_arvalid,
    output logic                s_axil_arready,
    output logic [31:0]         s_axil_rdata,
    output logic [1:0]          s_axil_rresp,
    output logic                s_axil_rvalid,
    input  wire                 s_axil_rready,

    // Transceiver controls and status, host_clk (the top synchronises the status)
    output logic                gt_reset,
    output logic [2:0]          sfp0_loopback,
    output logic [2:0]          sfp1_loopback,
    output logic [1:0]          tx_polarity,
    output logic [1:0]          rx_polarity,
    input  wire                 qpll0_lock,
    input  wire                 tx_done,
    input  wire                 rx_done,
    input  wire  [1:0]          power_good,
    input  wire  [1:0]          mod_abs,
    input  wire  [1:0]          los,
    input  wire  [1:0]          tx_fault,

    // DRP of the top's SYSMONE4 (host_clk is its DCLK)
    output logic                drp_en,
    output logic                drp_we,
    output logic [7:0]          drp_addr,
    output logic [15:0]         drp_di,
    input  wire  [15:0]         drp_do,
    input  wire                 drp_rdy,

    // ------------------------------------------------------------------ feed decode (clk)
    output logic                       ev_valid,
    output mold_rx_pkg::ev_e           ev,
    output logic [IW-1:0]              ev_sess,
    output logic [63:0]                ev_seq,
    output logic [15:0]                ev_count,
    output logic [15:0]                ev_skip,
    output logic [63:0]                ev_gap_first,
    output logic [63:0]                ev_gap_count,
    output logic [1:0]                 m_valid,
    output logic [1:0][7:0]            m_type,
    output logic [1:0][TAP_N-1:0]      m_present,
    output logic [1:0][31:0]           m_order_book_id,
    output logic [1:0][7:0]            m_side,
    output logic [1:0][63:0]           m_quantity,
    output logic [1:0][31:0]           m_price,
    output logic [1:0][31:0]           m_timestamp_ns,
    output logic [1:0][31:0]           m_second,
    output logic [1:0][7:0]            m_printable,
    output logic [1:0]                 m_state,
    output logic [1:0]                 m_missed,
    output logic                       lost,
    output logic                       dropped,
    output logic                       error,
    input  wire                        h_wr,
    input  wire  [IW-1:0]              h_idx,
    input  wire  [79:0]                h_name,
    input  wire  [63:0]                h_expected,
    input  wire                        h_valid,
    input  wire                        h_learn,
    input  wire  [IW-1:0]              h_rd_idx,
    output logic [63:0]                h_rd_expected,
    output logic                       h_rd_valid,
    output logic                       h_rd_learn
);

    localparam int unsigned T2T_AW = 9;  // csr/t2t.yaml's address bits

    if (FEED_PORT > 1 || FLOWS < 1 || FLOWS > 16) begin : g_bad
        $error("top_t2t: FEED_PORT must be 0 or 1 and FLOWS 1..16");
    end

    // ------------------------------------------------------------------ the NIC
    logic [1:0][63:0] hot_rx_tdata, hot_rx_ts;
    logic [1:0][7:0]  hot_rx_tkeep;
    logic [1:0]       hot_rx_tvalid, hot_rx_tlast, hot_rx_tuser;

    // both ports' receive taps for a trigger
    logic [1:0]       trig_early_valid;
    logic [1:0][63:0] trig_early_bytes;
    logic [1:0][63:0] trig_early_prev;
    logic [1:0][11:0] trig_early_blk;
    logic [1:0]       trig_early_shift;
    logic [1:0]       trig_early_last;
    logic [1:0][2:0]  trig_early_n;
    logic [1:0][63:0] trig_rx_tdata;
    logic [1:0][7:0]  trig_rx_tkeep;
    logic [1:0]       trig_rx_tvalid;
    logic [1:0]       trig_rx_tlast;
    logic [1:0]       trig_fcs_valid;
    logic [1:0]       trig_fcs_bad;
    logic [1:0]       trig_sof;
    logic [1:0]       trig_class_valid;
    logic [1:0]       trig_class_hot;

    // the block's order stream, into port 0
    logic [63:0] tx_tdata;
    logic [7:0]  tx_tkeep;
    logic        tx_tvalid, tx_tlast, tx_tuser, tx_tstart, tx_ctr, tx_stamp;
    logic [3:0]  tx_flow;
    logic [1:0]  tx_tready, tx_started, tx_end, tx_poisoned;
    logic        tx_seq_valid;
    logic [31:0] tx_seq;

    logic [15:0] flow_owned;
    logic        flow_end_valid;
    logic [3:0]  flow_end_flow;
    logic [63:0] flow_end_ts;

    // the block's window, host_clk
    logic [16:0] w_awaddr, w_araddr;
    logic        w_awvalid, w_awready, w_wvalid, w_wready, w_bvalid, w_bready;
    logic        w_arvalid, w_arready, w_rvalid, w_rready;
    logic [31:0] w_wdata, w_rdata;
    logic [3:0]  w_wstrb;
    logic [1:0]  w_bresp, w_rresp;

    nic_core #(.SYNC_STAGES(SYNC_STAGES), .FLOWS(FLOWS), .T2T(1)) u_nic (
        .clk, .rst, .rx_clk, .rx_rst, .serdes_rx_data, .serdes_tx_data, .block_lock,
        .hot_tx_tdata({64'd0, tx_tdata}), .hot_tx_tkeep({8'd0, tx_tkeep}),
        .hot_tx_tvalid({1'b0, tx_tvalid}), .hot_tx_tready(tx_tready),
        .hot_tx_tlast({1'b0, tx_tlast}), .hot_tx_tuser({1'b0, tx_tuser}),
        .hot_tx_tstart({1'b0, tx_tstart}), .hot_tx_started(tx_started),
        .hot_tx_flow({4'd0, tx_flow}), .hot_tx_ctr({1'b0, tx_ctr}),
        .hot_tx_stamp({1'b0, tx_stamp}), .hot_tx_end(tx_end), .hot_tx_poisoned(tx_poisoned),
        .hot_tx_seq_valid(tx_seq_valid), .hot_tx_seq(tx_seq), .flow_owned, .flow_end_valid,
        .flow_end_flow, .flow_end_ts,
        .m_t2t_axil_awaddr(w_awaddr), .m_t2t_axil_awvalid(w_awvalid),
        .m_t2t_axil_awready(w_awready), .m_t2t_axil_wdata(w_wdata), .m_t2t_axil_wstrb(w_wstrb),
        .m_t2t_axil_wvalid(w_wvalid), .m_t2t_axil_wready(w_wready), .m_t2t_axil_bresp(w_bresp),
        .m_t2t_axil_bvalid(w_bvalid), .m_t2t_axil_bready(w_bready),
        .m_t2t_axil_araddr(w_araddr), .m_t2t_axil_arvalid(w_arvalid),
        .m_t2t_axil_arready(w_arready), .m_t2t_axil_rdata(w_rdata), .m_t2t_axil_rresp(w_rresp),
        .m_t2t_axil_rvalid(w_rvalid), .m_t2t_axil_rready(w_rready),
        .host_clk, .host_rst, .s_axil_awaddr, .s_axil_awvalid, .s_axil_awready, .s_axil_wdata,
        .s_axil_wstrb, .s_axil_wvalid, .s_axil_wready, .s_axil_bresp, .s_axil_bvalid,
        .s_axil_bready, .s_axil_araddr, .s_axil_arvalid, .s_axil_arready, .s_axil_rdata,
        .s_axil_rresp, .s_axil_rvalid, .s_axil_rready, .gt_reset, .sfp0_loopback, .sfp1_loopback,
        .tx_polarity, .rx_polarity, .qpll0_lock, .tx_done, .rx_done, .power_good, .mod_abs, .los,
        .tx_fault, .drp_en, .drp_we, .drp_addr, .drp_di, .drp_do, .drp_rdy,
        .hot_rx_tdata, .hot_rx_tkeep, .hot_rx_tvalid, .hot_rx_tlast, .hot_rx_tuser, .hot_rx_ts,
        .trig_early_valid, .trig_early_bytes, .trig_early_prev, .trig_early_blk, .trig_early_shift,
        .trig_early_last, .trig_early_n, .trig_rx_tdata, .trig_rx_tkeep, .trig_rx_tvalid,
        .trig_rx_tlast, .trig_fcs_valid, .trig_fcs_bad, .trig_sof, .trig_class_valid,
        .trig_class_hot
    );

    // ------------------------------------------------------------------ the feed decode
    feed_rx #(.S(S)) u_feed (
        .clk, .rst,
        .s_axis_tdata(hot_rx_tdata[FEED_PORT]), .s_axis_tkeep(hot_rx_tkeep[FEED_PORT]),
        .s_axis_tvalid(hot_rx_tvalid[FEED_PORT]), .s_axis_tlast(hot_rx_tlast[FEED_PORT]),
        .s_axis_tuser(hot_rx_tuser[FEED_PORT]),
        .ev_valid, .ev, .ev_sess, .ev_seq, .ev_count, .ev_skip, .ev_gap_first, .ev_gap_count,
        .m_valid, .m_type, .m_present, .m_order_book_id, .m_side, .m_quantity, .m_price,
        .m_timestamp_ns, .m_second, .m_printable, .m_state, .m_missed, .lost, .dropped, .error,
        .h_wr, .h_idx, .h_name, .h_expected, .h_valid, .h_learn,
        .h_rd_idx, .h_rd_expected, .h_rd_valid, .h_rd_learn
    );

    // ------------------------------------------------------------------ the trading block
    logic host_ring_rst, line_ring_rst;
    ring_reset_bridge u_window_rst (
        .host_clk(host_clk), .host_rst(host_rst), .host_ring_rst(host_ring_rst),
        .line_clk(clk), .line_ring_rst(line_ring_rst)
    );

    logic [T2T_AW-1:0] t_awaddr, t_araddr;
    logic              t_awvalid, t_awready, t_wvalid, t_wready, t_bvalid, t_bready;
    logic              t_arvalid, t_arready, t_rvalid, t_rready, t_busy;
    logic [31:0]       t_wdata, t_rdata;
    logic [3:0]        t_wstrb;
    logic [1:0]        t_bresp, t_rresp;

    // the crossing's side of axil_reset_answer
    logic [T2T_AW-1:0] c_awaddr, c_araddr;
    logic              c_awvalid, c_awready, c_wvalid, c_wready, c_bvalid, c_bready;
    logic              c_arvalid, c_arready, c_rvalid, c_rready;
    logic [31:0]       c_wdata, c_rdata;
    logic [3:0]        c_wstrb;
    logic [1:0]        c_bresp, c_rresp;

    axil_cdc #(.AW(T2T_AW)) u_cdc (
        .src_clk(host_clk), .src_rst(host_ring_rst),
        .s_axil_awaddr(w_awaddr[T2T_AW-1:0]), .s_axil_awvalid(w_awvalid),
        .s_axil_awready(w_awready), .s_axil_wdata(w_wdata), .s_axil_wstrb(w_wstrb),
        .s_axil_wvalid(w_wvalid), .s_axil_wready(w_wready), .s_axil_bresp(w_bresp),
        .s_axil_bvalid(w_bvalid), .s_axil_bready(w_bready),
        .s_axil_araddr(w_araddr[T2T_AW-1:0]), .s_axil_arvalid(w_arvalid),
        .s_axil_arready(w_arready), .s_axil_rdata(w_rdata), .s_axil_rresp(w_rresp),
        .s_axil_rvalid(w_rvalid), .s_axil_rready(w_rready),
        .dst_clk(clk), .dst_rst(line_ring_rst), .dst_hold(t_busy || rst),
        .m_axil_awaddr(c_awaddr), .m_axil_awvalid(c_awvalid), .m_axil_awready(c_awready),
        .m_axil_wdata(c_wdata), .m_axil_wstrb(c_wstrb), .m_axil_wvalid(c_wvalid),
        .m_axil_wready(c_wready), .m_axil_bresp(c_bresp), .m_axil_bvalid(c_bvalid),
        .m_axil_bready(c_bready), .m_axil_araddr(c_araddr), .m_axil_arvalid(c_arvalid),
        .m_axil_arready(c_arready), .m_axil_rdata(c_rdata), .m_axil_rresp(c_rresp),
        .m_axil_rvalid(c_rvalid), .m_axil_rready(c_rready)
    );

    axil_reset_answer #(.AW(T2T_AW)) u_answer (
        .clk, .rst(line_ring_rst), .slv_rst(rst),
        .s_axil_awaddr(c_awaddr), .s_axil_awvalid(c_awvalid), .s_axil_awready(c_awready),
        .s_axil_wdata(c_wdata), .s_axil_wstrb(c_wstrb), .s_axil_wvalid(c_wvalid),
        .s_axil_wready(c_wready), .s_axil_bresp(c_bresp), .s_axil_bvalid(c_bvalid),
        .s_axil_bready(c_bready), .s_axil_araddr(c_araddr), .s_axil_arvalid(c_arvalid),
        .s_axil_arready(c_arready), .s_axil_rdata(c_rdata), .s_axil_rresp(c_rresp),
        .s_axil_rvalid(c_rvalid), .s_axil_rready(c_rready),
        .m_axil_awaddr(t_awaddr), .m_axil_awvalid(t_awvalid), .m_axil_awready(t_awready),
        .m_axil_wdata(t_wdata), .m_axil_wstrb(t_wstrb), .m_axil_wvalid(t_wvalid),
        .m_axil_wready(t_wready), .m_axil_bresp(t_bresp), .m_axil_bvalid(t_bvalid),
        .m_axil_bready(t_bready), .m_axil_araddr(t_araddr), .m_axil_arvalid(t_arvalid),
        .m_axil_arready(t_arready), .m_axil_rdata(t_rdata), .m_axil_rresp(t_rresp),
        .m_axil_rvalid(t_rvalid), .m_axil_rready(t_rready)
    );

    // The block's cycle count: it starts and runs with the NIC's, so the session ends the NIC
    // stamps (flow_end_ts) compare with it.
    logic [63:0] now;
    ts_counter #(.WIDTH(64)) u_time (
        .clk, .rst, .load(1'b0), .load_value('0), .snap(1'b0), .count(now), .snap_value()
    );

    t2t_top #(.FEED_PORT(FEED_PORT), .FLOWS(FLOWS)) u_t2t (
        .clk, .rst, .now,
        .s_axil_awaddr(t_awaddr), .s_axil_awvalid(t_awvalid), .s_axil_awready(t_awready),
        .s_axil_wdata(t_wdata), .s_axil_wstrb(t_wstrb), .s_axil_wvalid(t_wvalid),
        .s_axil_wready(t_wready), .s_axil_bresp(t_bresp), .s_axil_bvalid(t_bvalid),
        .s_axil_bready(t_bready), .s_axil_araddr(t_araddr), .s_axil_arvalid(t_arvalid),
        .s_axil_arready(t_arready), .s_axil_rdata(t_rdata), .s_axil_rresp(t_rresp),
        .s_axil_rvalid(t_rvalid), .s_axil_rready(t_rready), .busy(t_busy),
        .trig_early_valid(trig_early_valid[FEED_PORT]),
        .trig_early_bytes(trig_early_bytes[FEED_PORT]),
        .trig_early_prev(trig_early_prev[FEED_PORT]), .trig_early_blk(trig_early_blk[FEED_PORT]),
        .trig_early_shift(trig_early_shift[FEED_PORT]),
        .trig_early_last(trig_early_last[FEED_PORT]), .trig_early_n(trig_early_n[FEED_PORT]),
        .trig_rx_tdata(trig_rx_tdata[FEED_PORT]), .trig_rx_tkeep(trig_rx_tkeep[FEED_PORT]),
        .trig_rx_tvalid(trig_rx_tvalid[FEED_PORT]), .trig_rx_tlast(trig_rx_tlast[FEED_PORT]),
        .trig_fcs_valid(trig_fcs_valid[FEED_PORT]), .trig_fcs_bad(trig_fcs_bad[FEED_PORT]),
        .trig_sof(trig_sof[FEED_PORT]), .trig_class_valid(trig_class_valid[FEED_PORT]),
        .trig_class_hot(trig_class_hot[FEED_PORT]),
        .hot_tx_tdata(tx_tdata), .hot_tx_tkeep(tx_tkeep), .hot_tx_tvalid(tx_tvalid),
        .hot_tx_tready(tx_tready[0]), .hot_tx_tlast(tx_tlast), .hot_tx_tuser(tx_tuser),
        .hot_tx_tstart(tx_tstart), .hot_tx_started(tx_started[0]), .hot_tx_flow(tx_flow),
        .hot_tx_ctr(tx_ctr),
        .hot_tx_stamp(tx_stamp), .tx_seq_valid, .tx_seq, .hot_tx_end(tx_end[0]),
        .hot_tx_poisoned(tx_poisoned[0]), .flow_owned, .flow_end_valid, .flow_end_flow,
        .flow_end_ts, .block_lock
    );

    // the other port's streams and feedback, the timestamps, and the window's upper address bits
    localparam int unsigned OTHER_PORT = 1 - FEED_PORT;
    wire unused_ok = &{1'b0, hot_rx_ts, hot_rx_tdata, hot_rx_tkeep, hot_rx_tvalid, hot_rx_tlast,
                       hot_rx_tuser, tx_tready[1], tx_started[1], tx_end[1], tx_poisoned[1],
                       trig_early_valid[OTHER_PORT], trig_early_bytes[OTHER_PORT],
                       trig_early_prev[OTHER_PORT], trig_early_blk[OTHER_PORT],
                       trig_early_shift[OTHER_PORT], trig_early_last[OTHER_PORT],
                       trig_early_n[OTHER_PORT], trig_rx_tdata[OTHER_PORT],
                       trig_rx_tkeep[OTHER_PORT], trig_rx_tvalid[OTHER_PORT],
                       trig_rx_tlast[OTHER_PORT], trig_fcs_valid[OTHER_PORT],
                       trig_fcs_bad[OTHER_PORT], trig_sof[OTHER_PORT], trig_class_valid[OTHER_PORT],
                       trig_class_hot[OTHER_PORT],
                       w_awaddr[16:T2T_AW], w_araddr[16:T2T_AW], 1'b0};

endmodule

`default_nettype wire
