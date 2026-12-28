// The tick-to-trade block (docs/t2t.md): its registers, tables, risk controls, feed trigger, host
// fire, order stream and event log. A feed message that hits the CAM (itch_trig_rx on the feed
// port's trig_* taps, t2t_trigger) and a host fire (fire.entry) both go through the risk gates and
// BUSY and, if they pass, out of hot_tx as the flow's header row and the entry's template, for the
// order port's stamper. The one order in flight is t2t_inflight's, which also gives the poison
// level of a trigger's order. The card model is sw/hal/mock_t2t.py. Wiring only, apart from two
// decodes of the AXI-Lite handshakes that the register block has no strobe for (a tbl_rdata read
// and a write of risk_status), the decode of the emitter's last beat, the CAM's take and the
// choice between the two requesters' signals.
//
// Everything is in clk, block_lock, the NIC's feedback and the feed port's taps included. The
// AXI-Lite slave takes one access at a time (axil_cdc), and busy holds the next one back while the
// table port works: wire it to axil_cdc's dst_hold. A swap waits for the feed frame the trigger is
// working on (t2t_feed_open) and the host fire handoff. An order keeps its bank across a swap.
//
// The order port (nic_port): hot_tx_tstart is held until the MAC reports the frame's start
// (hot_tx_started). tx_seq_valid is a pulse with the SEQ the stamper put into the card's
// frame, no later than the frame's end; hot_tx_end is a pulse when the MAC takes a card frame's
// last beat, hot_tx_poisoned with it if the frame was poisoned. An order in flight waits for that
// pulse with no timeout, so rst must be the same line-side reset as the order port's: a reset that
// abandons a frame there then clears the wait here. The tables keep their contents through rst.
//
// Parameters : FEED_PORT (the port the trigger listens to, 0 or 1), FLOWS (flows built, 1..16)
// Latency    : a host fire: hot_tx beat 0 and tstart are valid 3 cycles after the later of a fire
//              write's AW and W handshakes (2 to the fire decision). A trigger: in the fire
//              cycle, which is, for speculative mode, 2 after the early view's block with the
//              Order Book ID's last byte, and for confirmed, 3 after the block with the last rule
//              byte, subject to head availability and deferral (itch_trig_win, t2t_trigger).
//              Then one beat a cycle while hot_tx_tready is high; a commit or
//              poison lands in the hot_tx_end cycle
// Back-press.: hot_tx_tready; busy for the host
// Resources  : 33,313 LUTs, 29,084 FFs and 13.5 block RAM tiles (16 flows, default and
//              Explore OOC). ExtraTimingOpt uses 33,436 LUTs and 29,082 FFs.
// Timing     : Vivado 2025.1, XCKU3P-1, 161.13 MHz. Default and Explore OOC WNS +0.346 ns
//              from itch_trig_win's saved block number to the CAM match register. The aligned
//              data to cur enable takes 9 levels (+0.715 ns, default). ExtraTimingOpt gives
//              +0.050 ns from the saved message position to the CAM match register.

`default_nettype none

module t2t_top #(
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

    // port FEED_PORT's trigger taps (nic_port's trig_*)
    input  wire         trig_early_valid,
    input  wire  [63:0] trig_early_bytes,
    input  wire  [63:0] trig_early_prev,
    input  wire  [11:0] trig_early_blk,
    input  wire         trig_early_shift,
    input  wire         trig_early_last,
    input  wire  [2:0]  trig_early_n,
    input  wire  [63:0] trig_rx_tdata,
    input  wire  [7:0]  trig_rx_tkeep,
    input  wire         trig_rx_tvalid,
    input  wire         trig_rx_tlast,
    input  wire         trig_fcs_valid,
    input  wire         trig_fcs_bad,
    input  wire         trig_sof,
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

    localparam int unsigned CAM_ENTRIES = 64;
    localparam int unsigned TPL_SLOTS   = 64;
    localparam int unsigned LOG_RECORDS = 128;  // geometry.log_records
    localparam int unsigned FW  = FLOWS > 1 ? $clog2(FLOWS) : 1;
    localparam int unsigned SW  = $clog2(TPL_SLOTS);
    localparam int unsigned LW  = $clog2(LOG_RECORDS);
    localparam int unsigned TAW = $clog2(32 * TPL_SLOTS);
    // register offsets, in words
    localparam logic [6:0] TBL_RDATA_WORD   = 7'(9'h020 >> 2);
    localparam logic [6:0] RISK_STATUS_WORD = 7'(9'h0e0 >> 2);

    if (FEED_PORT > 1 || FLOWS < 1 || FLOWS > 16) begin : g_bad
        $error("t2t_top: FEED_PORT must be 0 or 1 and FLOWS 1..16");
    end

    // ------------------------------------------------------------------ the register block
    logic               ctrl_arm_all;
    logic [7:0]         ctrl_deadline_margin;
    logic [15:0]        flow_mode_confirmed;
    logic [63:0]        mold_next;
    logic               bank_swap, bank_wr, bank_active;
    logic [7:0]         tbl_addr_word;
    logic [9:0]         tbl_addr_row;
    logic [2:0]         tbl_addr_table;
    logic               tbl_addr_autoinc, tbl_addr_from_active, tbl_addr_wr;
    logic [31:0]        tbl_wdata, tbl_rdata;
    logic               tbl_wdata_wr;
    logic [7:0]         credit_cmd_entry, credit_cmd_value, credit_sel, credit;
    logic               credit_cmd_add, credit_cmd_wr;
    logic [8:0]         log_head, log_tail;
    logic [7:0]         tbl_cursor_word;
    logic [9:0]         tbl_cursor_row;
    logic [2:0]         tbl_cursor_table;
    logic               tbl_cursor_autoinc, tbl_cursor_from_active, range_error_set;
    logic               kill_set, kill_clear, kill_killed, kill_wr;
    logic [15:0]        kill_key;
    logic               hb_kick, hb_expired, hb_wr, hb_timeout_wr;
    logic [31:0]        hb_timeout, bucket_period, poison_period;
    logic [7:0]         limits_bucket_burst, limits_poison_burst, limits_max_outstanding;
    logic [1:0]         limits_disarm_ports;
    logic               poison_clear, poison_limited;
    logic [3:0]         outstanding_cmd_flow;
    logic [7:0]         outstanding_cmd_done;
    logic               outstanding_cmd_wr;
    logic [5:0]         fire_entry;
    logic               fire_wr;
    logic [15:0][7:0]   bucket_level, outstanding_count;
    logic [31:0][31:0]  count;

    t2t_csr #(
        .GEOMETRY_CAM_ENTRIES(8'(CAM_ENTRIES)), .GEOMETRY_TPL_SLOTS(8'(TPL_SLOTS)),
        .GEOMETRY_FLOWS(5'(FLOWS)), .FEED_PORT(1'(FEED_PORT))
    ) u_csr (
        .clk, .rst,
        .s_axil_awaddr, .s_axil_awvalid, .s_axil_awready, .s_axil_wdata, .s_axil_wstrb,
        .s_axil_wvalid, .s_axil_wready, .s_axil_bresp, .s_axil_bvalid, .s_axil_bready,
        .s_axil_araddr, .s_axil_arvalid, .s_axil_arready, .s_axil_rdata, .s_axil_rresp,
        .s_axil_rvalid, .s_axil_rready,
        .ctrl_arm_all, .ctrl_deadline_margin, .flow_mode_confirmed,
        .bank_swap, .bank_active, .bank_wr,
        .tbl_addr_word, .tbl_addr_row, .tbl_addr_table, .tbl_addr_autoinc,
        .tbl_addr_from_active, .tbl_addr_wr, .tbl_wdata, .tbl_wdata_wr, .tbl_rdata,
        .credit_cmd_entry, .credit_cmd_value, .credit_cmd_add, .credit_cmd_wr, .credit_sel,
        .credit, .log_head, .log_tail,
        .mold_next_lo(mold_next[31:0]), .mold_next_hi(mold_next[63:32]),
        .tbl_cursor_word, .tbl_cursor_row, .tbl_cursor_table, .tbl_cursor_autoinc,
        .tbl_cursor_from_active, .tbl_status_range_error(),
        .tbl_status_range_error_set(range_error_set),
        .kill_set, .kill_clear, .kill_key, .kill_killed, .kill_wr,
        .hb_kick, .hb_expired, .hb_wr, .hb_timeout, .hb_timeout_wr, .bucket_period,
        .limits_bucket_burst, .limits_poison_burst, .limits_max_outstanding,
        .limits_disarm_ports, .poison_period, .risk_status_poison_limited(),
        // a level, not an edge: a flag that a rise kept set through the host's clear shows again
        .risk_status_poison_limited_set(poison_limited && !poison_clear),
        .outstanding_cmd_flow, .outstanding_cmd_done, .outstanding_cmd_wr,
        .fire_entry, .fire_wr, .bucket_level, .outstanding(outstanding_count), .count
    );

    // ------------------------------------------------------------------ the handshake decodes
    wire tbl_rdata_rd = s_axil_arvalid && s_axil_arready && s_axil_araddr[8:2] == TBL_RDATA_WORD;

    // Pairs AW with W as csr_axil does, so poison_clear falls in the cycle the register block
    // takes the write.
    logic aw_held, w_held, aw_risk, w_one;
    wire  wr = aw_held && w_held;

    always_ff @(posedge clk) begin
        if (wr) begin
            aw_held <= 1'b0;
            w_held  <= 1'b0;
        end
        if (s_axil_awvalid && s_axil_awready) begin
            aw_held <= 1'b1;
            aw_risk <= s_axil_awaddr[8:2] == RISK_STATUS_WORD;
        end
        if (s_axil_wvalid && s_axil_wready) begin
            w_held <= 1'b1;
            w_one  <= s_axil_wdata[0] && s_axil_wstrb[0];
        end
        if (rst) begin
            aw_held <= 1'b0;
            w_held  <= 1'b0;
        end
    end

    assign poison_clear = wr && aw_risk && w_one;

    // ------------------------------------------------------------------ the feed's messages
    logic        in_valid, in_first, in_last;
    logic [3:0]  in_mask;
    logic [31:0] in_word;
    logic [5:0]  in_kind;
    logic [7:0]  msg_type, msg_rec_type, rec_side;
    logic [15:0] msg_idx, rec_idx, ip_total_len;
    logic        msg_fields, msg_has_quantity, msg_has_price;
    logic [63:0] rec_quantity;
    logic [31:0] rec_price;
    logic        mold_valid, mold_dup;
    logic [63:0] mold_seq, mold_ts, pkt_seq, pkt_ts;

    itch_trig_rx u_front (
        .clk, .rst, .now, .trig_early_valid, .trig_early_bytes, .trig_early_prev, .trig_early_blk,
        .trig_early_shift, .trig_early_last, .trig_early_n, .trig_rx_tdata, .trig_rx_tkeep,
        .trig_rx_tvalid, .trig_rx_tlast, .trig_fcs_valid, .trig_fcs_bad, .trig_sof,
        .trig_class_valid, .trig_class_hot, .in_valid, .in_first, .in_last, .in_mask, .in_word,
        .in_kind, .msg_type, .msg_idx, .msg_id_blk(), .msg_last_blk(), .rec_valid(msg_fields),
        .rec_type(msg_rec_type), .rec_idx, .rec_side, .rec_quantity, .rec_price,
        .rec_has_quantity(msg_has_quantity), .rec_has_price(msg_has_price), .rec_id_blk(),
        .rec_last_blk(), .mold_valid, .mold_dup, .mold_seq, .mold_ts, .pkt_seq, .pkt_ts,
        .ip_total_len, .mold_next
    );

    logic feed_open;

    t2t_feed_open u_feed_open (
        .clk, .rst, .early_valid(trig_early_valid), .early_blk(trig_early_blk),
        .rx_tvalid(trig_rx_tvalid), .rx_tlast(trig_rx_tlast), .open(feed_open)
    );

    // ------------------------------------------------------------------ tables
    logic [CAM_ENTRIES-1:0]      live_valid;
    logic [CAM_ENTRIES-1:0][3:0] live_flow;
    logic [CAM_ENTRIES-1:0][5:0] live_slot;
    logic [FLOWS-1:0][31:0]      hdr_len;
    logic [FLOWS-1:0]            hdr_ok;
    logic [FW-1:0]               hdr_sel;
    logic [5:0][63:0]            hdr_head;
    logic                        tpl_rd_en;
    logic [TAW-1:0]              tpl_rd_addr;
    logic [63:0]                 tpl_rd_data;
    logic                        log_rd_en;
    logic [LW-1:0]               log_rd_row;
    logic [3:0]                  log_rd_word;
    logic [31:0]                 log_rd_data;
    logic                        swap_ok, swap_now, emit_shadow;
    logic [CAM_ENTRIES-1:0]      take, match;
    logic [5:0]                  hit_idx;
    logic [3:0]                  hit_flow;
    logic [5:0]                  hit_slot;
    logic [7:0][31:0]            rule_row;
    logic [CAM_ENTRIES-1:0][6:0] rule_masks;

    // an entry takes the message if its rule takes the type; every entry an Order Book State
    always_comb begin
        for (int i = 0; i < CAM_ENTRIES; i++) begin
            take[i] = in_kind[5] || (rule_masks[i][4:0] & in_kind[4:0]) != '0;
        end
    end

    t2t_tables #(
        .N(CAM_ENTRIES), .SLOTS(TPL_SLOTS), .F(FLOWS), .LOG_RECORDS(LOG_RECORDS)
    ) u_tables (
        .clk, .rst,
        .tbl_addr_word, .tbl_addr_row, .tbl_addr_table, .tbl_addr_autoinc,
        .tbl_addr_from_active, .tbl_addr_wr, .tbl_wdata, .tbl_wdata_wr, .tbl_rdata_rd, .tbl_rdata,
        .tbl_cursor_word, .tbl_cursor_row, .tbl_cursor_table, .tbl_cursor_autoinc,
        .tbl_cursor_from_active, .range_error_set, .bank_swap, .bank_wr, .active(bank_active),
        .busy, .swap_ok, .swap_now, .emit_shadow,
        .in_valid, .in_first, .in_last, .in_mask, .in_word, .take, .match, .hit(), .hit_idx,
        .hit_flow, .hit_slot, .live_valid, .live_flow, .live_slot, .rule_row, .rule_masks,
        .tpl_rd_en, .tpl_rd_addr, .tpl_rd_data,
        .hdr_len, .hdr_ok, .hdr_sel, .hdr_head,
        .log_rd_en, .log_rd_row, .log_rd_word, .log_rd_data
    );

    // ------------------------------------------------------------------ risk
    logic                        allow;
    logic [4:0]                  reason;
    logic                        bucket_take, stop, commit, poison;
    logic [3:0]                  bucket_flow, stop_flow, end_flow;
    logic [4:0]                  stop_reason, end_reason;
    logic [5:0]                  stop_entry, end_entry, end_order_end;
    logic [63:0]                 end_sof;
    logic [CAM_ENTRIES-1:0][7:0] credits;
    logic                        rec_valid;
    logic [7:0]                  rec_reason, rec_entry, rec_type;
    logic [3:0]                  rec_flow;
    logic [31:0]                 rec_obid, count_up;
    logic [63:0]                 rec_seq, rec_ts;
    logic [CAM_ENTRIES-1:0][4:0] reasons;
    logic                        state_valid;
    logic [31:0]                 state_obid;
    logic [63:0]                 state_seq;
    logic                        fire_take, fire_stop, trig_take, trig_go, trig_stop;
    logic [3:0]                  fire_take_flow;
    logic [4:0]                  fire_stop_reason, trig_stop_reason;

    t2t_risk #(.N(CAM_ENTRIES), .F(FLOWS)) u_risk (
        .clk, .rst, .now,
        .ctrl_arm_all, .credit_cmd_wr, .credit_cmd_entry, .credit_cmd_value, .credit_cmd_add,
        .credit_sel, .credit, .kill_wr, .kill_set, .kill_clear, .kill_key, .kill_killed,
        .hb_wr, .hb_kick, .hb_timeout_wr, .hb_timeout, .hb_expired, .bucket_period,
        .limits_bucket_burst, .limits_poison_burst, .limits_max_outstanding, .limits_disarm_ports,
        .poison_period, .poison_clear, .poison_limited, .outstanding_cmd_wr,
        .outstanding_cmd_flow, .outstanding_cmd_done, .bucket_level, .outstanding_count,
        .cam_valid(live_valid), .cam_flow(live_flow), .header_ok(hdr_ok),
        .flow_owned(flow_owned[FLOWS-1:0]), .block_lock, .flow_end_valid, .flow_end_flow,
        .flow_end_ts, .mold_valid, .mold_dup, .mold_seq, .mold_ts, .state_valid,
        .state_book(match), .state_type(8'h4F), .state_obid, .state_seq, .state_ts(pkt_ts),
        .sel(fire_entry), .allow, .reason, .fire(bucket_take), .fire_flow(bucket_flow), .stop,
        .stop_reason, .commit, .commit_entry(end_entry), .commit_flow(end_flow), .poison,
        .credits, .reasons,
        .rec_valid, .rec_reason, .rec_entry, .rec_flow, .rec_type, .rec_obid, .rec_seq, .rec_ts,
        .rec_lost(), .count_up
    );

    // ------------------------------------------------------------------ fire and send
    // the entry's live CAM row and its flow's header row; a flow not built has none
    logic [15:0][31:0] flow_len;
    logic [15:0]       flow_header_ok;

    always_comb begin
        flow_len       = '0;
        flow_header_ok = '0;
        for (int f = 0; f < FLOWS; f++) begin
            flow_len[f]       = hdr_len[f];
            flow_header_ok[f] = hdr_ok[f];
        end
    end

    wire [3:0] cam_flow = live_flow[fire_entry];

    logic          fire_go, swap_hold;
    logic          host_fire, inflight_busy, tx_poison, end_feed;
    logic [5:0]    order_end;
    logic [FW-1:0] fire_go_flow;
    logic [SW-1:0] fire_go_slot;
    logic [7:0]    fire_go_len;

    // the trigger's order, or its stop
    logic          decide, rules_fail;
    logic [5:0]    trig_entry, trig_slot, trig_line;
    logic [3:0]    trig_flow, trig_go_flow;
    logic [7:0]    trig_len;
    logic [63:0]   trig_sof_at;

    logic          trec_valid, trec_confirmed, ord_confirmed;
    logic [5:0]    trec_entry;
    logic [3:0]    trec_flow;
    logic [7:0]    trec_credit, trec_type, ord_type;
    logic [31:0]   trec_obid, trec_price, ord_obid, ord_price;
    logic [63:0]   trec_seq, trec_sof, trec_quantity, ord_seq, ord_quantity;
    logic [13:0]   trec_fire, trec_verdict, ord_fire, ord_verdict;
    logic [14:0]   trec_order_end, ord_order_end;

    t2t_trigger #(.N(CAM_ENTRIES), .F(FLOWS)) u_trigger (
        .clk, .rst, .now, .cam_valid(in_valid), .cam_kind(in_kind), .cam_word(in_word), .msg_type,
        .msg_idx, .rec_valid(msg_fields), .rec_type(msg_rec_type), .rec_idx, .rec_side,
        .rec_quantity, .rec_price, .rec_has_quantity(msg_has_quantity),
        .rec_has_price(msg_has_price), .mold_valid, .pkt_seq, .pkt_ts, .ip_total_len,
        .fcs_valid(trig_fcs_valid), .match, .hit_idx, .hit_flow, .hit_slot, .live_flow, .rule_row,
        .flow_len, .reasons, .credits, .flow_confirmed(flow_mode_confirmed),
        .deadline_margin(ctrl_deadline_margin), .busy(inflight_busy), .decide, .take(trig_take),
        .go(trig_go),
        .entry(trig_entry), .flow(trig_flow), .go_flow(trig_go_flow),
        .go_slot(trig_slot), .go_len(trig_len),
        .sof(trig_sof_at), .line(trig_line), .rules_fail, .stop(trig_stop),
        .stop_reason(trig_stop_reason), .state_valid, .state_obid, .state_seq, .trec_valid,
        .trec_reason(), .trec_entry, .trec_flow, .trec_credit, .trec_confirmed, .trec_type,
        .trec_obid, .trec_seq, .trec_sof, .trec_fire, .trec_order_end, .trec_verdict, .trec_price,
        .trec_quantity, .ord_confirmed, .ord_type, .ord_obid, .ord_seq, .ord_fire,
        .ord_order_end, .ord_verdict, .ord_price, .ord_quantity
    );

    // The host waits on a trigger decision. Both requesters reserve the line at take
    // and present their registered order to the emitter in the next cycle.
    wire          go      = fire_go || trig_go;
    wire [FW-1:0] go_flow = fire_go ? fire_go_flow : FW'(trig_go_flow);
    wire [SW-1:0] go_slot = fire_go ? fire_go_slot : SW'(trig_slot);
    wire [7:0]    go_len  = fire_go ? fire_go_len : trig_len;

    assign bucket_take = fire_take || trig_take;
    assign bucket_flow = trig_take ? trig_flow : fire_take_flow;
    assign stop        = fire_stop || trig_stop;
    assign stop_reason = trig_stop ? trig_stop_reason : fire_stop_reason;

    t2t_fire #(.F(FLOWS), .SLOTS(TPL_SLOTS)) u_fire (
        .clk, .rst, .fire_wr(host_fire), .fire_entry, .allow, .reason,
        .cam_valid(live_valid[fire_entry]), .cam_flow, .cam_slot(live_slot[fire_entry]),
        .len(flow_len[cam_flow]), .header_ok(flow_header_ok[cam_flow]), .busy(inflight_busy),
        .go(fire_go), .go_flow(fire_go_flow), .go_slot(fire_go_slot),
        .go_len(fire_go_len), .bucket_take(fire_take), .bucket_flow(fire_take_flow),
        .stop(fire_stop), .stop_reason(fire_stop_reason), .stop_entry, .stop_flow, .order_end,
        .swap_hold
    );

    t2t_inflight u_inflight (
        .clk, .rst,
        .fire_wr, .host_fire, .host_take(fire_take), .host_entry(fire_entry),
        .host_flow(cam_flow), .host_sof(now), .host_line(order_end),
        .trig_decide(decide), .trig_take, .trig_entry, .trig_flow, .trig_sof(trig_sof_at),
        .trig_line, .busy(inflight_busy), .rules_fail, .fcs_valid(trig_fcs_valid),
        .fcs_bad(trig_fcs_bad), .emit_last(hot_tx_tvalid && hot_tx_tready && hot_tx_tlast),
        .tx_poison, .hot_tx_end, .hot_tx_poisoned, .commit, .poison, .end_reason, .end_entry,
        .end_flow, .end_sof, .end_order_end, .end_feed
    );

    assign swap_ok = !feed_open && !swap_hold;

    t2t_emit #(.F(FLOWS), .SLOTS(TPL_SLOTS)) u_emit (
        .clk, .rst, .go, .go_flow, .go_slot, .go_len, .busy(), .idle(),
        .poison(tx_poison), .swap_now, .emit_shadow,
        .sel(hdr_sel), .head(hdr_head), .tpl_rd_en, .tpl_rd_addr, .tpl_rd_data,
        .hot_tx_tdata, .hot_tx_tkeep, .hot_tx_tvalid, .hot_tx_tready, .hot_tx_tlast,
        .hot_tx_tuser, .hot_tx_tstart, .hot_tx_started, .hot_tx_flow, .hot_tx_ctr, .hot_tx_stamp
    );

    // ------------------------------------------------------------------ records
    t2t_log #(.N(CAM_ENTRIES), .SLOTS(LOG_RECORDS)) u_log (
        .clk, .rst, .now,
        .rec_valid, .rec_reason, .rec_entry, .rec_flow, .rec_type, .rec_obid, .rec_seq, .rec_ts,
        .count_up, .bucket_take, .stop(fire_stop), .stop_reason(fire_stop_reason), .stop_entry,
        .stop_flow, .stop_order_end(order_end),
        .commit, .poison, .end_reason, .end_entry, .end_flow, .end_sof, .end_order_end, .end_feed,
        .trig_stop, .trig_stop_reason, .trec_valid, .trec_entry, .trec_flow, .trec_credit,
        .trec_confirmed, .trec_type, .trec_obid, .trec_seq, .trec_sof, .trec_fire,
        .trec_order_end, .trec_verdict, .trec_price, .trec_quantity, .ord_confirmed, .ord_type,
        .ord_obid, .ord_seq, .ord_fire, .ord_order_end, .ord_verdict, .ord_price, .ord_quantity,
        .credits, .tx_seq_valid, .tx_seq, .log_tail, .log_head, .count,
        .log_rd_en, .log_rd_row, .log_rd_word, .log_rd_data
    );

endmodule

`default_nettype wire
