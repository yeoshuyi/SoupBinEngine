// lo <= x <= hi, signed or unsigned, as a rule's price and quantity bounds are checked
// (Rule.passes in sw/hal/t2t.py). lo above hi passes nothing. Not wired into t2t_top yet: the
// feed trigger will use it through t2t_rules.
//
// Parameters : WIDTH (bits of x, lo and hi), SIGNED (1: two's complement compare, 0: unsigned)
// Latency    : 1 cycle: in_range is that of the x, lo and hi of the cycle before
// Back-press.: none; a new compare every cycle
// Resources  : OOC at 161.13 MHz, WIDTH 32 unsigned: WNS 4.45 ns, 33 LUTs, 1 FF

`default_nettype none

module range_cmp #(
    parameter int unsigned WIDTH  = 32,
    parameter bit          SIGNED = 1'b0
) (
    input  wire              clk,
    input  wire  [WIDTH-1:0] x,
    input  wire  [WIDTH-1:0] lo,
    input  wire  [WIDTH-1:0] hi,
    output logic             in_range
);

    logic at_least, at_most;

    if (SIGNED) begin : g_signed
        assign at_least = $signed(x) >= $signed(lo);
        assign at_most  = $signed(x) <= $signed(hi);
    end else begin : g_unsigned
        assign at_least = x >= lo;
        assign at_most  = x <= hi;
    end

    always_ff @(posedge clk) in_range <= at_least && at_most;

endmodule

`default_nettype wire
