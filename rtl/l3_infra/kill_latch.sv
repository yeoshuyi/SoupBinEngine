// The card's KILL: once set it stays set, through anything but a deliberate clear. While killed,
// nothing triggers (the risk gate reads `killed`).
//
// A write of the kill register (`wr`, with the register's write-only fields held beside it) sets
// the latch with `set`, and clears it only with `clear` and `key` equal to KEY in the same write.
// A write with both set and clear leaves it set: a stuck or confused host can only kill. Reset
// clears it, as the card model starts unkilled.
// Parameters : KEY (the clear key, 0xC1EA as in csr/t2t.yaml)
// Latency    : killed changes 1 cycle after the write's strobe
// Back-press.: none
// Resources  : 1 flip-flop and a 16-bit compare

`default_nettype none

module kill_latch #(
    parameter logic [15:0] KEY = 16'hC1EA
) (
    input  wire        clk,
    input  wire        rst,
    input  wire        wr,
    input  wire        set,
    input  wire        clear,
    input  wire [15:0] key,
    output logic       killed
);

    always_ff @(posedge clk) begin
        if (wr && set) begin
            killed <= 1'b1;
        end else if (wr && clear && key == KEY) begin
            killed <= 1'b0;
        end
        if (rst) begin
            killed <= 1'b0;
        end
    end

endmodule

`default_nettype wire
