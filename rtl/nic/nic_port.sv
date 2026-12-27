// One SFP cage's NIC datapath: the low-latency MAC/PCS, and between it and the host rings the
// receive classifier and the transmit mux.
//
//   receive : MAC -> eth_rx_strip_fcs -> line_demux -> sink 0: host_pkt_rx (the host ring)
//                                                   -> sink 1: hot_rx_* (market data, for the
//                                                      hot path and the feed copy)
//             MAC -> trig_*: its early window, aligned stream (FCS included), FCS verdict and
//             start, and line_classify's hot/host flag, for a trigger that can't wait for hot_rx
//   transmit: hot_tx_* (input 0, early start) and host_pkt_tx (input 1) -> line_mux
//             [-> flow_stamper, with FLOWS > 0] -> MAC
// With FLOWS > 0 the port is an order port: a flow table of FLOWS TCP flows, which the host sets up
// and hands over through flow_* (flow_host), and a stamper between the mux and the MAC. Each
// frame is tagged at its source: a host frame from its ring header (stamp, ctr, flow), a hot frame
// with hot_tx_stamp, hot_tx_ctr and hot_tx_flow, held for the whole frame. A hot frame without
// hot_tx_stamp is already stamped and passes untouched; with it, the stamper treats it as a host
// frame asking to be stamped. A flow number must be below FLOWS: an already stamped frame is not
// checked against its flow's 4-tuple, so any other number would advance some other flow.
// Feedback on the port's own hot frames, tracked or not: hot_tx_end pulses when the MAC has taken
// a hot frame's last beat, with hot_tx_poisoned if that beat had tuser (the frame goes out bad,
// poisoned by its source or by the stamper). A frame the MAC aborted because its source left a gap,
// against line_mux's contract, is not flagged. With FLOWS > 0 hot_tx_seq_valid pulses with
// hot_tx_seq for each hot frame the stamper stamps (hot_tx_stamp, on a flow the card owns): the
// SEQ written into it, at its first beat, so before its hot_tx_end. Host frames never pulse it: the
// mux's tag says which input a frame came from. With FLOWS = 0 both stay 0.
// With FLOWS > 0 a flow_watch looks for the end of a card-owned session on the stripped receive
// stream: flow_end_valid, flow_end_flow and flow_end_ts (the frame's start time). flow_owned marks
// the flows the card owns. With FLOWS = 0 these four stay 0.
// With FLOWS > 0 a retx_ring behind the stamper keeps the committed frames of the card's flows:
// retx_head and retx_oversize (Gray-coded into host_clk) and its read port (retx_rd_*, in clk, the
// data 2 cycles after retx_rd_en). With FLOWS = 0 all three stay 0.
// Every received frame is stamped with the time its start block arrived (line_ts on the MAC's
// receive stream, marked by the MAC's sof), and the stamp travels with the frame through the FCS
// strip (a small queue: the strip keeps frames one to one and in order) and the classifier to the
// host ring's header. The match table and preempt_en are settings in clk (cross them in first).
// Resets: rst resets the line side (the MAC and the frame state); the host rings' indices reset
// only with ring_rst and host_rst, which come together from ring_reset_bridge, so a reset of the
// line side alone keeps the rings.
// The traffic counters (port_stats: frames, bytes and bad frames each way, on the stripped receive
// stream and the MAC's transmit input) and preemptions reach the host as snapshots (cdc_snapshot).
// Parameters : PORT (port number in the ring headers), ENTRIES (match table), SLOTS and SLOT_WORDS
//              (each host ring), SYNC_STAGES (receive clock crossing), FLOWS (0, or 1..16)
// Latency    : not on the hot path except hot_tx (one register stage, see line_mux);
//              hot_tx_end and hot_tx_poisoned 1 cycle after the last-beat handshake at the MAC's
//              transmit input; hot_tx_seq_valid and hot_tx_seq 1 cycle after the first-beat
//              handshake there; flow_end_valid 3 cycles after the frame's last beat leaves the FCS
//              strip (see flow_watch); flow_owned 0 from the flow table. The trig_* taps: early_*
//              and sof as eth_rx_ll's, rx_* 1 cycle after the early block (lane 0), the verdict
//              from eth_rx_fcs, class_valid 1 cycle after the rx beat holding byte 37
// Back-press.: hot_tx_tready; none on receive
// Resources  : the MAC/PCS, line_classify, line_demux, line_mux, two host rings, port_stats and
//              its crossing; with FLOWS, flow_table, flow_host, flow_stamper, flow_watch and
//              retx_ring

`default_nettype none

module nic_port
    import line_pkg::*;
    import host_pkt_pkg::*;
#(
    parameter logic [1:0]  PORT        = 2'd0,
    parameter int unsigned ENTRIES     = 4,
    parameter int unsigned SLOTS       = 64,
    parameter int unsigned SLOT_WORDS  = 256,
    parameter int unsigned SYNC_STAGES = 2,
    parameter int unsigned FLOWS       = 0,
    localparam int unsigned IW         = $clog2(SLOTS),
    localparam int unsigned AW         = IW + $clog2(SLOT_WORDS),
    localparam int unsigned RAW        = $clog2(flow_pkg::RETX_SLOTS * flow_pkg::RETX_SLOT_WORDS)
) (
    // ------------------------------------------------------------------ line side (clk)
    input  wire                        clk,
    input  wire                        rst,
    input  wire                        ring_rst,
    input  wire                        rx_clk,
    input  wire                        rx_rst,
    input  wire  [63:0]                serdes_rx_data,
    output logic [63:0]                serdes_tx_data,
    input  wire  [63:0]                now,

    input  match_entry_t [ENTRIES-1:0] entries,
    input  wire                        preempt_en,

    // receive taps for a trigger (clk), none of them delayed to the rings
    output logic                       trig_early_valid,
    output logic [63:0]                trig_early_bytes,
    output logic [63:0]                trig_early_prev,
    output logic [11:0]                trig_early_blk,
    output logic                       trig_early_shift,
    output logic                       trig_early_last,
    output logic [2:0]                 trig_early_n,
    output logic [63:0]                trig_rx_tdata,
    output logic [7:0]                 trig_rx_tkeep,
    output logic                       trig_rx_tvalid,
    output logic                       trig_rx_tlast,
    output logic                       trig_fcs_valid,
    output logic                       trig_fcs_bad,
    output logic                       trig_sof,
    output logic                       trig_class_valid,
    output logic                       trig_class_hot,

    output logic [63:0]                hot_rx_tdata,
    output logic [7:0]                 hot_rx_tkeep,
    output logic                       hot_rx_tvalid,
    output logic                       hot_rx_tlast,
    output logic                       hot_rx_tuser,
    output logic [63:0]                hot_rx_ts,

    input  wire  [63:0]                hot_tx_tdata,
    input  wire  [7:0]                 hot_tx_tkeep,
    input  wire                        hot_tx_tvalid,
    output logic                       hot_tx_tready,
    input  wire                        hot_tx_tlast,
    input  wire                        hot_tx_tuser,
    input  wire                        hot_tx_tstart,
    output logic                       hot_tx_started,
    input  wire  [3:0]                 hot_tx_flow,
    input  wire                        hot_tx_ctr,
    input  wire                        hot_tx_stamp,
    output logic                       hot_tx_end,
    output logic                       hot_tx_poisoned,
    output logic                       hot_tx_seq_valid,
    output logic [31:0]                hot_tx_seq,

    output logic [15:0]                flow_owned,
    output logic                       flow_end_valid,
    output logic [3:0]                 flow_end_flow,
    output logic [63:0]                flow_end_ts,

    output logic                       block_lock,
    output logic                       cdc_overflow,
    output logic                       demux_overflow,

    input  wire                        retx_rd_en,
    input  wire  [RAW-1:0]             retx_rd_addr,
    output logic [63:0]                retx_rd_data,

    // ------------------------------------------------------------------ host side (host_clk)
    input  wire                        host_clk,
    input  wire                        host_rst,
    output logic [31:0]                preemptions,
    output logic [31:0]                rx_frames,
    output logic [63:0]                rx_bytes,
    output logic [31:0]                rx_fcs_errors,
    output logic [31:0]                tx_frames,
    output logic [63:0]                tx_bytes,
    output logic [31:0]                tx_fcs_errors,
    input  wire                        rx_rd_en,
    input  wire  [AW-1:0]              rx_rd_addr,
    output logic [63:0]                rx_rd_data,
    input  wire                        rx_hdr_rd_en,
    input  wire  [IW-1:0]              rx_hdr_rd_addr,
    output pkt_hdr_t                   rx_hdr_rd_data,
    output logic [IW:0]                rx_head,
    input  wire  [IW:0]                rx_tail,
    output logic [31:0]                rx_drops,
    output logic [31:0]                rx_oversize,
    input  wire                        tx_wr_en,
    input  wire  [AW-1:0]              tx_wr_addr,
    input  wire  [63:0]                tx_wr_data,
    input  wire                        tx_hdr_wr_en,
    input  wire  [IW-1:0]              tx_hdr_wr_addr,
    input  pkt_hdr_t                   tx_hdr_wr_data,
    input  wire  [IW:0]                tx_head,
    output logic [IW:0]                tx_tail,
    output logic [31:0]                tx_bad_frames,
    input  wire                        flow_go,
    input  wire  [1:0]                 flow_op,
    input  wire  [3:0]                 flow_flow,
    input  wire  [3:0]                 flow_field,
    input  wire  [63:0]                flow_value,
    output logic                       flow_busy,
    output logic                       flow_refused,
    output logic [63:0]                flow_rd_value,
    output logic [31:0]                flow_lost,
    output logic [31:0]                retx_head,
    output logic [31:0]                retx_oversize
);

    // ------------------------------------------------------------------ MAC/PCS
    logic [63:0] mac_rx_tdata, tx_tdata;
    logic [7:0]  mac_rx_tkeep, tx_tkeep;
    logic        mac_rx_tvalid, mac_rx_tlast, mac_rx_tuser, fcs_valid, fcs_bad, sof;
    logic        tx_tvalid, tx_tready, tx_tlast, tx_tuser, tx_tstart, tx_started, tx_aborted;

    eth_mac_pcs_ll #(.SYNC_STAGES(SYNC_STAGES)) mac_i (
        .clk(clk), .rst(rst), .rx_clk(rx_clk), .rx_rst(rx_rst),
        .serdes_rx_data(serdes_rx_data), .serdes_tx_data(serdes_tx_data),
        .block_lock(block_lock), .cdc_overflow(cdc_overflow), .sof(sof), .bad_block(),
        .early_valid(trig_early_valid), .early_bytes(trig_early_bytes),
        .early_prev(trig_early_prev), .early_blk(trig_early_blk),
        .early_shift(trig_early_shift), .early_last(trig_early_last), .early_n(trig_early_n),
        .m_axis_rx_tdata(mac_rx_tdata), .m_axis_rx_tkeep(mac_rx_tkeep),
        .m_axis_rx_tvalid(mac_rx_tvalid), .m_axis_rx_tlast(mac_rx_tlast),
        .m_axis_rx_tuser(mac_rx_tuser), .fcs_valid(fcs_valid), .fcs_bad(fcs_bad),
        .s_axis_tx_tdata(tx_tdata), .s_axis_tx_tkeep(tx_tkeep), .s_axis_tx_tvalid(tx_tvalid),
        .s_axis_tx_tready(tx_tready), .s_axis_tx_tlast(tx_tlast), .s_axis_tx_tuser(tx_tuser),
        .s_axis_tx_tstart(tx_tstart), .tx_start_ready(), .tx_started(tx_started),
        .tx_aborted(tx_aborted)
    );

    // ------------------------------------------------------------------ receive
    // Stamp each frame at its start block, and carry the stamp to the frame's first stripped beat.
    logic        mac_first;
    logic [63:0] mac_ts;

    line_ts #(.TS_W(64), .USE_MARK(1'b1)) ts_i (
        .clk(clk), .rst(rst), .now(now), .mark(sof), .tvalid(mac_rx_tvalid), .tready(1'b1),
        .tlast(mac_rx_tlast), .first(mac_first), .ts_sof(mac_ts)
    );

    // ------------------------------------------------------------------ trigger taps
    assign trig_rx_tdata  = mac_rx_tdata;
    assign trig_rx_tkeep  = mac_rx_tkeep;
    assign trig_rx_tvalid = mac_rx_tvalid;
    assign trig_rx_tlast  = mac_rx_tlast;
    assign trig_fcs_valid = fcs_valid;
    assign trig_fcs_bad   = fcs_bad;
    assign trig_sof       = sof;

    // The hot/host flag straight from the aligned stream: line_demux below decides the same from
    // the same table, but only after the FCS strip.
    line_classify #(.ENTRIES(ENTRIES), .SINKS(2), .HOST_SINK(0), .HOT_SINK(1)) trig_class_i (
        .clk(clk), .rst(rst), .entries(entries),
        .tdata(mac_rx_tdata), .tkeep(mac_rx_tkeep), .tvalid(mac_rx_tvalid), .tlast(mac_rx_tlast),
        .class_valid(trig_class_valid), .class_hot(trig_class_hot), .class_route(), .class_entry()
    );

    logic [63:0] rx_tdata;
    logic [7:0]  rx_tkeep;
    logic        rx_tvalid, rx_tlast, rx_tuser, rx_in_frame;
    logic [63:0] rx_ts;
    logic        ts_empty, ts_full, ts_overflow;

    eth_rx_strip_fcs strip_i (
        .clk(clk), .rst(rst),
        .s_axis_tdata(mac_rx_tdata), .s_axis_tkeep(mac_rx_tkeep), .s_axis_tvalid(mac_rx_tvalid),
        .s_axis_tlast(mac_rx_tlast), .s_axis_tuser(mac_rx_tuser), .fcs_valid(fcs_valid),
        .fcs_bad(fcs_bad),
        .m_axis_tdata(rx_tdata), .m_axis_tkeep(rx_tkeep), .m_axis_tvalid(rx_tvalid),
        .m_axis_tlast(rx_tlast), .m_axis_tuser(rx_tuser)
    );

    wire rx_first = rx_tvalid && !rx_in_frame;

    fifo_sync #(.WIDTH(64), .DEPTH(4)) stamps_i (
        .clk(clk), .rst(rst), .wr_en(mac_rx_tvalid && mac_first), .wr_data(mac_ts),
        .full(ts_full), .overflow(ts_overflow), .rd_en(rx_first), .rd_data(rx_ts),
        .empty(ts_empty), .count()
    );

    always_ff @(posedge clk) begin
        if (rx_tvalid) rx_in_frame <= !rx_tlast;
        if (rst) rx_in_frame <= 1'b0;
    end

    logic [63:0] cls_tdata;
    logic [7:0]  cls_tkeep;
    logic [1:0]  cls_tvalid;
    logic        cls_tlast, cls_tuser, cls_overflow;
    logic [63:0] cls_ts;

    line_demux #(.ENTRIES(ENTRIES), .SINKS(2), .HOST_SINK(0), .META_W(64)) demux_i (
        .clk(clk), .rst(rst), .entries(entries),
        .s_axis_tdata(rx_tdata), .s_axis_tkeep(rx_tkeep), .s_axis_tvalid(rx_tvalid),
        .s_axis_tlast(rx_tlast), .s_axis_tuser(rx_tuser), .s_meta(rx_ts),
        .m_axis_tdata(cls_tdata), .m_axis_tkeep(cls_tkeep), .m_axis_tvalid(cls_tvalid),
        .m_axis_tlast(cls_tlast), .m_axis_tuser(cls_tuser), .m_class(), .m_meta(cls_ts),
        .overflow(cls_overflow)
    );

    // Sticky and registered: the flag crosses to the host through a synchroniser, which a one-cycle
    // pulse could slip past and which must see no logic in front of it.
    logic stamps_lost;
    always_ff @(posedge clk) begin
        if (ts_overflow) stamps_lost <= 1'b1;
        demux_overflow <= cls_overflow || stamps_lost;
        if (rst) begin
            stamps_lost    <= 1'b0;
            demux_overflow <= 1'b0;
        end
    end
    assign hot_rx_tdata   = cls_tdata;
    assign hot_rx_tkeep   = cls_tkeep;
    assign hot_rx_tvalid  = cls_tvalid[1];
    assign hot_rx_tlast   = cls_tlast;
    assign hot_rx_tuser   = cls_tuser;
    assign hot_rx_ts      = cls_ts;

    host_pkt_rx #(.SLOTS(SLOTS), .SLOT_WORDS(SLOT_WORDS)) host_rx_i (
        .clk(clk), .rst(ring_rst), .frame_rst(rst), .port(PORT), .ts_sof(cls_ts),
        .s_axis_tdata(cls_tdata), .s_axis_tkeep(cls_tkeep), .s_axis_tvalid(cls_tvalid[0]),
        .s_axis_tlast(cls_tlast), .s_axis_tuser(cls_tuser),
        .host_clk(host_clk), .host_rst(host_rst),
        .host_rd_en(rx_rd_en), .host_rd_addr(rx_rd_addr), .host_rd_data(rx_rd_data),
        .host_hdr_rd_en(rx_hdr_rd_en), .host_hdr_rd_addr(rx_hdr_rd_addr),
        .host_hdr_rd_data(rx_hdr_rd_data), .host_head(rx_head), .host_tail(rx_tail),
        .host_drops(rx_drops), .host_oversize(rx_oversize)
    );

    // ------------------------------------------------------------------ transmit
    logic [63:0] host_tx_tdata;
    logic [7:0]  host_tx_tkeep;
    logic        host_tx_tvalid, host_tx_tready, host_tx_tlast, host_tx_tuser;
    logic        host_tx_stamp, host_tx_ctr;
    logic [3:0]  host_tx_flow;

    host_pkt_tx #(.SLOTS(SLOTS), .SLOT_WORDS(SLOT_WORDS)) host_tx_i (
        .host_clk(host_clk), .host_rst(host_rst),
        .host_wr_en(tx_wr_en), .host_wr_addr(tx_wr_addr), .host_wr_data(tx_wr_data),
        .host_hdr_wr_en(tx_hdr_wr_en), .host_hdr_wr_addr(tx_hdr_wr_addr),
        .host_hdr_wr_data(tx_hdr_wr_data), .host_head(tx_head), .host_tail(tx_tail),
        .host_bad_frames(tx_bad_frames),
        .clk(clk), .rst(ring_rst), .frame_rst(rst),
        .m_axis_tdata(host_tx_tdata), .m_axis_tkeep(host_tx_tkeep),
        .m_axis_tvalid(host_tx_tvalid), .m_axis_tready(host_tx_tready),
        .m_axis_tlast(host_tx_tlast), .m_axis_tuser(host_tx_tuser),
        .m_stamp(host_tx_stamp), .m_ctr(host_tx_ctr), .m_flow(host_tx_flow)
    );

    logic [1:0] mux_tready;
    // A frame's tag: from the hot input, already stamped, stamp, ctr, flow.
    logic [63:0] mux_tdata;
    logic [7:0]  mux_tkeep;
    logic        mux_tvalid, mux_tready_out, mux_tlast, mux_tuser, mux_tstart;
    logic [7:0]  mux_tag;
    logic        tx_from0;  // the frame at the MAC's transmit input came from the hot input
    logic [31:0] line_preemptions;

    line_mux #(.N(2), .TAG_W(8)) mux_i (
        .clk(clk), .rst(rst), .preempt_en(preempt_en),
        .s_axis_tdata({host_tx_tdata, hot_tx_tdata}), .s_axis_tkeep({host_tx_tkeep, hot_tx_tkeep}),
        .s_axis_tvalid({host_tx_tvalid, hot_tx_tvalid}), .s_axis_tready(mux_tready),
        .s_axis_tlast({host_tx_tlast, hot_tx_tlast}), .s_axis_tuser({host_tx_tuser, hot_tx_tuser}),
        .s_axis_ttag({{1'b0, 1'b0, host_tx_stamp, host_tx_ctr, host_tx_flow},
                      {1'b1, !hot_tx_stamp, hot_tx_stamp, hot_tx_ctr, hot_tx_flow}}),
        .s0_tstart(hot_tx_tstart), .s0_started(hot_tx_started),
        .m_axis_tdata(mux_tdata), .m_axis_tkeep(mux_tkeep), .m_axis_tvalid(mux_tvalid),
        .m_axis_tready(mux_tready_out), .m_axis_tlast(mux_tlast), .m_axis_tuser(mux_tuser),
        .m_axis_ttag(mux_tag), .m_axis_tstart(mux_tstart), .m_started(tx_started),
        .m_aborted(tx_aborted),
        .stall_cycles(), .preemptions(line_preemptions)
    );

    assign hot_tx_tready  = mux_tready[0];
    assign host_tx_tready = mux_tready[1];

    // ------------------------------------------------------------------ order flows
    if (FLOWS > 0) begin : g_flows
        localparam int unsigned FW = FLOWS > 1 ? $clog2(FLOWS) : 1;
        logic              wr, refused, own_req, own_fpga, lk_hit;
        logic [FW-1:0]     wr_flow, own_flow, rd_flow, lk_flow, st_flow, begin_flow, end_flow;
        flow_pkg::field_t  wr_field;
        logic [63:0]       wr_value;
        logic [FLOWS-1:0]  own_pending;
        flow_pkg::flow_t   rd, st;
        logic [127:0]      st_ctr;
        logic              frm_begin, frm_end, commit, ctr_used;
        logic [15:0]       seq_adv;
        logic [FLOWS-1:0]  owned;
        flow_pkg::flow_key_t [FLOWS-1:0] keys;
        logic [FW-1:0]     end_session_flow;

        flow_host #(.N(FLOWS)) host_i (
            .host_clk(host_clk), .host_rst(host_rst), .host_go(flow_go), .host_op(flow_op),
            .host_flow(flow_flow), .host_field(flow_field), .host_value(flow_value),
            .host_busy(flow_busy), .host_refused(flow_refused), .host_rd_value(flow_rd_value),
            .host_lost(flow_lost), .clk(clk), .rst(ring_rst),
            .tbl_wr(wr), .tbl_wr_flow(wr_flow), .tbl_wr_field(wr_field), .tbl_wr_value(wr_value),
            .tbl_refused(refused), .tbl_own_req(own_req), .tbl_own_flow(own_flow),
            .tbl_own_fpga(own_fpga), .tbl_own_pending(own_pending), .tbl_rd_flow(rd_flow),
            .tbl_rd(rd)
        );

        // The table keeps its flows through a reset of the line side alone, like the rings; that
        // reset abandons the stamper's frame in progress, and the table's mark of it (frm_rst).
        flow_table #(.N(FLOWS)) table_i (
            .clk(clk), .rst(ring_rst),
            .host_wr(wr), .host_wr_flow(wr_flow), .host_wr_field(wr_field),
            .host_wr_value(wr_value), .host_refused(refused), .own_req(own_req),
            .own_flow(own_flow), .own_fpga(own_fpga), .own_pending(own_pending),
            .rd_flow(rd_flow), .rd(rd), .lk_key('0), .lk_hit(lk_hit), .lk_flow(lk_flow),
            .st_flow(st_flow), .st(st), .st_ctr(st_ctr), .owned(owned), .keys(keys),
            .frm_begin(frm_begin), .frm_begin_flow(begin_flow), .frm_end(frm_end),
            .frm_end_flow(end_flow), .frm_commit(commit), .frm_seq_adv(seq_adv),
            .frm_ctr_used(ctr_used), .frm_rst(rst)
        );

        flow_stamper #(.N(FLOWS)) stamper_i (
            .clk(clk), .rst(rst),
            .s_axis_tdata(mux_tdata), .s_axis_tkeep(mux_tkeep), .s_axis_tvalid(mux_tvalid),
            .s_axis_tready(mux_tready_out), .s_axis_tlast(mux_tlast), .s_axis_tuser(mux_tuser),
            .s_axis_tstart(mux_tstart), .s_hot(mux_tag[6]), .s_stamp(mux_tag[5]),
            .s_ctr(mux_tag[4]), .s_flow(FW'(mux_tag[3:0])), .s_from0(mux_tag[7]),
            .m_axis_tdata(tx_tdata), .m_axis_tkeep(tx_tkeep), .m_axis_tvalid(tx_tvalid),
            .m_axis_tready(tx_tready), .m_axis_tlast(tx_tlast), .m_axis_tuser(tx_tuser),
            .m_axis_tstart(tx_tstart), .m_hot(tx_from0), .m_aborted(tx_aborted),
            .m_seq_valid(hot_tx_seq_valid), .m_seq(hot_tx_seq),
            .st_flow(st_flow), .st(st), .st_ctr(st_ctr),
            .frm_begin(frm_begin), .frm_begin_flow(begin_flow), .frm_end(frm_end),
            .frm_end_flow(end_flow), .frm_commit(commit), .frm_seq_adv(seq_adv),
            .frm_ctr_used(ctr_used)
        );

        flow_watch #(.N(FLOWS)) watch_i (
            .clk(clk), .rst(rst),
            .s_axis_tdata(rx_tdata), .s_axis_tkeep(rx_tkeep), .s_axis_tvalid(rx_tvalid),
            .s_axis_tlast(rx_tlast), .s_axis_ts(rx_ts), .keys(keys), .owned(owned),
            .end_valid(flow_end_valid), .end_flow(end_session_flow), .end_ts(flow_end_ts)
        );
        assign flow_end_flow = 4'(end_session_flow);
        assign flow_owned    = 16'(owned);

        // Its counts keep through a reset of the line side alone, like the table's flows.
        logic [31:0] head, oversize;

        retx_ring ring_i (
            .clk(clk), .rst(rst), .ring_rst(ring_rst),
            .s_tdata(tx_tdata), .s_tkeep(tx_tkeep), .s_tvalid(tx_tvalid), .s_tready(tx_tready),
            .s_tlast(tx_tlast), .from0(tx_from0), .frm_end(frm_end), .frm_commit(commit),
            .frm_seq_adv(seq_adv), .frm_flow(4'(end_flow)), .head(head), .oversize(oversize),
            .rd_en(retx_rd_en), .rd_addr(retx_rd_addr), .rd_data(retx_rd_data)
        );

        // Both count by one at most per cycle.
        bsp_cdc_gray_count #(.WIDTH(32)) retx_head_cdc_i (
            .src_clk(clk), .src_count(head), .dst_clk(host_clk), .dst_count(retx_head)
        );
        bsp_cdc_gray_count #(.WIDTH(32)) retx_over_cdc_i (
            .src_clk(clk), .src_count(oversize), .dst_clk(host_clk), .dst_count(retx_oversize)
        );

        wire unused_flows = &{1'b0, lk_hit, lk_flow, 1'b0};
    end else begin : g_no_flows
        assign tx_tdata       = mux_tdata;
        assign tx_tkeep       = mux_tkeep;
        assign tx_tvalid      = mux_tvalid;
        assign mux_tready_out = tx_tready;
        assign tx_tlast       = mux_tlast;
        assign tx_tuser       = mux_tuser;
        assign tx_tstart      = mux_tstart;
        assign flow_busy      = 1'b0;
        assign flow_refused   = 1'b0;
        assign flow_rd_value  = '0;
        assign flow_lost      = '0;
        assign tx_from0       = mux_tag[7];
        assign hot_tx_seq_valid = 1'b0;
        assign hot_tx_seq       = '0;
        assign flow_owned     = '0;
        assign flow_end_valid = 1'b0;
        assign flow_end_flow  = '0;
        assign flow_end_ts    = '0;
        assign retx_rd_data   = '0;
        assign retx_head      = '0;
        assign retx_oversize  = '0;
        wire unused_flows = &{1'b0, mux_tag[6:0], flow_go, flow_op, flow_flow, flow_field,
                              flow_value, retx_rd_en, retx_rd_addr, 1'b0};
    end

    // Registered here, so the feedback adds only a flip-flop's load to the transmit nets.
    wire tx_hot_end = tx_tvalid && tx_tready && tx_tlast && tx_from0;
    always_ff @(posedge clk) begin
        hot_tx_end      <= tx_hot_end;
        hot_tx_poisoned <= tx_hot_end && tx_tuser;
        if (rst) begin
            hot_tx_end      <= 1'b0;
            hot_tx_poisoned <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ counters
    // Counted in clk, and carried to the host as whole snapshots (the byte counts step by up to 8
    // a cycle, too fast for a Gray crossing). They keep counting through a line reset, like the
    // rings' indices.
    logic [31:0] l_rx_frames, l_rx_fcs_errors, l_tx_frames, l_tx_fcs_errors;
    logic [63:0] l_rx_bytes, l_tx_bytes;

    port_stats stats_i (
        .clk(clk), .rst(ring_rst), .frame_rst(rst),
        .rx_tkeep(rx_tkeep), .rx_tvalid(rx_tvalid), .rx_tlast(rx_tlast), .rx_tuser(rx_tuser),
        .tx_tkeep(tx_tkeep), .tx_tvalid(tx_tvalid), .tx_tready(tx_tready), .tx_tlast(tx_tlast),
        .tx_tuser(tx_tuser), .tx_aborted(tx_aborted),
        .rx_frames(l_rx_frames), .rx_bytes(l_rx_bytes), .rx_fcs_errors(l_rx_fcs_errors),
        .tx_frames(l_tx_frames), .tx_bytes(l_tx_bytes), .tx_fcs_errors(l_tx_fcs_errors)
    );

    cdc_snapshot #(.W(5 * 32 + 2 * 64)) stats_cdc_i (
        .src_clk(clk),
        .d({line_preemptions, l_rx_frames, l_rx_bytes, l_rx_fcs_errors, l_tx_frames, l_tx_bytes,
            l_tx_fcs_errors}),
        .dst_clk(host_clk),
        .q({preemptions, rx_frames, rx_bytes, rx_fcs_errors, tx_frames, tx_bytes, tx_fcs_errors})
    );

    wire unused_ok = &{1'b0, ts_full, ts_empty, 1'b0};

endmodule

`default_nettype wire
