// The host heartbeat watchdog: if the host stops kicking for `timeout` cycles, the card stops
// trading (every entry is disarmed and triggers stop until the next kick).
//
// `kick` (the hb register's kick, with its write strobe) and `restart` (a write of hb_timeout,
// even of the same value) both start the count again. The watchdog expires in the cycle `timeout`
// cycles after the last of them: `expire` is high for that one cycle, the disarm event, and
// `expired` from that cycle until the next kick. A restart without a kick leaves an expired
// watchdog expired, as in the card model. `timeout` 0 turns it off; turning it on again is a
// write, so the count restarts then.
// Within a cycle the card model looks at the timer before it takes a write, so the compare uses
// the timeout of the cycle before: a restart in the cycle the old timeout runs out still lets
// that expiry through, and so does a kick. The compare is `>=`, as the model's is, though every
// timeout change comes with a restart. The count wraps after 2^32 cycles; with the watchdog on,
// it expires long before.
// Parameters : none
// Latency    : expire combinational from the count, `timeout` cycles after kick or restart
// Back-press.: none
// Resources  : a 32-bit counter, a 32-bit register and compare, 1 flip-flop

`default_nettype none

module hb_watchdog (
    input  wire        clk,
    input  wire        rst,
    input  wire        kick,
    input  wire        restart,
    input  wire [31:0] timeout,
    output logic       expire,
    output logic       expired
);

    logic [31:0] elapsed;  // cycles since the last kick or restart
    logic        expired_q;
    logic [31:0] timeout_q;  // differs from timeout only in the cycle of a write

    assign expire  = timeout_q != 32'd0 && !expired_q && elapsed >= timeout_q;
    assign expired = expired_q || expire;

    always_ff @(posedge clk) begin
        timeout_q <= timeout;
        elapsed <= (kick || restart) ? 32'd1 : elapsed + 32'd1;
        if (kick) begin
            expired_q <= 1'b0;
        end else if (expire) begin
            expired_q <= 1'b1;
        end
        if (rst) begin
            elapsed   <= 32'd0;
            expired_q <= 1'b0;
            timeout_q <= 32'd0;
        end
    end

endmodule

`default_nettype wire
