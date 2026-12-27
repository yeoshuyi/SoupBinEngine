// The NIC with the SGX feed decode on one port: nic_core, and feed_rx on the hot receive stream
// of port FEED_PORT, which the match table fills with the feed (and the host ring mirrors as
// set). The other port's hot stream is unused. The session table's ports and the decode's
// events and records are plain ports in clk, for the trigger that follows (and the testbench).
// The hot transmit ports are nic_core's.
// Parameters : SYNC_STAGES, FLOWS (see nic_core), FEED_PORT (0 or 1), S (MoldUDP64 sessions)
// Latency    : nic_port's receive path to hot_rx, then feed_rx
// Back-press.: as nic_core; none on the decode
// Resources  : nic_core, feed_rx

`default_nettype none

module top_feed
    import line_pkg::*;
    import host_pkt_pkg::*;
    import sgx_titan_itch_pkg::*;
#(
    parameter  int unsigned SYNC_STAGES = 2,
    parameter  int unsigned FLOWS       = 0,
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

    input  wire  [1:0][63:0]    hot_tx_tdata,
    input  wire  [1:0][7:0]     hot_tx_tkeep,
    input  wire  [1:0]          hot_tx_tvalid,
    output logic [1:0]          hot_tx_tready,
    input  wire  [1:0]          hot_tx_tlast,
    input  wire  [1:0]          hot_tx_tuser,
    input  wire  [1:0]          hot_tx_tstart,
    output logic [1:0]          hot_tx_started,
    input  wire  [1:0][3:0]     hot_tx_flow,
    input  wire  [1:0]          hot_tx_ctr,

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

    if (FEED_PORT > 1) begin : g_bad_port
        $error("top_feed: FEED_PORT must be 0 or 1");
    end

    logic [1:0][63:0] hot_rx_tdata, hot_rx_ts;
    logic [1:0][7:0]  hot_rx_tkeep;
    logic [1:0]       hot_rx_tvalid, hot_rx_tlast, hot_rx_tuser;

    nic_core #(.SYNC_STAGES(SYNC_STAGES), .FLOWS(FLOWS)) u_nic (
        .clk, .rst, .rx_clk, .rx_rst, .serdes_rx_data, .serdes_tx_data, .block_lock,
        .hot_tx_tdata, .hot_tx_tkeep, .hot_tx_tvalid, .hot_tx_tready, .hot_tx_tlast,
        .hot_tx_tuser, .hot_tx_tstart, .hot_tx_started, .hot_tx_flow, .hot_tx_ctr, .host_clk,
        .hot_tx_seq_valid(), .hot_tx_seq(),
        .hot_tx_stamp('0), .hot_tx_end(), .hot_tx_poisoned(), .flow_owned(), .flow_end_valid(),
        .flow_end_flow(), .flow_end_ts(),
        .trig_early_valid(), .trig_early_bytes(), .trig_early_prev(), .trig_early_blk(),
        .trig_early_shift(), .trig_early_last(), .trig_early_n(), .trig_rx_tdata(),
        .trig_rx_tkeep(), .trig_rx_tvalid(), .trig_rx_tlast(), .trig_fcs_valid(), .trig_fcs_bad(),
        .trig_sof(), .trig_class_valid(), .trig_class_hot(),
        .m_t2t_axil_awaddr(), .m_t2t_axil_awvalid(), .m_t2t_axil_awready(1'b0), .m_t2t_axil_wdata(),
        .m_t2t_axil_wstrb(), .m_t2t_axil_wvalid(), .m_t2t_axil_wready(1'b0), .m_t2t_axil_bresp('0),
        .m_t2t_axil_bvalid(1'b0), .m_t2t_axil_bready(), .m_t2t_axil_araddr(), .m_t2t_axil_arvalid(),
        .m_t2t_axil_arready(1'b0), .m_t2t_axil_rdata('0), .m_t2t_axil_rresp('0),
        .m_t2t_axil_rvalid(1'b0), .m_t2t_axil_rready(),
        .host_rst, .s_axil_awaddr, .s_axil_awvalid, .s_axil_awready, .s_axil_wdata, .s_axil_wstrb,
        .s_axil_wvalid, .s_axil_wready, .s_axil_bresp, .s_axil_bvalid, .s_axil_bready,
        .s_axil_araddr, .s_axil_arvalid, .s_axil_arready, .s_axil_rdata, .s_axil_rresp,
        .s_axil_rvalid, .s_axil_rready, .gt_reset, .sfp0_loopback, .sfp1_loopback, .tx_polarity,
        .rx_polarity, .qpll0_lock, .tx_done, .rx_done, .power_good, .mod_abs, .los, .tx_fault,
        .drp_en, .drp_we, .drp_addr, .drp_di, .drp_do, .drp_rdy,
        .hot_rx_tdata, .hot_rx_tkeep, .hot_rx_tvalid, .hot_rx_tlast, .hot_rx_tuser, .hot_rx_ts
    );

    wire unused_ok = &{1'b0, hot_rx_ts, hot_rx_tdata, hot_rx_tkeep, hot_rx_tvalid, hot_rx_tlast,
                       hot_rx_tuser, 1'b0};  // the other port's stream, and the timestamps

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

endmodule

`default_nettype wire
