// The tick-to-trade block (docs/t2t.md): its registers, tables, risk controls, host fire, order
// stream and event log. A host fire (fire.entry) goes through the risk gates and BUSY and, if it
// passes, out of hot_tx as the flow's header row and the entry's template, for the order port's
// stamper. There is no feed trigger yet: the CAM's compare inputs are tied off, the rules' row
// and masks are left open, and mold_next reads 0. ctrl.deadline_margin, flow_mode and FEED_PORT
// are only held and read back. The card model is sw/hal/mock_t2t.py. The order in flight is
// t2t_inflight's, whose trigger side is tied off too. Wiring only, apart from two decodes of the
// AXI-Lite handshakes that the register block has no strobe for (a tbl_rdata read and a write of
// risk_status) and the decode of the emitter's last beat.
//
// Everything is in clk, block_lock and the NIC's feedback included. The AXI-Lite slave takes one
// access at a time (axil_cdc), and busy holds the next one back while the table port works: wire
// it to axil_cdc's dst_hold. A swap waits for the frame being sent, so busy does too.
//
// The order port (nic_port): hot_tx_tstart is held until the MAC reports the frame's start
// (hot_tx_started). tx_seq_valid is a pulse with the SEQ the stamper put into the card's
// frame, no later than the frame's end; hot_tx_end is a pulse when the MAC takes a card frame's
// last beat, hot_tx_poisoned with it if the frame was poisoned. An order in flight waits for that
// pulse with no timeout, so rst must be the same line-side reset as the order port's: a reset that
// abandons a frame there then clears the wait here. The tables keep their contents through rst.
//
// Parameters : FEED_PORT (the port the trigger listens to, 0 or 1), FLOWS (flows built, 1..16)
// Latency    : hot_tx beat 0 and tstart are valid 3 cycles after the later of a fire write's AW
//              and W handshakes (2 to the fire decision), then one beat a cycle while
//              hot_tx_tready is high; a commit or poison lands in the hot_tx_end cycle
// Back-press.: hot_tx_tready; busy for the host
// Resources  : the parts' (t2t_tables, t2t_risk, t2t_log, t2t_fire, t2t_inflight,
//              t2t_emit, t2t_csr)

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
        .ctrl_arm_all, .ctrl_deadline_margin(), .flow_mode_confirmed(),
        .bank_swap, .bank_active, .bank_wr,
        .tbl_addr_word, .tbl_addr_row, .tbl_addr_table, .tbl_addr_autoinc,
        .tbl_addr_from_active, .tbl_addr_wr, .tbl_wdata, .tbl_wdata_wr, .tbl_rdata,
        .credit_cmd_entry, .credit_cmd_value, .credit_cmd_add, .credit_cmd_wr, .credit_sel,
        .credit, .log_head, .log_tail, .mold_next_lo(32'd0), .mold_next_hi(32'd0),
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
    logic                        swap_ok;

    t2t_tables #(
        .N(CAM_ENTRIES), .SLOTS(TPL_SLOTS), .F(FLOWS), .LOG_RECORDS(LOG_RECORDS)
    ) u_tables (
        .clk, .rst,
        .tbl_addr_word, .tbl_addr_row, .tbl_addr_table, .tbl_addr_autoinc,
        .tbl_addr_from_active, .tbl_addr_wr, .tbl_wdata, .tbl_wdata_wr, .tbl_rdata_rd, .tbl_rdata,
        .tbl_cursor_word, .tbl_cursor_row, .tbl_cursor_table, .tbl_cursor_autoinc,
        .tbl_cursor_from_active, .range_error_set, .bank_swap, .bank_wr, .active(bank_active),
        .busy, .swap_ok,
        .in_valid(1'b0), .in_first(1'b0), .in_last(1'b0), .in_mask('0), .in_word('0), .take('0),
        .match(), .hit(), .hit_idx(), .hit_flow(), .hit_slot(), .live_valid, .live_flow,
        .live_slot,
        .rule_row(), .rule_masks(),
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
        .flow_end_ts,
        .sel(fire_entry), .allow, .reason, .fire(bucket_take), .fire_flow(bucket_flow), .stop,
        .stop_reason, .commit, .commit_entry(end_entry), .commit_flow(end_flow), .poison,
        .credits, .reasons(),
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

    logic          go, emit_idle, swap_hold;
    logic          host_fire, inflight_busy, tx_poison;
    logic [5:0]    order_end;
    logic [FW-1:0] go_flow;
    logic [SW-1:0] go_slot;
    logic [7:0]    go_len;

    t2t_fire #(.F(FLOWS), .SLOTS(TPL_SLOTS)) u_fire (
        .clk, .rst, .fire_wr(host_fire), .fire_entry, .allow, .reason,
        .cam_valid(live_valid[fire_entry]), .cam_flow, .cam_slot(live_slot[fire_entry]),
        .len(flow_len[cam_flow]), .header_ok(flow_header_ok[cam_flow]), .busy(inflight_busy),
        .emit_idle, .go, .go_flow, .go_slot, .go_len, .bucket_take, .bucket_flow, .stop,
        .stop_reason, .stop_entry, .stop_flow, .order_end, .swap_hold
    );

    // The trigger's side is tied off until there is one: no requests, rules or verdict.
    t2t_inflight u_inflight (
        .clk, .rst,
        .fire_wr, .host_fire, .host_take(bucket_take), .host_entry(fire_entry),
        .host_flow(cam_flow), .host_sof(now), .host_line(order_end),
        .trig_decide(1'b0), .trig_take(1'b0), .trig_entry('0), .trig_flow('0), .trig_sof('0),
        .trig_line('0), .busy(inflight_busy), .rules_fail(1'b0), .fcs_valid(1'b0),
        .fcs_bad(1'b0), .emit_last(hot_tx_tvalid && hot_tx_tready && hot_tx_tlast), .tx_poison,
        .hot_tx_end, .hot_tx_poisoned, .commit, .poison, .end_reason, .end_entry, .end_flow,
        .end_sof, .end_order_end
    );

    assign swap_ok = emit_idle && !swap_hold;

    t2t_emit #(.F(FLOWS), .SLOTS(TPL_SLOTS)) u_emit (
        .clk, .rst, .go, .go_flow, .go_slot, .go_len, .busy(), .idle(emit_idle),
        .poison(tx_poison),
        .sel(hdr_sel), .head(hdr_head), .tpl_rd_en, .tpl_rd_addr, .tpl_rd_data,
        .hot_tx_tdata, .hot_tx_tkeep, .hot_tx_tvalid, .hot_tx_tready, .hot_tx_tlast,
        .hot_tx_tuser, .hot_tx_tstart, .hot_tx_started, .hot_tx_flow, .hot_tx_ctr, .hot_tx_stamp
    );

    // ------------------------------------------------------------------ records
    t2t_log #(.N(CAM_ENTRIES), .SLOTS(LOG_RECORDS)) u_log (
        .clk, .rst, .now,
        .rec_valid, .rec_reason, .rec_entry, .rec_flow, .rec_type, .rec_obid, .rec_seq, .rec_ts,
        .count_up, .bucket_take, .stop, .stop_reason, .stop_entry, .stop_flow,
        .stop_order_end(order_end),
        .commit, .poison, .end_reason, .end_entry, .end_flow, .end_sof, .end_order_end,
        .credits, .tx_seq_valid, .tx_seq, .log_tail, .log_head, .count,
        .log_rd_en, .log_rd_row, .log_rd_word, .log_rd_data
    );

endmodule

`default_nettype wire
