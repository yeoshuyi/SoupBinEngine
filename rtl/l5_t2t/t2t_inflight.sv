// The one order in flight, shared by the host fire (t2t_fire) and the feed trigger: BUSY, the
// poison level of the frame being sent, and its commit or poison when the MAC takes its last beat
// (docs/t2t.md).
//
// A requester reads busy and, if it is clear, gives its order with *_take in the cycle it decides:
// the entry, the flow, the cycle its message or write came in (sof), and the cycles from the take
// to the model's last beat of the frame on the line (line, order_end in mock_t2t). The host's fire
// strobe (fire_wr) comes out as host_fire, one cycle later if the trigger decides (trig_decide, a
// take or a stop) in that cycle, so only one order is decided at a time and the host sees the
// trigger's order as BUSY. The trigger may decide in back-to-back cycles (a deferred hit); a host
// fire then waits again. Both requesters raise go one cycle after take.
// The entry is held by the fire register until the next write.
//
// busy lasts for line cycles, and until 1 cycle after hot_tx_end. A host frame ahead in the
// transmit mux, or the MAC's own delays, put the real end after the model's, so only one order is
// in flight and the next fire's gates have seen this one's commit. It comes from registers only,
// so a requester may decide combinationally from it.
//
// tx_poison goes to t2t_emit, which puts it on the order's last beat. It is 0 for a host order. A
// trigger order is poisoned from its take until a good FCS verdict (fail safe), for good if the
// verdict is bad, and if rules_fail pulses. rules_fail is this order's own, from the take's cycle
// on and no later than the verdict. The verdict taken is the first fcs_valid from the take's
// cycle on: every frame the receive MAC starts gets exactly one, cut ones too, and the frame
// before has its verdict long before a message of this one can be taken. The level is
// registered and follows fcs_valid and rules_fail by 1 cycle. It is frozen, with the causes of
// the end reason, once the emitter's last beat is taken (emit_last).
//
// The end reason of a poisoned order is the model's: POISON_RULE, else POISON_FCS (a bad verdict,
// or none by the last beat), else BAD_TEMPLATE, the stamper's poison of a frame that is not of its
// flow. end_order_end is the line count of the take, the record's order_end for a host fire.
// An order waits for hot_tx_end with no timeout, so rst must be the same line-side reset as the
// order port's.
// Latency    : host_fire and busy from registers and this cycle's strobes (0 cycles; 1 for a
//              host_fire that waits); tx_poison 1 cycle after fcs_valid or rules_fail; commit and
//              poison in the hot_tx_end cycle
// Back-press.: none; a take while busy is not allowed
// Resources  : about 100 flip-flops and a few LUTs

`default_nettype none

module t2t_inflight (
    input  wire         clk,
    input  wire         rst,

    // the host requester (t2t_fire)
    input  wire         fire_wr,
    output logic        host_fire,
    input  wire         host_take,
    input  wire  [5:0]  host_entry,
    input  wire  [3:0]  host_flow,
    input  wire  [63:0] host_sof,
    input  wire  [5:0]  host_line,

    // the trigger requester
    input  wire         trig_decide,
    input  wire         trig_take,
    input  wire  [5:0]  trig_entry,
    input  wire  [3:0]  trig_flow,
    input  wire  [63:0] trig_sof,
    input  wire  [5:0]  trig_line,

    output logic        busy,

    // the trigger order's poison
    input  wire         rules_fail,
    input  wire         fcs_valid,
    input  wire         fcs_bad,
    input  wire         emit_last,   // the emitter's last beat is taken
    output logic        tx_poison,

    // the order port's feedback (nic_port)
    input  wire         hot_tx_end,
    input  wire         hot_tx_poisoned,

    // the end of a sent order
    output logic        commit,
    output logic        poison,
    output logic [4:0]  end_reason,
    output logic [5:0]  end_entry,
    output logic [3:0]  end_flow,
    output logic [63:0] end_sof,
    output logic [5:0]  end_order_end,
    output logic        end_feed       // the order that ends is the trigger's
);

    localparam logic [4:0] COMMITTED = 5'd1, POISON_RULE = 5'd2, POISON_FCS = 5'd3;
    localparam logic [4:0] BAD_TEMPLATE = 5'd11;

    // ------------------------------------------------------------------ the arbitration
    logic waiting;  // a host fire that met a trigger decision

    assign host_fire = (fire_wr || waiting) && !trig_decide;

    // ------------------------------------------------------------------ in flight
    logic       pending;    // an order is between its take and its last beat
    logic       ended;      // its commit is not yet in the risk gate's answer
    logic [5:0] line_left;  // cycles left of the model's time on the line

    wire take = host_take || trig_take;
    wire last = pending && hot_tx_end;

    always_ff @(posedge clk) begin
        waiting <= (fire_wr || waiting) && trig_decide;
        ended   <= last;
        if (line_left != '0) line_left <= line_left - 6'd1;
        if (last) pending <= 1'b0;
        if (take) begin
            end_entry     <= trig_take ? trig_entry : host_entry;
            end_flow      <= trig_take ? trig_flow : host_flow;
            end_sof       <= trig_take ? trig_sof : host_sof;
            end_order_end <= trig_take ? trig_line : host_line;
            line_left     <= trig_take ? trig_line : host_line;
            pending       <= 1'b1;
        end
        if (rst) begin
            waiting   <= 1'b0;
            ended     <= 1'b0;
            pending   <= 1'b0;
            line_left <= '0;
        end
    end

    assign busy = line_left != '0 || pending || ended;

    // ------------------------------------------------------------------ the poison level
    logic feed;    // the order in flight is the trigger's
    logic sent;    // its last beat is taken
    logic seen;    // its frame's verdict has come
    logic bad;     // ... and was bad
    logic failed;  // its rules failed

    wire good      = seen ? !bad : fcs_valid && !fcs_bad;
    wire rule_miss = failed || rules_fail;

    always_ff @(posedge clk) begin
        if (emit_last) sent <= 1'b1;
        if (take) begin
            // a verdict in the take's cycle is this order's own: the frame before it has its
            // verdict long before any of its messages can be taken
            feed      <= trig_take;
            sent      <= 1'b0;
            seen      <= trig_take && fcs_valid;
            bad       <= fcs_bad;
            failed    <= trig_take && rules_fail;
            tx_poison <= trig_take && (rules_fail || !(fcs_valid && !fcs_bad));
        end else if (feed && !sent && !emit_last) begin
            failed    <= rule_miss;
            tx_poison <= rule_miss || !good;
            if (fcs_valid && !seen) begin
                seen <= 1'b1;
                bad  <= fcs_bad;
            end
        end
        if (rst) begin
            feed      <= 1'b0;
            tx_poison <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ the end
    wire no_good_verdict = feed && !(seen && !bad);

    assign end_feed   = feed;
    assign commit     = last && !hot_tx_poisoned;
    assign poison     = last && hot_tx_poisoned;
    assign end_reason = !hot_tx_poisoned ? COMMITTED
                        : feed && failed ? POISON_RULE
                        : no_good_verdict ? POISON_FCS
                        : BAD_TEMPLATE;

endmodule

`default_nettype wire
