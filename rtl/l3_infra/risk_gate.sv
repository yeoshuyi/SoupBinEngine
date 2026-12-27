// The risk gate: whether each CAM entry may fire, worked out every cycle ahead of fire, so at
// fire it is one lookup by the matched entry. The first gate that applies gives the reason, in
// the card model's order (GATES in sw/hal/mock_t2t.py, docs/t2t.md):
//   KILL, WATCHDOG, DISARMED (arm_all clear), NO_CREDIT, NOT_OWNED (the flow is not the card's,
//   or not built), BAD_TEMPLATE (no header row), OUTSTANDING (max_outstanding reached; 0 is no
//   cap), BUCKET (the flow's bucket is empty), POISON_RATE (the poison limiter is empty).
// A bucket or limiter with period 0 never stops. The line's gates (rules, busy, deadline) are
// the trigger's, at fire.
//
// The decision is registered, so at fire it reflects the cycle before: the model checks these
// gates at fire - 1 too. The flow's bucket takes its token at fire, from the registered allow,
// so the take never waits on this cycle's tokens. reasons gives every entry's answer at once, for a
// caller that picks an entry itself (the feed trigger); reason and allow are the one of sel.
// Parameters : N (entries, up to 64), F (flows built, up to 16), CW (credit bits), LW (level bits)
// Latency    : allow and reason for `sel` combinational from registers (the state of the cycle
//              before); reasons straight from registers
// Back-press.: none
// Resources  : N x 5 flip-flops, a compare and a few gates per flow

`default_nettype none

module risk_gate #(
    parameter int unsigned N  = 64,
    parameter int unsigned F  = 16,
    parameter int unsigned CW = 8,
    parameter int unsigned LW = 8
) (
    input  wire                  clk,
    input  wire                  rst,

    input  wire                  killed,
    input  wire                  expired,        // the watchdog, until the next kick
    input  wire                  arm_all,
    input  wire  [N-1:0][CW-1:0] credits,
    input  wire  [N-1:0][3:0]    cam_flow,       // the live CAM bank
    input  wire  [F-1:0]         owned,
    input  wire  [F-1:0]         header_ok,      // the flow's header row is there
    input  wire  [F-1:0][7:0]    outstanding,
    input  wire  [7:0]           max_outstanding,
    input  wire                  bucket_on,      // bucket_period is not 0
    input  wire  [F-1:0][LW-1:0] tokens,
    input  wire                  poison_on,      // poison_period is not 0
    input  wire  [LW-1:0]        poison_tokens,

    input  wire  [5:0]           sel,            // the matched entry
    output logic                 allow,
    output logic [4:0]           reason,         // the stopping gate, 0 when allowed
    output logic [N-1:0][4:0]    reasons         // every entry's, as reason is for sel
);

    localparam logic [4:0] NONE = 5'd0, NO_CREDIT = 5'd6, KILL = 5'd7, DISARMED = 5'd8;
    localparam logic [4:0] NOT_OWNED = 5'd10, BAD_TEMPLATE = 5'd11, WATCHDOG = 5'd14;
    localparam logic [4:0] BUCKET = 5'd15, OUTSTANDING = 5'd16, POISON_RATE = 5'd17;

    if (N < 1 || N > 64 || F < 1 || F > 16) begin : g_bad
        $error("risk_gate: N must be 1..64 and F 1..16");
    end

    // The card-wide gates, and each flow's: the flow gates come after NO_CREDIT, the entry's own.
    logic [4:0] card_stop;
    always_comb begin
        card_stop = killed ? KILL : expired ? WATCHDOG : !arm_all ? DISARMED : NONE;
    end

    logic [15:0][4:0] flow_stop;  // flows past F are not built
    always_comb begin
        for (int f = 0; f < 16; f++) begin
            flow_stop[f] = NOT_OWNED;
        end
        for (int f = 0; f < F; f++) begin
            if (!owned[f]) begin
                flow_stop[f] = NOT_OWNED;
            end else if (!header_ok[f]) begin
                flow_stop[f] = BAD_TEMPLATE;
            end else if (max_outstanding != 8'd0 && outstanding[f] >= max_outstanding) begin
                flow_stop[f] = OUTSTANDING;
            end else if (bucket_on && tokens[f] == '0) begin
                flow_stop[f] = BUCKET;
            end else if (poison_on && poison_tokens == '0) begin
                flow_stop[f] = POISON_RATE;
            end else begin
                flow_stop[f] = NONE;
            end
        end
    end

    logic [N-1:0][4:0] stop_q;
    assign reasons = stop_q;

    always_ff @(posedge clk) begin
        for (int e = 0; e < N; e++) begin
            stop_q[e] <= card_stop != NONE    ? card_stop
                       : credits[e] == '0     ? NO_CREDIT
                       : flow_stop[cam_flow[e]];
        end
        if (rst) begin
            stop_q <= {N{NO_CREDIT}};  // credits come up 0
        end
    end

    always_comb begin
        reason = 32'(sel) < N ? stop_q[sel] : NO_CREDIT;  // an entry not built has none
        allow  = reason == NONE;
    end

endmodule

`default_nettype wire
