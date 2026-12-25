// The poison limiter: a token bucket that poisoned hot frames take from (poison_period,
// poison_burst), and the sticky poison_limited flag of risk_status. When the bucket is empty the
// risk gate stops triggers with POISON_RATE, so a bad feed cannot spray poisoned frames.
//
// The flag rises when the gate stops a trigger for POISON_RATE (`stop`), or when a poisoned
// frame leaves the bucket empty, as in the card model (sw/hal/mock_t2t.py). A host write of 1
// (`clear`) lowers it; a rise in the same cycle wins, so no event is lost.
// Parameters : LW (level bits)
// Latency    : tokens as token_bucket; limited 1 cycle after the event
// Back-press.: none
// Resources  : a token_bucket and a flip-flop

`default_nettype none

module poison_limiter #(
    parameter int unsigned LW = 8
) (
    input  wire           clk,
    input  wire           rst,
    input  wire  [31:0]   period,
    input  wire  [LW-1:0] burst,
    input  wire           poison,   // a poisoned hot frame's last beat
    input  wire           stop,     // the gate stopped a trigger for POISON_RATE
    input  wire           clear,
    output logic [LW-1:0] tokens,
    output logic          limited
);

    token_bucket #(.LW(LW)) u_bucket (
        .clk, .rst, .period, .burst, .take(poison), .tokens
    );

    // The bucket is empty after this take: it held one token or none.
    wire emptied = poison && period != 32'd0 && tokens <= LW'(1);

    always_ff @(posedge clk) begin
        if (stop || emptied) begin
            limited <= 1'b1;
        end else if (clear) begin
            limited <= 1'b0;
        end
        if (rst) begin
            limited <= 1'b0;
        end
    end

endmodule

`default_nettype wire
