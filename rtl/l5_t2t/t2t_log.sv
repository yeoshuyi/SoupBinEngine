// The record side of the tick-to-trade block: the reason counters and the event log, as the card
// model keeps them (sw/hal/mock_t2t.py, docs/t2t.md).
//
// Records come from t2t_risk's disarm records (rec_*), t2t_fire's stops, the feed trigger's stops
// (t2t_trig_record's trec_*) and t2t_inflight's ends (commit or poison), of either. Each is packed
// as sw.hal.t2t.LogRecord and written to a ring of SLOTS records; one that finds the ring full is
// dropped and counted as LOG_DROP.
//
// Order within one event cycle, as the model logs it: a stop other than BUSY, the disarms, the
// commit or poison, a BUSY stop. A disarm record arrives 2 cycles after its event, so it is
// written as it comes, a stop other than BUSY is written 1 cycle after its strobe, and the other
// reports of a cycle wait in a queue of Q cycles' worth, which a disarm record always passes.
// A report that has to wait lets later disarms pass too, so two cases log in another order: a
// disarm event in the cycle after a commit or poison that shares its cycle with a BUSY stop goes
// before that stop, and so does, before any report, a later event's record while older disarm
// records are still coming. A non-BUSY stop that has to queue (older disarm records) goes after
// the disarms of its own cycle.
//
// A report that finds the queue full is lost and counted as LOG_DROP. That takes Q cycles with
// reports while disarm records come without a gap.
//
// A trigger's stop takes its place among the reports at its strobe (trig_stop), and its record is
// written when trec_valid has brought the message's fields, which can be a few cycles later, or at
// the frame's verdict for a message cut short. Reports behind it wait for it. BUSY, RULE_MISS and
// DEADLINE are the line's gates, checked at decision, so their stops go after a commit or poison of
// the same cycle, the others before. A disarm record still passes, so one of a later message of
// the same packet can go ahead of the stop. trec_* is sampled in its trec_valid cycle only; the
// triggers come at least 2 cycles apart except for a deferred one, and at most one waits for its
// fields, the newest.
//
// A trigger order's record takes the message's fields from ord_*, sampled when it ends. They are
// held for one end at a time: a second trigger order cannot end in the queue behind the first
// unless disarm records flood the log for the whole of an order's time on the line.
//
// The ring-full rule sees log_tail late: a move by d records counts after about d + 4 cycles, so
// a record in that time can be dropped although the host has just made room.
//
// credit is read from credits: in the strobe's cycle for a host stop other than BUSY, and 1 cycle
// after it for a BUSY stop, a commit and a poison, so that it holds what that cycle's disarm and
// commit left (a host credit write in a commit's cycle shows too). A trigger stop brings its own,
// trec_credit. tx_seq is the SEQ the order port put into the card's frame: a pulse on tx_seq_valid
// any time after the fire and no later than the frame's end. An order without one records 0, as do
// stops.
//
// Parameters : N (CAM entries, a power of two up to 64), SLOTS (log records, a power of two up to
//              256), Q (report queue, a power of two)
// Latency    : log_head moves past a record (it is then readable) 5 cycles after rec_valid,
//              6 after a stop's strobe, 7 after a commit, poison or BUSY stop, 8 after a BUSY stop
//              that shares its cycle with a commit or poison; each disarm record in the way adds 1.
//              A trigger's stop: 2 cycles after trig_stop or 1 after trec_valid, the later, to the
//              ring's write, and then as a disarm record's.
//              count 1 cycle after the event (2 for FIRED and a trigger's stop; LOG_DROP of a
//              full ring 6 after the write).
//              log_rd_data 1 cycle after log_rd_en.
// Back-press.: none
// Resources  : 3.5 block RAM tiles at SLOTS 128 (the bits of a record that are always 0 are
//              trimmed), Q x 326 bits of distributed RAM for the trigger stops waiting; about 700
//              of the FFs are the counters

`default_nettype none

module t2t_log #(
    parameter int unsigned N     = 64,
    parameter int unsigned SLOTS = 128,
    parameter int unsigned Q     = 8,
    localparam int unsigned NW = $clog2(N),
    localparam int unsigned LW = $clog2(SLOTS),
    localparam int unsigned QW = $clog2(Q)
) (
    input  wire               clk,
    input  wire               rst,
    input  wire  [63:0]       now,  // the card's cycle count

    // disarm records and their counter pulses (t2t_risk)
    input  wire               rec_valid,
    input  wire  [7:0]        rec_reason,
    input  wire  [7:0]        rec_entry,
    input  wire  [3:0]        rec_flow,
    input  wire  [7:0]        rec_type,
    input  wire  [31:0]       rec_obid,
    input  wire  [63:0]       rec_seq,
    input  wire  [63:0]       rec_ts,
    /* verilator lint_off UNUSEDSIGNAL */  // no reason from LOG_DROP up has a pulse
    input  wire  [31:0]       count_up,
    /* verilator lint_on UNUSEDSIGNAL */

    // an order goes, the host's or the trigger's
    input  wire               bucket_take,

    // the host fire's stops (t2t_fire)
    input  wire               stop,
    input  wire  [4:0]        stop_reason,
    input  wire  [5:0]        stop_entry,
    input  wire  [3:0]        stop_flow,
    input  wire  [5:0]        stop_order_end,
    // the end of a sent order (t2t_inflight)
    input  wire               commit,
    input  wire               poison,
    input  wire  [4:0]        end_reason,
    input  wire  [5:0]        end_entry,
    input  wire  [3:0]        end_flow,
    input  wire  [63:0]       end_sof,
    input  wire  [5:0]        end_order_end,  // a host fire's; a trigger's is ord_order_end
    input  wire               end_feed,       // the order was the trigger's

    // the feed trigger's stops (t2t_trigger): the strobe, then its record
    input  wire               trig_stop,
    input  wire  [4:0]        trig_stop_reason,
    input  wire               trec_valid,
    input  wire  [5:0]        trec_entry,
    input  wire  [3:0]        trec_flow,
    input  wire  [7:0]        trec_credit,
    input  wire               trec_confirmed,
    input  wire  [7:0]        trec_type,
    input  wire  [31:0]       trec_obid,
    input  wire  [63:0]       trec_seq,
    input  wire  [63:0]       trec_sof,
    input  wire  [13:0]       trec_fire,
    input  wire  [14:0]       trec_order_end,
    input  wire  [13:0]       trec_verdict,
    input  wire  [31:0]       trec_price,
    input  wire  [63:0]       trec_quantity,

    // the message behind the trigger's order (t2t_trig_record)
    input  wire               ord_confirmed,
    input  wire  [7:0]        ord_type,
    input  wire  [31:0]       ord_obid,
    input  wire  [63:0]       ord_seq,
    input  wire  [13:0]       ord_fire,
    input  wire  [14:0]       ord_order_end,
    input  wire  [13:0]       ord_verdict,
    input  wire  [31:0]       ord_price,
    input  wire  [63:0]       ord_quantity,

    // what the records add
    input  wire  [N-1:0][7:0] credits,
    input  wire               tx_seq_valid,
    input  wire  [31:0]       tx_seq,

    // registers (t2t_csr)
    /* verilator lint_off UNUSEDSIGNAL */  // the bits above a SLOTS ring's index
    input  wire  [8:0]        log_tail,
    /* verilator lint_on UNUSEDSIGNAL */
    output logic [8:0]        log_head,
    output logic [31:0][31:0] count,

    // the table port's log read (t2t_tables)
    input  wire               log_rd_en,
    input  wire  [LW-1:0]     log_rd_row,
    input  wire  [3:0]        log_rd_word,
    output logic [31:0]       log_rd_data
);

    localparam logic [4:0] FIRED = 5'd0, DEADLINE = 5'd4, BUSY = 5'd5, RULE_MISS = 5'd9;
    localparam int unsigned LOG_DROP = 21;

    if (N < 2 || N > 64 || (N & (N - 1)) != 0 || SLOTS < 2 || SLOTS > 256
        || Q < 2 || (Q & (Q - 1)) != 0) begin : g_bad
        $error("t2t_log: N and SLOTS must be powers of two up to 64 and 256, Q a power of two");
    end

    typedef struct packed {
        logic [4:0]  reason;
        logic [5:0]  entry;
        logic [3:0]  flow;
        logic [63:0] sof;
        logic [5:0]  order_end;
        logic [31:0] tcp_seq;
        logic [7:0]  credit;
    } report_t;

    // what a feed message adds to a record
    typedef struct packed {
        logic        confirmed;
        logic [7:0]  msg_type;
        logic [31:0] obid;
        logic [63:0] seq;
        logic [13:0] fire;
        logic [13:0] verdict;
        logic [31:0] price;
        logic [63:0] quantity;
    } message_t;

    // a trigger's stop, but for its reason
    typedef struct packed {
        logic [5:0]  entry;
        logic [3:0]  flow;
        logic [63:0] sof;
        logic [14:0] order_end;
        logic [7:0]  credit;
        message_t    message;
    } trig_t;

    // the reports of one cycle
    typedef struct packed {
        logic    has_stop;
        logic    has_end;
        logic    trig;  // the stop is the trigger's: only its reason is here
        logic    feed;  // the end is of a trigger's order
        report_t stop;
        report_t done;
    } group_t;

    // LogRecord.words(), word 0 in the low bits
    function automatic logic [511:0] pack(
        input logic [7:0] reason, input logic [7:0] entry, input logic [3:0] flow,
        input logic [63:0] sof, input logic [14:0] order_end, input logic [31:0] tcp_seq,
        input logic [7:0] credit, input message_t m);
        logic [15:0][31:0] w;
        w       = '0;
        w[0]    = {m.msg_type, 3'd0, m.confirmed, flow, entry, reason};
        w[1]    = m.obid;
        w[3:2]  = m.seq;
        w[5:4]  = sof;
        w[6]    = 32'(m.fire);
        w[7]    = 32'(order_end);
        w[8]    = 32'(m.verdict);
        w[9]    = m.price;
        w[11:10] = m.quantity;
        w[12]   = tcp_seq;
        w[13]   = 32'(credit);
        return w;
    endfunction

    function automatic logic [511:0] pack_report(input report_t r);
        return pack(8'(r.reason), 8'(r.entry), r.flow, r.sof, 15'(r.order_end), r.tcp_seq,
                    r.credit, '0);
    endfunction

    // ------------------------------------------------------------------ the strobe's cycle
    logic        ended;
    logic [31:0] seq_q;
    group_t      at_strobe, late;

    assign ended = commit || poison;

    always_comb begin
        at_strobe                = '0;
        at_strobe.has_stop       = stop || trig_stop;
        at_strobe.trig           = trig_stop;
        at_strobe.feed           = end_feed;
        at_strobe.stop.reason    = trig_stop ? trig_stop_reason : stop_reason;
        at_strobe.stop.entry     = stop_entry;
        at_strobe.stop.flow      = stop_flow;
        at_strobe.stop.sof       = now;
        at_strobe.stop.order_end = stop_order_end;
        at_strobe.stop.credit    = credits[NW'(stop_entry)];
        at_strobe.has_end        = ended;
        at_strobe.done.reason    = end_reason;
        at_strobe.done.entry     = end_entry;
        at_strobe.done.flow      = end_flow;
        at_strobe.done.sof       = end_sof;
        at_strobe.done.order_end = end_order_end;
        at_strobe.done.tcp_seq   = tx_seq_valid ? tx_seq : seq_q;
    end

    always_ff @(posedge clk) begin
        if (bucket_take) seq_q <= '0;
        if (tx_seq_valid) seq_q <= tx_seq;
        late <= at_strobe;
        if (rst) begin
            seq_q         <= '0;
            late.has_stop <= 1'b0;
            late.has_end  <= 1'b0;
        end
    end

    // the message behind the trigger order that ends, and its place on the line
    message_t    end_message;
    logic [14:0] end_line;

    always_ff @(posedge clk) begin
        if (ended && end_feed) begin
            end_message <= '{ord_confirmed, ord_type, ord_obid, ord_seq, ord_fire, ord_verdict,
                             ord_price, ord_quantity};
            end_line    <= ord_order_end;
        end
    end

    // ------------------------------------------------------------------ 1 cycle later
    group_t      q [Q];
    group_t      head_group, push_group;
    logic [QW:0] used;
    logic [QW-1:0] rd, wr;
    logic        stop_given, end_given;

    // the line's gates are checked at fire, after a commit of that cycle
    function automatic logic after_end(input logic [4:0] r);
        return r == BUSY || r == RULE_MISS || r == DEADLINE;
    endfunction

    wire late_after = after_end(late.stop.reason);
    wire direct     = late.has_stop && !late.trig && !late_after && !rec_valid && used == '0;

    always_comb begin
        push_group             = late;
        push_group.has_stop    = late.has_stop && !direct;
        push_group.done.credit = credits[NW'(late.done.entry)];
        if (late_after) push_group.stop.credit = credits[NW'(late.stop.entry)];
    end

    // ------------------------------------------------------------------ the queue
    assign head_group = q[rd];

    wire want_stop  = head_group.has_stop && !stop_given;
    wire want_end   = head_group.has_end && !end_given;
    // a line gate's stop follows the end of its cycle
    wire give_stop  = want_stop && (!after_end(head_group.stop.reason) || !want_end);
    wire trig_wait  = give_stop && head_group.trig && trig_used == '0;
    wire give       = used != '0 && !rec_valid && !trig_wait;
    wire pop        = give && !(give_stop ? want_end : want_stop);
    wire push       = push_group.has_stop || push_group.has_end;
    wire accept     = push && (used != (QW + 1)'(Q) || pop);

    logic [31:0] lost;

    always_ff @(posedge clk) begin
        if (give) begin
            if (give_stop) stop_given <= 1'b1;
            else end_given <= 1'b1;
        end
        if (pop) begin
            rd         <= rd + 1'b1;
            stop_given <= 1'b0;
            end_given  <= 1'b0;
        end
        if (accept) begin
            q[wr] <= push_group;
            wr    <= wr + 1'b1;
        end
        if (push && !accept) begin
            lost <= lost + 32'(push_group.has_stop) + 32'(push_group.has_end);
        end
        used <= used + (QW + 1)'(accept) - (QW + 1)'(pop);
        if (rst) begin
            rd         <= '0;
            wr         <= '0;
            used       <= '0;
            stop_given <= 1'b0;
            end_given  <= 1'b0;
            lost       <= '0;
        end
    end

    // ------------------------------------------------------------------ the trigger's stops
    // Their records, in the order of their places in the queue. A stop lost to a full queue has
    // its record thrown away: trec_valid comes a cycle after the strobe at the earliest, so it is
    // known by then, and only the newest stop can still be waiting.
    trig_t       trig_q [Q];
    logic [QW:0] trig_used;
    logic [QW-1:0] trig_rd, trig_wr;
    logic        keep_q;

    wire trig_late = late.has_stop && late.trig;
    wire keep      = trig_late ? accept : keep_q;
    wire trig_push = trec_valid && keep;
    wire trig_pop  = give && give_stop && head_group.trig;

    wire trig_t trig_in = '{trec_entry, trec_flow, trec_sof, trec_order_end, trec_credit,
                            '{trec_confirmed, trec_type, trec_obid, trec_seq, trec_fire,
                              trec_verdict, trec_price, trec_quantity}};

    always_ff @(posedge clk) begin
        if (trig_late) keep_q <= accept;
        if (trig_push) begin
            trig_q[trig_wr] <= trig_in;
            trig_wr         <= trig_wr + 1'b1;
        end
        if (trig_pop) trig_rd <= trig_rd + 1'b1;
        trig_used <= trig_used + (QW + 1)'(trig_push) - (QW + 1)'(trig_pop);
        if (rst) begin
            keep_q    <= 1'b0;
            trig_used <= '0;
            trig_rd   <= '0;
            trig_wr   <= '0;
        end
    end

    // ------------------------------------------------------------------ the log
    logic         log_valid;
    logic [511:0] log_record;

    assign log_valid = rec_valid || direct || give;

    trig_t    trig_head;
    message_t disarm_message;

    assign trig_head = trig_q[trig_rd];

    always_comb begin
        disarm_message          = '0;
        disarm_message.msg_type = rec_type;
        disarm_message.obid     = rec_obid;
        disarm_message.seq      = rec_seq;
    end

    always_comb begin
        if (rec_valid) begin
            log_record = pack(rec_reason, rec_entry, rec_flow, rec_ts, 15'd0, 32'd0, 8'd0,
                              disarm_message);
        end else if (direct) begin
            log_record = pack_report(late.stop);
        end else if (give_stop && head_group.trig) begin
            log_record = pack(8'(head_group.stop.reason), 8'(trig_head.entry), trig_head.flow,
                              trig_head.sof, trig_head.order_end, 32'd0, trig_head.credit,
                              trig_head.message);
        end else if (give_stop) begin
            log_record = pack_report(head_group.stop);
        end else if (head_group.feed) begin
            log_record = pack(8'(head_group.done.reason), 8'(head_group.done.entry),
                              head_group.done.flow, head_group.done.sof, end_line,
                              head_group.done.tcp_seq, head_group.done.credit, end_message);
        end else begin
            log_record = pack_report(head_group.done);
        end
    end

    logic [63:0] lane;
    logic [LW:0] head;
    logic [31:0] drops;
    logic        high_word;

    evt_log #(.SLOTS(SLOTS)) u_log (
        .clk, .rst, .log_valid, .log_record,
        .host_clk(clk), .host_rst(rst), .host_rd_en(log_rd_en),
        .host_rd_addr({log_rd_row, log_rd_word[3:1]}), .host_rd_data(lane),
        .host_head(head), .host_tail(log_tail[LW:0]), .host_drops(drops)
    );

    always_ff @(posedge clk) if (log_rd_en) high_word <= log_rd_word[0];

    assign log_rd_data = high_word ? lane[63:32] : lane[31:0];
    assign log_head    = 9'(head);

    // ------------------------------------------------------------------ the counters
    // bucket_take and trig_stop come from the CAM's match: they are counted a cycle later, the
    // stop as `late` has it.
    logic fired_q;

    always_ff @(posedge clk) begin
        fired_q <= bucket_take;
        if (rst) fired_q <= 1'b0;
    end

    for (genvar r = 0; r < 32; r++) begin : g_count
        if (r < LOG_DROP) begin : g_reason
            // a disarm record, a stop and an end can share a reason in one cycle (a watchdog
            // record and a watchdog stop; a stop and an end), so each adds its own count
            wire fire_up = fired_q && 5'(r) == FIRED;
            wire stop_up = stop && stop_reason == 5'(r);
            wire trig_up = trig_late && late.stop.reason == 5'(r);
            wire end_up  = ended && end_reason == 5'(r);

            always_ff @(posedge clk) begin
                count[r] <= count[r] + 32'(count_up[r]) + 32'(fire_up) + 32'(stop_up)
                            + 32'(trig_up) + 32'(end_up);
                if (rst) count[r] <= '0;
            end
        end else if (r == LOG_DROP) begin : g_drop
            always_ff @(posedge clk) begin
                count[r] <= drops + lost;
                if (rst) count[r] <= '0;
            end
        end else begin : g_unused
            assign count[r] = '0;
        end
    end

endmodule

`default_nettype wire
