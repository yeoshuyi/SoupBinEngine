// The two-port NIC without the transceivers and the host bridge: both cages' datapaths (nic_port),
// the registers (csr/nic.yaml) and the host's AXI4-Lite address map. top_nic adds the transceivers
// and JTAG-to-AXI; simulation drives the serial data and AXI-Lite directly.
//
// Host address map (128 KB windows, host_clk):
//   0x00000 registers (nic_csr; the block repeats every 1 KB up to 0x10000)
//   0x10000 DRP (bsp_axil_drp): DRP register n at 0x10000 + 4 n, for the top's SYSMONE4 (repeats
//           every 1 KB up to 0x20000)
//   0x20000 + p x 0x80000: port p receive data   (slot s word k at 8 x (256 s + k), read-only)
//   0x40000 + p x 0x80000: port p receive headers (slot s at 16 s, host_pkt_pkg::pkt_hdr_t)
//   0x60000 + p x 0x80000: port p transmit data  (write-only)
//   0x80000 + p x 0x80000: port p transmit headers (write-only)
//   0x120000: the tick-to-trade block (T2T = 1: m_t2t_axil_*; else DECERR)
//   0x140000: port 0's retransmit ring with FLOWS > 0 (read-only, the 32 KB ring repeating;
//             writes DECERR), else DECERR
// A 64-bit data word or 128-bit header is written lane by lane, its top 32-bit lane last
// (axil_ring_port). The match table and preempt_en cross into clk through per-bit synchronisers:
// change table entries while the traffic they match is quiet, or a frame may be routed by a
// half-written entry. Status crosses the other way; the traffic counters cross as snapshots.
// With FLOWS > 0, port 0 is an order port: its flow table (FLOWS flows) takes host commands
// through the flow_* registers, and its transmit stamper stamps the frames of the flows the card
// owns (see nic_port); hot frames name their flow with hot_tx_flow and hot_tx_ctr, and ask to be
// stamped with hot_tx_stamp. Each port reports its hot frames' ends (hot_tx_end,
// hot_tx_poisoned); port 0 reports the flows the card owns and the sessions that end
// (flow_owned, flow_end_*) and the SEQ stamped into its hot frames (hot_tx_seq_valid,
// hot_tx_seq). Each port's trig_* are its receive taps for a trigger (see nic_port). The
// retransmit ring is read across into clk, its RAM's clock (axil_cdc); while clk is stopped a read
// of its window is answered SLVERR, except while the host rings are in reset (status.ring_reset),
// when the driver must not read it.
// Parameters : SYNC_STAGES (receive clock crossing), FLOWS (port 0's flows: 0, or 1..16),
//              T2T (1: the tick-to-trade window is exported as m_t2t_axil_*; 0: it answers DECERR)
// Latency    : see nic_port
// Back-press.: hot_tx_tready per port
// Resources  : two nic_port, nic_csr, eleven AXI-Lite windows, about 4600 synchroniser flip-flops;
//              with FLOWS, axil_cdc and axil_ring_port for the retransmit ring

`default_nettype none

module nic_core
    import line_pkg::*;
    import host_pkt_pkg::*;
#(
    parameter int unsigned SYNC_STAGES = 2,
    parameter int unsigned FLOWS       = 0,
    parameter int unsigned T2T         = 0
) (
    // ------------------------------------------------------------------ line side (clk)
    input  wire                 clk,
    input  wire                 rst,
    input  wire  [1:0]          rx_clk,
    input  wire  [1:0]          rx_rst,
    input  wire  [1:0][63:0]    serdes_rx_data,
    output logic [1:0][63:0]    serdes_tx_data,
    output logic [1:0]          block_lock,

    output logic [1:0][63:0]    hot_rx_tdata,
    output logic [1:0][7:0]     hot_rx_tkeep,
    output logic [1:0]          hot_rx_tvalid,
    output logic [1:0]          hot_rx_tlast,
    output logic [1:0]          hot_rx_tuser,
    output logic [1:0][63:0]    hot_rx_ts,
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
    input  wire  [1:0]          hot_tx_stamp,
    output logic [1:0]          hot_tx_end,
    output logic [1:0]          hot_tx_poisoned,
    output logic                hot_tx_seq_valid,  // port 0's, see nic_port
    output logic [31:0]         hot_tx_seq,
    output logic [15:0]         flow_owned,
    output logic                flow_end_valid,
    output logic [3:0]          flow_end_flow,
    output logic [63:0]         flow_end_ts,

    // each port's receive taps for a trigger (nic_port's trig_*)
    output logic [1:0]          trig_early_valid,
    output logic [1:0][63:0]    trig_early_bytes,
    output logic [1:0][63:0]    trig_early_prev,
    output logic [1:0][11:0]    trig_early_blk,
    output logic [1:0]          trig_early_shift,
    output logic [1:0]          trig_early_last,
    output logic [1:0][2:0]     trig_early_n,
    output logic [1:0][63:0]    trig_rx_tdata,
    output logic [1:0][7:0]     trig_rx_tkeep,
    output logic [1:0]          trig_rx_tvalid,
    output logic [1:0]          trig_rx_tlast,
    output logic [1:0]          trig_fcs_valid,
    output logic [1:0]          trig_fcs_bad,
    output logic [1:0]          trig_sof,
    output logic [1:0]          trig_class_valid,
    output logic [1:0]          trig_class_hot,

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

    // The tick-to-trade window, host_clk (T2T = 1; else idle)
    output logic [16:0]         m_t2t_axil_awaddr,
    output logic                m_t2t_axil_awvalid,
    input  wire                 m_t2t_axil_awready,
    output logic [31:0]         m_t2t_axil_wdata,
    output logic [3:0]          m_t2t_axil_wstrb,
    output logic                m_t2t_axil_wvalid,
    input  wire                 m_t2t_axil_wready,
    input  wire  [1:0]          m_t2t_axil_bresp,
    input  wire                 m_t2t_axil_bvalid,
    output logic                m_t2t_axil_bready,
    output logic [16:0]         m_t2t_axil_araddr,
    output logic                m_t2t_axil_arvalid,
    input  wire                 m_t2t_axil_arready,
    input  wire  [31:0]         m_t2t_axil_rdata,
    input  wire  [1:0]          m_t2t_axil_rresp,
    input  wire                 m_t2t_axil_rvalid,
    output logic                m_t2t_axil_rready,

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
    input  wire                 drp_rdy
);

    localparam int unsigned SLOTS = 64, SLOT_WORDS = 256, ENTRIES = 4;
    localparam int unsigned WINDOWS = 11, WINDOW_W = 17, HALF_W = 16;
    localparam int unsigned T2T_WINDOW = 9, RETX_WINDOW = 10;
    localparam int unsigned RETX_WORDS = flow_pkg::RETX_SLOTS * flow_pkg::RETX_SLOT_WORDS;
    localparam int unsigned RETX_AW = $clog2(RETX_WORDS * 8);  // the ring's bytes

    // ------------------------------------------------------------------ address map
    logic [WINDOWS*WINDOW_W-1:0] w_awaddr, w_araddr;
    logic [WINDOWS-1:0]          w_awvalid, w_awready, w_wvalid, w_wready, w_bvalid, w_bready;
    logic [WINDOWS-1:0]          w_arvalid, w_arready, w_rvalid, w_rready;
    logic [WINDOWS*32-1:0]       w_wdata, w_rdata;
    logic [WINDOWS*4-1:0]        w_wstrb;
    logic [WINDOWS*2-1:0]        w_bresp, w_rresp;

    bsp_axil_demux #(.SLAVES(WINDOWS), .ADDR_W(32), .WINDOW_W(WINDOW_W)) demux_i (
        .clk(host_clk), .rst(host_rst),
        .s_axil_awaddr(s_axil_awaddr), .s_axil_awvalid(s_axil_awvalid),
        .s_axil_awready(s_axil_awready), .s_axil_wdata(s_axil_wdata),
        .s_axil_wstrb(s_axil_wstrb), .s_axil_wvalid(s_axil_wvalid),
        .s_axil_wready(s_axil_wready), .s_axil_bresp(s_axil_bresp),
        .s_axil_bvalid(s_axil_bvalid), .s_axil_bready(s_axil_bready),
        .s_axil_araddr(s_axil_araddr), .s_axil_arvalid(s_axil_arvalid),
        .s_axil_arready(s_axil_arready), .s_axil_rdata(s_axil_rdata),
        .s_axil_rresp(s_axil_rresp), .s_axil_rvalid(s_axil_rvalid),
        .s_axil_rready(s_axil_rready),
        .m_axil_awaddr(w_awaddr), .m_axil_awvalid(w_awvalid), .m_axil_awready(w_awready),
        .m_axil_wdata(w_wdata), .m_axil_wstrb(w_wstrb), .m_axil_wvalid(w_wvalid),
        .m_axil_wready(w_wready), .m_axil_bresp(w_bresp), .m_axil_bvalid(w_bvalid),
        .m_axil_bready(w_bready), .m_axil_araddr(w_araddr), .m_axil_arvalid(w_arvalid),
        .m_axil_arready(w_arready), .m_axil_rdata(w_rdata), .m_axil_rresp(w_rresp),
        .m_axil_rvalid(w_rvalid), .m_axil_rready(w_rready)
    );

    // The register window's halves: the registers, then the DRP.
    logic [2*HALF_W-1:0] r_awaddr, r_araddr;
    logic [1:0]          r_awvalid, r_awready, r_wvalid, r_wready, r_bvalid, r_bready;
    logic [1:0]          r_arvalid, r_arready, r_rvalid, r_rready;
    logic [63:0]         r_wdata, r_rdata;
    logic [7:0]          r_wstrb;
    logic [3:0]          r_bresp, r_rresp;

    bsp_axil_demux #(.SLAVES(2), .ADDR_W(WINDOW_W), .WINDOW_W(HALF_W)) reg_demux_i (
        .clk(host_clk), .rst(host_rst),
        .s_axil_awaddr(w_awaddr[0 +: WINDOW_W]), .s_axil_awvalid(w_awvalid[0]),
        .s_axil_awready(w_awready[0]), .s_axil_wdata(w_wdata[0 +: 32]),
        .s_axil_wstrb(w_wstrb[0 +: 4]), .s_axil_wvalid(w_wvalid[0]), .s_axil_wready(w_wready[0]),
        .s_axil_bresp(w_bresp[0 +: 2]), .s_axil_bvalid(w_bvalid[0]), .s_axil_bready(w_bready[0]),
        .s_axil_araddr(w_araddr[0 +: WINDOW_W]), .s_axil_arvalid(w_arvalid[0]),
        .s_axil_arready(w_arready[0]), .s_axil_rdata(w_rdata[0 +: 32]),
        .s_axil_rresp(w_rresp[0 +: 2]), .s_axil_rvalid(w_rvalid[0]), .s_axil_rready(w_rready[0]),
        .m_axil_awaddr(r_awaddr), .m_axil_awvalid(r_awvalid), .m_axil_awready(r_awready),
        .m_axil_wdata(r_wdata), .m_axil_wstrb(r_wstrb), .m_axil_wvalid(r_wvalid),
        .m_axil_wready(r_wready), .m_axil_bresp(r_bresp), .m_axil_bvalid(r_bvalid),
        .m_axil_bready(r_bready), .m_axil_araddr(r_araddr), .m_axil_arvalid(r_arvalid),
        .m_axil_arready(r_arready), .m_axil_rdata(r_rdata), .m_axil_rresp(r_rresp),
        .m_axil_rvalid(r_rvalid), .m_axil_rready(r_rready)
    );

    // ------------------------------------------------------------------ the windows past the rings
    if (T2T != 0) begin : g_t2t
        assign m_t2t_axil_awaddr     = w_awaddr[T2T_WINDOW*WINDOW_W +: WINDOW_W];
        assign m_t2t_axil_awvalid    = w_awvalid[T2T_WINDOW];
        assign w_awready[T2T_WINDOW] = m_t2t_axil_awready;
        assign m_t2t_axil_wdata      = w_wdata[T2T_WINDOW*32 +: 32];
        assign m_t2t_axil_wstrb      = w_wstrb[T2T_WINDOW*4 +: 4];
        assign m_t2t_axil_wvalid     = w_wvalid[T2T_WINDOW];
        assign w_wready[T2T_WINDOW]  = m_t2t_axil_wready;
        assign w_bresp[T2T_WINDOW*2 +: 2] = m_t2t_axil_bresp;
        assign w_bvalid[T2T_WINDOW]  = m_t2t_axil_bvalid;
        assign m_t2t_axil_bready     = w_bready[T2T_WINDOW];
        assign m_t2t_axil_araddr     = w_araddr[T2T_WINDOW*WINDOW_W +: WINDOW_W];
        assign m_t2t_axil_arvalid    = w_arvalid[T2T_WINDOW];
        assign w_arready[T2T_WINDOW] = m_t2t_axil_arready;
        assign w_rdata[T2T_WINDOW*32 +: 32] = m_t2t_axil_rdata;
        assign w_rresp[T2T_WINDOW*2 +: 2]   = m_t2t_axil_rresp;
        assign w_rvalid[T2T_WINDOW]  = m_t2t_axil_rvalid;
        assign m_t2t_axil_rready     = w_rready[T2T_WINDOW];
    end else begin : g_no_t2t
        assign m_t2t_axil_awaddr  = '0;
        assign m_t2t_axil_awvalid = 1'b0;
        assign m_t2t_axil_wdata   = '0;
        assign m_t2t_axil_wstrb   = '0;
        assign m_t2t_axil_wvalid  = 1'b0;
        assign m_t2t_axil_bready  = 1'b0;
        assign m_t2t_axil_araddr  = '0;
        assign m_t2t_axil_arvalid = 1'b0;
        assign m_t2t_axil_rready  = 1'b0;

        axil_null #(.AW(WINDOW_W)) null_i (
            .clk(host_clk), .rst(host_rst),
            .s_axil_awaddr(w_awaddr[T2T_WINDOW*WINDOW_W +: WINDOW_W]),
            .s_axil_awvalid(w_awvalid[T2T_WINDOW]), .s_axil_awready(w_awready[T2T_WINDOW]),
            .s_axil_wdata(w_wdata[T2T_WINDOW*32 +: 32]), .s_axil_wstrb(w_wstrb[T2T_WINDOW*4 +: 4]),
            .s_axil_wvalid(w_wvalid[T2T_WINDOW]), .s_axil_wready(w_wready[T2T_WINDOW]),
            .s_axil_bresp(w_bresp[T2T_WINDOW*2 +: 2]), .s_axil_bvalid(w_bvalid[T2T_WINDOW]),
            .s_axil_bready(w_bready[T2T_WINDOW]),
            .s_axil_araddr(w_araddr[T2T_WINDOW*WINDOW_W +: WINDOW_W]),
            .s_axil_arvalid(w_arvalid[T2T_WINDOW]), .s_axil_arready(w_arready[T2T_WINDOW]),
            .s_axil_rdata(w_rdata[T2T_WINDOW*32 +: 32]),
            .s_axil_rresp(w_rresp[T2T_WINDOW*2 +: 2]), .s_axil_rvalid(w_rvalid[T2T_WINDOW]),
            .s_axil_rready(w_rready[T2T_WINDOW])
        );

        wire unused_t2t = &{1'b0, m_t2t_axil_awready, m_t2t_axil_wready, m_t2t_axil_bresp,
                            m_t2t_axil_bvalid, m_t2t_axil_arready, m_t2t_axil_rdata,
                            m_t2t_axil_rresp, m_t2t_axil_rvalid, 1'b0};
    end

    // Port 0's retransmit ring (see nic_port), driven by the port and by the window below.
    logic               retx_rd_en;
    logic [RETX_AW-4:0] retx_rd_addr;
    logic [1:0][63:0]   retx_rd_data;
    logic [1:0][31:0]   retx_head, retx_oversize;

    // The ring's window: with flows, reads cross into clk to the ring; a write, and everything
    // without flows, answers DECERR.
    logic        ring_arready, ring_rvalid, null_arready, null_rvalid;
    logic [31:0] ring_rdata, null_rdata;
    logic [1:0]  ring_rresp, null_rresp;

    axil_null #(.AW(WINDOW_W)) retx_null_i (
        .clk(host_clk), .rst(host_rst),
        .s_axil_awaddr(w_awaddr[RETX_WINDOW*WINDOW_W +: WINDOW_W]),
        .s_axil_awvalid(w_awvalid[RETX_WINDOW]), .s_axil_awready(w_awready[RETX_WINDOW]),
        .s_axil_wdata(w_wdata[RETX_WINDOW*32 +: 32]), .s_axil_wstrb(w_wstrb[RETX_WINDOW*4 +: 4]),
        .s_axil_wvalid(w_wvalid[RETX_WINDOW]), .s_axil_wready(w_wready[RETX_WINDOW]),
        .s_axil_bresp(w_bresp[RETX_WINDOW*2 +: 2]), .s_axil_bvalid(w_bvalid[RETX_WINDOW]),
        .s_axil_bready(w_bready[RETX_WINDOW]),
        .s_axil_araddr(w_araddr[RETX_WINDOW*WINDOW_W +: WINDOW_W]),
        .s_axil_arvalid(FLOWS == 0 && w_arvalid[RETX_WINDOW]), .s_axil_arready(null_arready),
        .s_axil_rdata(null_rdata), .s_axil_rresp(null_rresp), .s_axil_rvalid(null_rvalid),
        .s_axil_rready(w_rready[RETX_WINDOW])
    );

    assign w_arready[RETX_WINDOW]        = FLOWS > 0 ? ring_arready : null_arready;
    assign w_rvalid[RETX_WINDOW]         = FLOWS > 0 ? ring_rvalid : null_rvalid;
    assign w_rdata[RETX_WINDOW*32 +: 32] = FLOWS > 0 ? ring_rdata : null_rdata;
    assign w_rresp[RETX_WINDOW*2 +: 2]   = FLOWS > 0 ? ring_rresp : null_rresp;

    if (FLOWS > 0) begin : g_retx
        logic [RETX_AW-1:0] araddr;
        logic [31:0]        rdata;
        logic [1:0]         rresp;
        logic               arvalid, arready, rvalid, rready;

        // The host rings' resets come together on both sides, as the crossing needs.
        axil_cdc #(.AW(RETX_AW)) cdc_i (
            .src_clk(host_clk), .src_rst(host_ring_rst),
            .s_axil_awaddr('0), .s_axil_awvalid(1'b0), .s_axil_awready(), .s_axil_wdata('0),
            .s_axil_wstrb('0), .s_axil_wvalid(1'b0), .s_axil_wready(), .s_axil_bresp(),
            .s_axil_bvalid(), .s_axil_bready(1'b0),
            .s_axil_araddr(w_araddr[RETX_WINDOW*WINDOW_W +: RETX_AW]),
            .s_axil_arvalid(w_arvalid[RETX_WINDOW]), .s_axil_arready(ring_arready),
            .s_axil_rdata(ring_rdata), .s_axil_rresp(ring_rresp), .s_axil_rvalid(ring_rvalid),
            .s_axil_rready(w_rready[RETX_WINDOW]),
            .dst_clk(clk), .dst_rst(line_ring_rst), .dst_hold(1'b0),
            .m_axil_awaddr(), .m_axil_awvalid(), .m_axil_awready(1'b0), .m_axil_wdata(),
            .m_axil_wstrb(), .m_axil_wvalid(), .m_axil_wready(1'b0), .m_axil_bresp('0),
            .m_axil_bvalid(1'b0), .m_axil_bready(),
            .m_axil_araddr(araddr), .m_axil_arvalid(arvalid), .m_axil_arready(arready),
            .m_axil_rdata(rdata), .m_axil_rresp(rresp), .m_axil_rvalid(rvalid),
            .m_axil_rready(rready)
        );

        axil_ring_port #(.W(64), .WORDS(RETX_WORDS), .AW(RETX_AW), .RD_LATENCY(2)) ring_port_i (
            .clk(clk), .rst(line_ring_rst),
            .s_axil_awaddr('0), .s_axil_awvalid(1'b0), .s_axil_awready(), .s_axil_wdata('0),
            .s_axil_wstrb('0), .s_axil_wvalid(1'b0), .s_axil_wready(), .s_axil_bresp(),
            .s_axil_bvalid(), .s_axil_bready(1'b0),
            .s_axil_araddr(araddr), .s_axil_arvalid(arvalid), .s_axil_arready(arready),
            .s_axil_rdata(rdata), .s_axil_rresp(rresp), .s_axil_rvalid(rvalid),
            .s_axil_rready(rready),
            .ram_wr_en(), .ram_wr_addr(), .ram_wr_data(),
            .ram_rd_en(retx_rd_en), .ram_rd_addr(retx_rd_addr), .ram_rd_data(retx_rd_data[0])
        );
    end else begin : g_no_retx
        assign retx_rd_en   = 1'b0;
        assign retx_rd_addr = '0;
        assign ring_arready = 1'b0;
        assign ring_rvalid  = 1'b0;
        assign ring_rdata   = '0;
        assign ring_rresp   = '0;
        wire unused_retx = &{1'b0, retx_rd_data[0], 1'b0};
    end

    // ------------------------------------------------------------------ registers
    logic [1:0][6:0]  rx_head, rx_tail, tx_head, tx_tail;
    logic [1:0][31:0] rx_drops, rx_oversize, tx_bad, preemptions;
    logic [1:0][31:0] rx_frames, rx_fcs_errors, tx_frames, tx_fcs_errors;
    logic [1:0][63:0] rx_bytes, tx_bytes;
    logic [7:0]       m_enable, m_mirror;
    logic [7:0][1:0]  m_sinks;
    logic [7:0][31:0] m_mac_lo, k_mac_lo, m_ip, k_ip;
    logic [7:0][15:0] m_mac_hi, k_mac_hi, m_type, k_type, m_port, k_port;
    // Port 0's flow commands (port 1 has no flows).
    logic             flow_go;
    logic [1:0]       flow_op;
    logic [3:0]       flow_flow, flow_field;
    logic [63:0]      flow_value;
    logic [1:0]       flow_busy, flow_refused;
    logic [1:0][63:0] flow_rd_value;
    logic [1:0][31:0] flow_lost;
    logic [7:0][7:0]  m_proto, k_proto;
    logic             preempt_host;
    logic [1:0]       cdc_overflow_clk, demux_overflow_clk, cdc_overflow_host, demux_overflow_host;
    logic [1:0]       block_lock_host;

    // The host rings' indices reset on both sides together: a host reset also resets the line
    // side's, and a line reset alone (the transceivers) keeps them (see nic_port).
    logic host_ring_rst, line_ring_rst;
    ring_reset_bridge ring_rst_i (
        .host_clk(host_clk), .host_rst(host_rst), .host_ring_rst(host_ring_rst),
        .line_clk(clk), .line_ring_rst(line_ring_rst)
    );

    nic_csr regs_i (
        .clk(host_clk), .rst(host_rst),
        .s_axil_awaddr(r_awaddr[0 +: 10]), .s_axil_awvalid(r_awvalid[0]),
        .s_axil_awready(r_awready[0]), .s_axil_wdata(r_wdata[0 +: 32]),
        .s_axil_wstrb(r_wstrb[0 +: 4]), .s_axil_wvalid(r_wvalid[0]), .s_axil_wready(r_wready[0]),
        .s_axil_bresp(r_bresp[0 +: 2]), .s_axil_bvalid(r_bvalid[0]), .s_axil_bready(r_bready[0]),
        .s_axil_araddr(r_araddr[0 +: 10]), .s_axil_arvalid(r_arvalid[0]),
        .s_axil_arready(r_arready[0]), .s_axil_rdata(r_rdata[0 +: 32]),
        .s_axil_rresp(r_rresp[0 +: 2]), .s_axil_rvalid(r_rvalid[0]), .s_axil_rready(r_rready[0]),
        .scratch(),
        .ctrl_sfp0_loopback(sfp0_loopback), .ctrl_sfp1_loopback(sfp1_loopback),
        .ctrl_tx_polarity(tx_polarity), .ctrl_rx_polarity(rx_polarity),
        .ctrl_preempt_en(preempt_host), .ctrl_gt_reset(gt_reset),
        .status_qpll0_lock(qpll0_lock), .status_tx_done(tx_done), .status_rx_done(rx_done),
        .status_block_lock(block_lock_host), .status_power_good(power_good),
        .status_mod_abs(mod_abs), .status_los(los), .status_tx_fault(tx_fault),
        .status_cdc_overflow(), .status_cdc_overflow_set(cdc_overflow_host),
        .status_demux_overflow(), .status_demux_overflow_set(demux_overflow_host),
        .status_ring_reset(host_ring_rst),
        .rx_head(rx_head), .rx_tail(rx_tail), .rx_drops(rx_drops), .rx_oversize(rx_oversize),
        .tx_head(tx_head), .tx_tail(tx_tail), .tx_bad(tx_bad), .preemptions(preemptions),
        .match_ctrl_enable(m_enable), .match_ctrl_mirror(m_mirror), .match_ctrl_sinks(m_sinks),
        .match_mac_lo(m_mac_lo), .match_mac_hi_mac(m_mac_hi), .match_mac_hi_ethertype(m_type),
        .match_ip(m_ip), .match_l4_ip_proto(m_proto), .match_l4_dst_port(m_port),
        .mask_mac_lo(k_mac_lo), .mask_mac_hi_mac(k_mac_hi), .mask_mac_hi_ethertype(k_type),
        .mask_ip(k_ip), .mask_l4_ip_proto(k_proto), .mask_l4_dst_port(k_port),
        .flow_cmd_op(flow_op), .flow_cmd_flow(flow_flow), .flow_cmd_field(flow_field),
        .flow_value_lo(flow_value[31:0]), .flow_value_hi(flow_value[63:32]),
        .flow_go_go(), .flow_go_wr(flow_go), .flow_status_busy(flow_busy[0]),
        .flow_status_refused(flow_refused[0]), .flow_status_flows(5'(FLOWS)),
        .flow_rd_lo(flow_rd_value[0][31:0]), .flow_rd_hi(flow_rd_value[0][63:32]),
        .flow_lost(flow_lost[0]),
        .retx_head(retx_head[0]), .retx_oversize(retx_oversize[0]),
        .rx_frames(rx_frames), .rx_bytes_lo({rx_bytes[1][31:0], rx_bytes[0][31:0]}),
        .rx_bytes_hi({rx_bytes[1][63:32], rx_bytes[0][63:32]}), .rx_fcs_errors(rx_fcs_errors),
        .tx_frames(tx_frames), .tx_bytes_lo({tx_bytes[1][31:0], tx_bytes[0][31:0]}),
        .tx_bytes_hi({tx_bytes[1][63:32], tx_bytes[0][63:32]}), .tx_fcs_errors(tx_fcs_errors)
    );

    bsp_axil_drp #(.DRP_ADDR_W(8), .ADDR_W(10)) drp_i (
        .clk(host_clk), .rst(host_rst),
        .s_axil_awaddr(r_awaddr[HALF_W +: 10]), .s_axil_awvalid(r_awvalid[1]),
        .s_axil_awready(r_awready[1]), .s_axil_wdata(r_wdata[32 +: 32]),
        .s_axil_wstrb(r_wstrb[4 +: 4]), .s_axil_wvalid(r_wvalid[1]), .s_axil_wready(r_wready[1]),
        .s_axil_bresp(r_bresp[2 +: 2]), .s_axil_bvalid(r_bvalid[1]), .s_axil_bready(r_bready[1]),
        .s_axil_araddr(r_araddr[HALF_W +: 10]), .s_axil_arvalid(r_arvalid[1]),
        .s_axil_arready(r_arready[1]), .s_axil_rdata(r_rdata[32 +: 32]),
        .s_axil_rresp(r_rresp[2 +: 2]), .s_axil_rvalid(r_rvalid[1]), .s_axil_rready(r_rready[1]),
        .drp_en(drp_en), .drp_we(drp_we), .drp_addr(drp_addr), .drp_di(drp_di), .drp_do(drp_do),
        .drp_rdy(drp_rdy)
    );

    // The match table, as the classifier wants it, crossed into clk with preempt_en.
    match_entry_t [7:0] table_host, table_clk;
    logic               preempt_clk;
    for (genvar e = 0; e < 8; e++) begin : g_entry
        assign table_host[e] = '{
            key: '{enable: m_enable[e],
                   value: '{dst_mac: {m_mac_hi[e], m_mac_lo[e]}, ethertype: m_type[e],
                            ip_proto: m_proto[e], dst_ip: m_ip[e], dst_port: m_port[e]},
                   mask: '{dst_mac: {k_mac_hi[e], k_mac_lo[e]}, ethertype: k_type[e],
                           ip_proto: k_proto[e], dst_ip: k_ip[e], dst_port: k_port[e]}},
            sinks: MAX_SINKS'(m_sinks[e]),
            mirror: m_mirror[e]};
    end

    cdc_hold_bus #(.W($bits(table_host) + 1)) settings_cdc_i (
        .dst_clk(clk), .d({table_host, preempt_host}), .q({table_clk, preempt_clk})
    );

    // ------------------------------------------------------------------ time base
    logic [63:0] now;
    ts_counter #(.WIDTH(64)) time_i (
        .clk(clk), .rst(rst), .load(1'b0), .load_value('0), .snap(1'b0), .count(now),
        .snap_value()
    );

    // ------------------------------------------------------------------ ports
    // Only port 0 can have flows; port 1's flow outputs are constant 0.
    logic [1:0][15:0] port_owned;
    logic [1:0]       port_end_valid;
    logic [1:0][3:0]  port_end_flow;
    logic [1:0][63:0] port_end_ts;
    logic [1:0]       port_seq_valid;
    logic [1:0][31:0] port_seq;
    assign hot_tx_seq_valid = port_seq_valid[0];
    assign hot_tx_seq       = port_seq[0];
    assign flow_owned     = port_owned[0];
    assign flow_end_valid = port_end_valid[0];
    assign flow_end_flow  = port_end_flow[0];
    assign flow_end_ts    = port_end_ts[0];

    for (genvar p = 0; p < 2; p++) begin : g_port
        localparam int unsigned RXD = 1 + 4 * p, RXH = 2 + 4 * p, TXD = 3 + 4 * p, TXH = 4 + 4 * p;

        logic          rx_rd_en, rx_hdr_rd_en, tx_wr_en, tx_hdr_wr_en;
        logic [13:0]   rx_rd_addr, tx_wr_addr;
        logic [5:0]    rx_hdr_rd_addr, tx_hdr_wr_addr;
        logic [63:0]   rx_rd_data, tx_wr_data;
        logic [127:0]  rx_hdr_bits, tx_hdr_bits;
        pkt_hdr_t      rx_hdr_rd_data;

        assign rx_hdr_bits = rx_hdr_rd_data;

        nic_port #(
            .PORT(2'(p)), .ENTRIES(ENTRIES), .SLOTS(SLOTS), .SLOT_WORDS(SLOT_WORDS),
            .SYNC_STAGES(SYNC_STAGES), .FLOWS(p == 0 ? FLOWS : 0)
        ) port_i (
            .clk(clk), .rst(rst), .ring_rst(line_ring_rst), .rx_clk(rx_clk[p]), .rx_rst(rx_rst[p]),
            .serdes_rx_data(serdes_rx_data[p]), .serdes_tx_data(serdes_tx_data[p]), .now(now),
            .entries(table_clk[4*p +: 4]), .preempt_en(preempt_clk),
            .hot_rx_tdata(hot_rx_tdata[p]), .hot_rx_tkeep(hot_rx_tkeep[p]),
            .hot_rx_tvalid(hot_rx_tvalid[p]), .hot_rx_tlast(hot_rx_tlast[p]),
            .hot_rx_tuser(hot_rx_tuser[p]), .hot_rx_ts(hot_rx_ts[p]),
            .trig_early_valid(trig_early_valid[p]), .trig_early_bytes(trig_early_bytes[p]),
            .trig_early_prev(trig_early_prev[p]), .trig_early_blk(trig_early_blk[p]),
            .trig_early_shift(trig_early_shift[p]), .trig_early_last(trig_early_last[p]),
            .trig_early_n(trig_early_n[p]), .trig_rx_tdata(trig_rx_tdata[p]),
            .trig_rx_tkeep(trig_rx_tkeep[p]), .trig_rx_tvalid(trig_rx_tvalid[p]),
            .trig_rx_tlast(trig_rx_tlast[p]), .trig_fcs_valid(trig_fcs_valid[p]),
            .trig_fcs_bad(trig_fcs_bad[p]), .trig_sof(trig_sof[p]),
            .trig_class_valid(trig_class_valid[p]), .trig_class_hot(trig_class_hot[p]),
            .hot_tx_tdata(hot_tx_tdata[p]), .hot_tx_tkeep(hot_tx_tkeep[p]),
            .hot_tx_tvalid(hot_tx_tvalid[p]), .hot_tx_tready(hot_tx_tready[p]),
            .hot_tx_tlast(hot_tx_tlast[p]), .hot_tx_tuser(hot_tx_tuser[p]),
            .hot_tx_tstart(hot_tx_tstart[p]), .hot_tx_started(hot_tx_started[p]),
            .hot_tx_flow(hot_tx_flow[p]), .hot_tx_ctr(hot_tx_ctr[p]),
            .hot_tx_stamp(hot_tx_stamp[p]), .hot_tx_end(hot_tx_end[p]),
            .hot_tx_poisoned(hot_tx_poisoned[p]), .hot_tx_seq_valid(port_seq_valid[p]),
            .hot_tx_seq(port_seq[p]), .flow_owned(port_owned[p]),
            .flow_end_valid(port_end_valid[p]), .flow_end_flow(port_end_flow[p]),
            .flow_end_ts(port_end_ts[p]),
            .block_lock(block_lock[p]), .cdc_overflow(cdc_overflow_clk[p]),
            .demux_overflow(demux_overflow_clk[p]),
            .retx_rd_en(p == 0 && retx_rd_en), .retx_rd_addr(retx_rd_addr),
            .retx_rd_data(retx_rd_data[p]),
            .host_clk(host_clk), .host_rst(host_ring_rst), .preemptions(preemptions[p]),
            .rx_frames(rx_frames[p]), .rx_bytes(rx_bytes[p]), .rx_fcs_errors(rx_fcs_errors[p]),
            .tx_frames(tx_frames[p]), .tx_bytes(tx_bytes[p]), .tx_fcs_errors(tx_fcs_errors[p]),
            .rx_rd_en(rx_rd_en), .rx_rd_addr(rx_rd_addr), .rx_rd_data(rx_rd_data),
            .rx_hdr_rd_en(rx_hdr_rd_en), .rx_hdr_rd_addr(rx_hdr_rd_addr),
            .rx_hdr_rd_data(rx_hdr_rd_data), .rx_head(rx_head[p]), .rx_tail(rx_tail[p]),
            .rx_drops(rx_drops[p]), .rx_oversize(rx_oversize[p]),
            .tx_wr_en(tx_wr_en), .tx_wr_addr(tx_wr_addr), .tx_wr_data(tx_wr_data),
            .tx_hdr_wr_en(tx_hdr_wr_en), .tx_hdr_wr_addr(tx_hdr_wr_addr),
            .tx_hdr_wr_data(tx_hdr_bits), .tx_head(tx_head[p]), .tx_tail(tx_tail[p]),
            .tx_bad_frames(tx_bad[p]),
            .flow_go(p == 0 && flow_go), .flow_op(flow_op), .flow_flow(flow_flow),
            .flow_field(flow_field), .flow_value(flow_value), .flow_busy(flow_busy[p]),
            .flow_refused(flow_refused[p]), .flow_rd_value(flow_rd_value[p]),
            .flow_lost(flow_lost[p]),
            .retx_head(retx_head[p]), .retx_oversize(retx_oversize[p])
        );

        // Each ring's RAM through its own window: the receive side is read, the transmit side
        // written; the other direction of each window has no RAM port behind it.
        axil_ring_port #(.W(64), .WORDS(SLOTS * SLOT_WORDS), .AW(WINDOW_W)) rx_data_i (
            .clk(host_clk), .rst(host_rst),
            .s_axil_awaddr(w_awaddr[RXD*WINDOW_W +: WINDOW_W]), .s_axil_awvalid(w_awvalid[RXD]),
            .s_axil_awready(w_awready[RXD]), .s_axil_wdata(w_wdata[RXD*32 +: 32]),
            .s_axil_wstrb(w_wstrb[RXD*4 +: 4]), .s_axil_wvalid(w_wvalid[RXD]),
            .s_axil_wready(w_wready[RXD]), .s_axil_bresp(w_bresp[RXD*2 +: 2]),
            .s_axil_bvalid(w_bvalid[RXD]), .s_axil_bready(w_bready[RXD]),
            .s_axil_araddr(w_araddr[RXD*WINDOW_W +: WINDOW_W]), .s_axil_arvalid(w_arvalid[RXD]),
            .s_axil_arready(w_arready[RXD]), .s_axil_rdata(w_rdata[RXD*32 +: 32]),
            .s_axil_rresp(w_rresp[RXD*2 +: 2]), .s_axil_rvalid(w_rvalid[RXD]),
            .s_axil_rready(w_rready[RXD]),
            .ram_wr_en(), .ram_wr_addr(), .ram_wr_data(),
            .ram_rd_en(rx_rd_en), .ram_rd_addr(rx_rd_addr), .ram_rd_data(rx_rd_data)
        );
        axil_ring_port #(.W(128), .WORDS(SLOTS), .AW(WINDOW_W)) rx_hdr_i (
            .clk(host_clk), .rst(host_rst),
            .s_axil_awaddr(w_awaddr[RXH*WINDOW_W +: WINDOW_W]), .s_axil_awvalid(w_awvalid[RXH]),
            .s_axil_awready(w_awready[RXH]), .s_axil_wdata(w_wdata[RXH*32 +: 32]),
            .s_axil_wstrb(w_wstrb[RXH*4 +: 4]), .s_axil_wvalid(w_wvalid[RXH]),
            .s_axil_wready(w_wready[RXH]), .s_axil_bresp(w_bresp[RXH*2 +: 2]),
            .s_axil_bvalid(w_bvalid[RXH]), .s_axil_bready(w_bready[RXH]),
            .s_axil_araddr(w_araddr[RXH*WINDOW_W +: WINDOW_W]), .s_axil_arvalid(w_arvalid[RXH]),
            .s_axil_arready(w_arready[RXH]), .s_axil_rdata(w_rdata[RXH*32 +: 32]),
            .s_axil_rresp(w_rresp[RXH*2 +: 2]), .s_axil_rvalid(w_rvalid[RXH]),
            .s_axil_rready(w_rready[RXH]),
            .ram_wr_en(), .ram_wr_addr(), .ram_wr_data(),
            .ram_rd_en(rx_hdr_rd_en), .ram_rd_addr(rx_hdr_rd_addr), .ram_rd_data(rx_hdr_bits)
        );
        axil_ring_port #(.W(64), .WORDS(SLOTS * SLOT_WORDS), .AW(WINDOW_W)) tx_data_i (
            .clk(host_clk), .rst(host_rst),
            .s_axil_awaddr(w_awaddr[TXD*WINDOW_W +: WINDOW_W]), .s_axil_awvalid(w_awvalid[TXD]),
            .s_axil_awready(w_awready[TXD]), .s_axil_wdata(w_wdata[TXD*32 +: 32]),
            .s_axil_wstrb(w_wstrb[TXD*4 +: 4]), .s_axil_wvalid(w_wvalid[TXD]),
            .s_axil_wready(w_wready[TXD]), .s_axil_bresp(w_bresp[TXD*2 +: 2]),
            .s_axil_bvalid(w_bvalid[TXD]), .s_axil_bready(w_bready[TXD]),
            .s_axil_araddr(w_araddr[TXD*WINDOW_W +: WINDOW_W]), .s_axil_arvalid(w_arvalid[TXD]),
            .s_axil_arready(w_arready[TXD]), .s_axil_rdata(w_rdata[TXD*32 +: 32]),
            .s_axil_rresp(w_rresp[TXD*2 +: 2]), .s_axil_rvalid(w_rvalid[TXD]),
            .s_axil_rready(w_rready[TXD]),
            .ram_wr_en(tx_wr_en), .ram_wr_addr(tx_wr_addr), .ram_wr_data(tx_wr_data),
            .ram_rd_en(), .ram_rd_addr(), .ram_rd_data('0)
        );
        axil_ring_port #(.W(128), .WORDS(SLOTS), .AW(WINDOW_W)) tx_hdr_i (
            .clk(host_clk), .rst(host_rst),
            .s_axil_awaddr(w_awaddr[TXH*WINDOW_W +: WINDOW_W]), .s_axil_awvalid(w_awvalid[TXH]),
            .s_axil_awready(w_awready[TXH]), .s_axil_wdata(w_wdata[TXH*32 +: 32]),
            .s_axil_wstrb(w_wstrb[TXH*4 +: 4]), .s_axil_wvalid(w_wvalid[TXH]),
            .s_axil_wready(w_wready[TXH]), .s_axil_bresp(w_bresp[TXH*2 +: 2]),
            .s_axil_bvalid(w_bvalid[TXH]), .s_axil_bready(w_bready[TXH]),
            .s_axil_araddr(w_araddr[TXH*WINDOW_W +: WINDOW_W]), .s_axil_arvalid(w_arvalid[TXH]),
            .s_axil_arready(w_arready[TXH]), .s_axil_rdata(w_rdata[TXH*32 +: 32]),
            .s_axil_rresp(w_rresp[TXH*2 +: 2]), .s_axil_rvalid(w_rvalid[TXH]),
            .s_axil_rready(w_rready[TXH]),
            .ram_wr_en(tx_hdr_wr_en), .ram_wr_addr(tx_hdr_wr_addr), .ram_wr_data(tx_hdr_bits),
            .ram_rd_en(), .ram_rd_addr(), .ram_rd_data('0)
        );

        bsp_sync_bit lock_sync_i (.clk(host_clk), .d(block_lock[p]), .q(block_lock_host[p]));
        bsp_sync_bit cdc_sync_i  (.clk(host_clk), .d(cdc_overflow_clk[p]), .q(cdc_overflow_host[p]));
        bsp_sync_bit dmx_sync_i  (.clk(host_clk), .d(demux_overflow_clk[p]),
                                  .q(demux_overflow_host[p]));
    end

    // The registers and the DRP decode 1 KB each and repeat through the rest of their halves.
    wire unused_ok = &{1'b0, r_awaddr[HALF_W-1:10], r_araddr[HALF_W-1:10],
                       r_awaddr[2*HALF_W-1:HALF_W+10], r_araddr[2*HALF_W-1:HALF_W+10], flow_busy[1],
                       flow_refused[1], flow_rd_value[1], flow_lost[1], port_owned[1],
                       retx_rd_data[1], retx_head[1], retx_oversize[1],
                       port_end_valid[1], port_end_flow[1], port_end_ts[1], port_seq_valid[1],
                       port_seq[1], 1'b0};

endmodule

`default_nettype wire
