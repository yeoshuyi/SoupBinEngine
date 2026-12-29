// The feed trigger's decision: from a CAM hit on a feed message (itch_trig_rx, obid_cam) to the
// order's go, or the reason it stops, as the card model decides it (on_frame in
// sw/hal/mock_t2t.py, docs/t2t.md).
//
// The front end's message comes with cam_valid, and the CAM's match for it a cycle later. The
// lowest matching entry is the hit. A flow is speculative (flow_confirmed 0) or confirmed:
//   speculative  decided in the match cycle; the rules are checked on the message's field record,
//                and a miss pulses rules_fail for t2t_inflight to poison the order
//   confirmed    the hit and its rule row are held, and it is decided in the cycle after the field
//                record, when the rules' answer is there
// take reserves t2t_inflight and spends the bucket token in the decision cycle. The registered
// go, flow, slot and length start beat 0 one cycle later. This is the fire cycle in both sent
// and stopped records. If a gate blocks the order, stop pulses with the first
// reason that applies, in the order of GATES:
//   the risk gate's reason for the entry (reasons, the state of the cycle before),
//   RULE_MISS (confirmed), BUSY (t2t_inflight), DEADLINE (deadline_check, one for each flow).
// The risk gate is told of a disarm 2 cycles late, the model disarms in message order, so two
// guards stand in until the gate shows it, as NO_CREDIT (only KILL, WATCHDOG and DISARMED go
// first): an entry whose book an Order Book State message names is stopped in the cycle after its
// match (a short one can be 1 cycle before the next message's), and every entry is stopped in the
// cycle of a mold_valid (a MoldUDP64 gap or duplicate) and the one after.
//
// An Order Book State message never triggers: state_valid says match is disarm_events'
// state_book in this cycle, with state_obid and state_seq (its sof is pkt_ts).
//
// stop, stop_reason, entry and flow are for the risk block and the counters, in the decision's
// cycle. The records are t2t_trig_record's: trec_* for a stop, ord_* for the order sent, whose
// entry, flow and sof t2t_inflight holds. rules_fail is only ever for the order that was sent for
// the same message. A sent speculative order whose frame ends with no field record (a message cut
// short) was never checked, so it fails too.
//
// mold_valid and state_valid must reach disarm_events in the same cycle as here: the guards are
// as long as that path, no longer. pkt_ts is used from the cycle before a decision on.
//
// A flow's mode is that of the cycle before its match. A stop by RULE_MISS, BUSY or DEADLINE is
// recorded with the entry's credit of the cycle after it, a commit in the stop's cycle counted, as
// the model counts it; every other stop with the credit of its own cycle.
//
// Assumes, as the front end and the CAM give it: one message's match at a time, the next tapped
// message's match at least 1 cycle after the field record of the one before (2 on lane 0), so at
// the earliest in the cycle of a confirmed decision (it is then decided a cycle later); pkt_seq,
// pkt_ts and ip_total_len stable while their packet's messages are decided; every frame's verdict
// before the next frame's messages; live_flow, hit_flow and the tables unchanged from a match to
// its decision.
//
// Parameters : N (CAM entries, a power of two up to 64), F (flows built, 1..16), FIRE_W (bits of a
//              cycle counted from sof)
// Latency    : speculative take or stop at match (one later if deferred), confirmed 1 cycle
//              after rec_valid. go 1 cycle after take in either mode. rules_fail
//              1 cycle after rec_valid (speculative; 2 if the record is in the match cycle of a
//              hit that waits); trec_valid 1 cycle after the later of stop
//              and rec_valid; ord_* 1 cycle after the later of take and rec_valid
// Back-press.: none
// Resources  : 2,501 LUTs, 1,578 FFs at N 64, F 16 (default OOC)
// Timing     : +0.771 ns WNS at 161.13 MHz (default OOC, Vivado 2025.1, XCKU3P-1).
//              The longest path runs from match to the stop record's quantity enable.

`default_nettype none

module t2t_trigger #(
    parameter int unsigned N      = 64,
    parameter int unsigned F      = 16,
    parameter int unsigned FIRE_W = 14,
    localparam int unsigned IW = $clog2(N)
) (
    input  wire               clk,
    input  wire               rst,
    input  wire  [63:0]       now,  // the card's cycle count

    // the front end (itch_trig_rx)
    input  wire               cam_valid,
    input  wire  [5:0]        cam_kind,   // bits 4:0 A E C D P, bit 5 Order Book State
    input  wire  [31:0]       cam_word,   // the Order Book ID
    input  wire  [7:0]        msg_type,
    input  wire  [15:0]       msg_idx,
    input  wire               rec_valid,
    input  wire  [7:0]        rec_type,
    input  wire  [15:0]       rec_idx,
    input  wire  [7:0]        rec_side,
    input  wire  [63:0]       rec_quantity,
    input  wire  [31:0]       rec_price,
    input  wire               rec_has_quantity,
    input  wire               rec_has_price,
    input  wire               mold_valid,
    input  wire  [63:0]       pkt_seq,
    input  wire  [63:0]       pkt_ts,        // the model's sof
    input  wire  [15:0]       ip_total_len,  // the packet's IPv4 Total Length
    input  wire               fcs_valid,

    // the CAM and the tables
    input  wire  [N-1:0]      match,
    input  wire  [IW-1:0]     hit_idx,
    input  wire  [3:0]        hit_flow,
    input  wire  [5:0]        hit_slot,
    input  wire  [N-1:0][3:0] live_flow,
    input  wire  [7:0][31:0]  rule_row,  // of hit_idx
    input  wire  [15:0][31:0] flow_len,  // the header rows' lengths; 0 for a flow not built

    // risk and settings
    input  wire  [N-1:0][4:0] reasons,
    input  wire  [N-1:0][7:0] credits,
    input  wire  [15:0]       flow_confirmed,
    input  wire  [7:0]        deadline_margin,
    input  wire               busy,  // t2t_inflight's

    // the order (t2t_emit, t2t_inflight, the flow's bucket)
    output logic              decide,
    output logic              take,
    output logic              go,
    output logic [3:0]        go_flow,
    output logic [5:0]        go_slot,
    output logic [7:0]        go_len,
    output logic [5:0]        entry,
    output logic [3:0]        flow,
    output logic [63:0]       sof,
    output logic [5:0]        line,  // cycles from take to the model's last beat on the line
    output logic              rules_fail,

    // a stop
    output logic              stop,
    output logic [4:0]        stop_reason,

    // disarm_events' state message
    output logic              state_valid,
    output logic [31:0]       state_obid,
    output logic [63:0]       state_seq,

    // the records
    output logic              trec_valid,
    output logic [4:0]        trec_reason,
    output logic [5:0]        trec_entry,
    output logic [3:0]        trec_flow,
    output logic [7:0]        trec_credit,
    output logic              trec_confirmed,
    output logic [7:0]        trec_type,
    output logic [31:0]       trec_obid,
    output logic [63:0]       trec_seq,
    output logic [63:0]       trec_sof,
    output logic [FIRE_W-1:0] trec_fire,
    output logic [FIRE_W:0]   trec_order_end,
    output logic [13:0]       trec_verdict,
    output logic [31:0]       trec_price,
    output logic [63:0]       trec_quantity,
    output logic              ord_confirmed,
    output logic [7:0]        ord_type,
    output logic [31:0]       ord_obid,
    output logic [63:0]       ord_seq,
    output logic [FIRE_W-1:0] ord_fire,
    output logic [FIRE_W:0]   ord_order_end,
    output logic [13:0]       ord_verdict,
    output logic [31:0]       ord_price,
    output logic [63:0]       ord_quantity
);

    localparam logic [4:0] NONE = 5'd0, DEADLINE = 5'd4, BUSY = 5'd5, NO_CREDIT = 5'd6;
    localparam logic [4:0] KILL = 5'd7, DISARMED = 5'd8, RULE_MISS = 5'd9, WATCHDOG = 5'd14;
    localparam int unsigned STATE_BIT = 5;
    localparam logic [31:0] MAX_FRAME = 32'd240;
    // 8 preamble and 4 FCS bytes, less 1 for the last byte's place
    localparam logic [7:0] LINE_EXTRA = 8'd11;
    localparam logic [5:0] TX_START = 6'd1;

    if (N < 2 || N > 64 || (N & (N - 1)) != 0 || F < 1 || F > 16) begin : g_bad
        $error("t2t_trigger: N must be a power of two from 2 to 64 and F 1..16");
    end

    // ------------------------------------------------------------------ the message at the match
    logic        d_valid, d_state;
    logic [7:0]  d_type;
    logic [15:0] d_idx;
    logic [31:0] d_obid;

    always_ff @(posedge clk) begin
        d_valid <= cam_valid;
        d_state <= cam_kind[STATE_BIT];
        d_type  <= msg_type;
        d_idx   <= msg_idx;
        // The FIFO word can change under us while the receive FIFO is empty.
        if (cam_valid) d_obid <= cam_word;
        if (rst) d_valid <= 1'b0;
    end

    wire hit_now = d_valid && !d_state && match != '0;

    assign state_valid = d_valid && d_state;
    assign state_obid  = d_obid;
    assign state_seq   = pkt_seq + 64'(d_idx);

    // ------------------------------------------------------------------ the disarm guards
    logic         mold_q;
    logic [N-1:0] state_q;

    always_ff @(posedge clk) begin
        mold_q  <= mold_valid;
        state_q <= state_valid ? match : '0;
        if (rst) begin
            mold_q  <= 1'b0;
            state_q <= '0;
        end
    end

    wire mold_block = mold_valid || mold_q;

    // ------------------------------------------------------------------ DEADLINE, for each flow
    // One cycle for the check, then one from the decision to the registered go.
    wire [FIRE_W-1:0] fire_next = now[FIRE_W-1:0] - pkt_ts[FIRE_W-1:0] + FIRE_W'(2);
    logic [FIRE_W-1:0] fire_q;

    always_ff @(posedge clk) fire_q <= fire_next;

    logic [15:0]           late;
    logic [15:0][FIRE_W:0] order_end;
    logic [13:0]           verdict;  // the ingress frame's, the same for every flow

    for (genvar f = 0; f < 16; f++) begin : g_flow
        if (f == 0) begin : g_first
            deadline_check #(.FIRE_W(FIRE_W)) u_deadline (
                .clk, .ip_total_len, .fire(fire_next), .len(flow_len[f]),
                .margin(deadline_margin), .late(late[f]), .verdict, .order_end(order_end[f])
            );
        end else if (f < F) begin : g_built
            deadline_check #(.FIRE_W(FIRE_W)) u_deadline (
                .clk, .ip_total_len, .fire(fire_next), .len(flow_len[f]),
                .margin(deadline_margin), .late(late[f]), .verdict(),
                .order_end(order_end[f])
            );
        end else begin : g_none
            // NOT_OWNED stops it first; its record counts a header row of length 0
            assign late[f]      = 1'b0;
            assign order_end[f] = (FIRE_W + 1)'(fire_q) + (FIRE_W + 1)'(2);
        end
    end

    // ------------------------------------------------------------------ the gates, per entry
    logic [N-1:0] ok, conf_entry;

    // the modes are settings, so a cycle late is no matter, and the take path starts at a flop
    always_ff @(posedge clk) begin
        for (int i = 0; i < N; i++) conf_entry[i] <= flow_confirmed[live_flow[i]];
    end

    always_comb begin
        for (int i = 0; i < N; i++) ok[i] = reasons[i] == NONE && !state_q[i];
    end

    // match & -match keeps the lowest set bit
    wire [N-1:0] lowest = match & (~match + 1'b1);
    // from the flop the take path takes, so a mode write cannot give the two different answers
    wire conf_hit = (lowest & conf_entry) != '0;

    // ------------------------------------------------------------------ the hit held
    logic [N-1:0]     held_one;
    logic [5:0]       held_entry, held_slot;
    logic [3:0]       held_flow;
    logic             held_conf;
    logic [6:0][31:0] held_row;  // word 7 is not used
    logic [7:0]       held_type;
    logic [15:0]      held_idx;
    logic [31:0]      held_obid, held_price;
    logic [63:0]      held_seq, held_quantity;
    logic             open;   // its frame has not ended
    logic             have;   // its field record has come
    logic             fired;  // a speculative order went for it
    logic             due;    // it is decided in this cycle
    logic             due_conf;
    logic             check;  // the rules' answer is for its order
    logic             missed; // ... and was a miss before its decision was taken

    wire spec_now = hit_now && !conf_hit && !due;
    // a speculative hit that meets the decision of the message before waits a cycle
    wire defer    = hit_now && !conf_hit && due;
    wire rec_mine = rec_valid && (hit_now ? rec_idx == d_idx : open && rec_idx == held_idx);
    wire rec_conf = hit_now ? conf_hit : held_conf;
    wire rec_late = rec_mine && !hit_now;  // the held message's, not this cycle's

    // ------------------------------------------------------------------ the rules
    logic rules_pass;

    wire [6:0][31:0] row_words = hit_now ? rule_row[6:0] : held_row;

    t2t_rules u_rules (
        .clk, .rule_row({32'd0, row_words}), .msg_type(rec_type), .side(rec_side),
        .price(rec_price), .price_valid(rec_has_price), .quantity(rec_quantity),
        .quantity_valid(rec_has_quantity), .pass(rules_pass), .type_ok(), .side_ok(),
        .price_ok(), .quantity_ok()
    );

    // ------------------------------------------------------------------ the decision
    wire go_due  = due && (held_one & ok) != '0 && (!due_conf || rules_pass);
    wire go_spec = d_valid && !d_state && !due && (lowest & ~conf_entry & ok) != '0;

    // DEADLINE is taken from the hit's flow: one 16 to 1 mux after the check's flop, not one for
    // every entry ahead of the lowest pick.
    assign take   = !busy && !mold_block && !late[flow] && (go_due || go_spec);
    assign decide = due || spec_now;
    assign stop   = decide && !take;

    assign entry = due ? held_entry : 6'(hit_idx);
    assign flow  = due ? held_flow : hit_flow;
    wire [5:0] slot = due ? held_slot : hit_slot;
    assign sof   = pkt_ts;

    wire [31:0] row_len = flow_len[flow];
    wire [7:0] len = row_len > MAX_FRAME ? MAX_FRAME[7:0] : row_len[7:0];
    always_ff @(posedge clk) begin
        go      <= take && !rst;
        go_flow <= flow;
        go_slot <= slot;
        go_len  <= len;
    end

    // Inflight counts from take, one cycle before the logged fire.
    assign line = 6'd1 + TX_START + 6'((len + LINE_EXTRA) >> 3);

    wire [4:0] risk    = reasons[IW'(entry)];
    wire       cleared = mold_block || state_q[IW'(entry)];
    wire       hard    = risk == KILL || risk == WATCHDOG || risk == DISARMED;

    always_comb begin
        if (cleared && !hard) stop_reason = NO_CREDIT;
        else if (risk != NONE) stop_reason = risk;
        else if (due && due_conf && !rules_pass) stop_reason = RULE_MISS;
        else if (busy) stop_reason = BUSY;
        else stop_reason = DEADLINE;  // late[flow]: all that is left
    end

    // a deferred decision can meet its own rules' answer: that miss is given a cycle later
    wire miss = check && !rules_pass;

    assign rules_fail = (fired && (miss || missed))
                     || (fcs_valid && open && fired && !have && !rec_mine);

    always_ff @(posedge clk) begin
        due      <= (rec_mine && rec_conf) || defer;
        due_conf <= rec_mine && rec_conf;
        check    <= rec_mine && !rec_conf;
        missed   <= miss && due && !due_conf;
        if (hit_now) begin
            held_one   <= lowest;
            held_entry <= 6'(hit_idx);
            held_flow  <= hit_flow;
            held_slot  <= hit_slot;
            held_conf  <= conf_hit;
            held_row   <= rule_row[6:0];
            held_type  <= d_type;
            held_idx   <= d_idx;
            held_obid  <= d_obid;
            held_seq   <= pkt_seq + 64'(d_idx);
        end
        if (rec_mine) begin
            held_price    <= rec_price;
            held_quantity <= rec_quantity;
        end
        if (hit_now) have <= rec_mine;
        else if (rec_mine) have <= 1'b1;
        if (fcs_valid) open <= 1'b0;
        if (hit_now) begin
            open  <= 1'b1;
            fired <= take && spec_now;
        end else if (take && due && !due_conf) begin
            fired <= 1'b1;
        end
        if (rst) begin
            due    <= 1'b0;
            check  <= 1'b0;
            missed <= 1'b0;
            open   <= 1'b0;
            fired  <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ the records
    // the message decided in this cycle: the held one if due, else this cycle's
    wire dec_have = due ? have || rec_late : rec_mine;
    // a held message's price and quantity are the held ones unless they come now: the record of
    // the next message's hit can be in this cycle too
    wire dec_held = due && !rec_late;
    // stopped by RULE_MISS, BUSY or DEADLINE
    wire line_stop = !cleared && risk == NONE;

    t2t_trig_record #(.FIRE_W(FIRE_W)) u_record (
        .clk, .rst, .go(take), .stop, .have(dec_have),
        .dec_reason(stop_reason), .dec_entry(entry), .dec_flow(flow),
        .dec_credit(cleared ? 8'd0 : credits[IW'(entry)]), .dec_late_credit(line_stop),
        .now_credit(credits[IW'(trec_entry)]), .dec_confirmed(due && due_conf),
        .dec_type(due ? held_type : d_type), .dec_obid(due ? held_obid : d_obid),
        .dec_seq(due ? held_seq : state_seq), .dec_sof(pkt_ts), .dec_fire(fire_q),
        .dec_order_end(order_end[flow]), .dec_verdict(verdict),
        .dec_price(dec_held ? held_price : rec_price),
        .dec_quantity(dec_held ? held_quantity : rec_quantity),
        .fill(rec_late), .flush(fcs_valid), .next(hit_now),
        .trec_valid, .trec_reason, .trec_entry, .trec_flow, .trec_credit, .trec_confirmed,
        .trec_type, .trec_obid, .trec_seq, .trec_sof, .trec_fire, .trec_order_end,
        .trec_verdict, .trec_price, .trec_quantity, .ord_confirmed, .ord_type, .ord_obid,
        .ord_seq, .ord_fire, .ord_order_end, .ord_verdict, .ord_price, .ord_quantity
    );

    wire unused_ok = &{1'b0, now[63:FIRE_W], rule_row[7], 1'b0};

endmodule

`default_nettype wire
