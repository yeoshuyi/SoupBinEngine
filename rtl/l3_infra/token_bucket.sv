// A token bucket: one token every `period` cycles, up to `burst` tokens; `period` 0 is no limit.
// Each flow has one, so its committed orders stay at or under the exchange's throttle; the poison
// limiter uses another.
//
// `tokens` is the level in this cycle with this cycle's token added: what the risk gate checks.
// `take` uses one (ignored when there is none, or with no limit). The schedule is the card
// model's (sw/hal/mock_t2t.py, Bucket, looked at every cycle): while the bucket is full the next
// token is a whole period away, so a take from a full bucket gets its token back `period` cycles
// later. Lowering `burst` drops the extra tokens at once.
// A new `period` takes effect from the next token, or at once while the bucket is full: the model
// instead recounts the current wait under the new period. The host sets the period while
// configuring, with the buckets full, where the two agree.
// Parameters : LW (level bits)
// Latency    : tokens combinational from the state and burst; a take shows 1 cycle later
// Back-press.: none
// Resources  : LW + 32 flip-flops, a 32-bit down-counter

`default_nettype none

module token_bucket #(
    parameter int unsigned LW = 8
) (
    input  wire           clk,
    input  wire           rst,
    input  wire  [31:0]   period,
    input  wire  [LW-1:0] burst,
    input  wire           take,
    output logic [LW-1:0] tokens
);

    logic [LW-1:0] level;
    logic [31:0]   left;  // cycles until the next token, counting this one
    logic          gain;
    logic [LW:0]   refilled;
    logic          full;

    assign gain     = level < burst && left <= 32'd1;
    assign refilled = {1'b0, level} + {{LW{1'b0}}, gain};
    always_comb begin
        if (period == 32'd0 || refilled >= {1'b0, burst}) begin
            tokens = burst;
        end else begin
            tokens = refilled[LW-1:0];
        end
    end
    assign full = tokens == burst;

    always_ff @(posedge clk) begin
        level <= tokens - LW'(take && period != 32'd0 && tokens != '0);
        left  <= (gain || full) ? period : left - 32'd1;
        if (rst) begin
            level <= burst;
            left  <= period;
        end
    end

endmodule

`default_nettype wire
