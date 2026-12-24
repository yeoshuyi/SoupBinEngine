// Simple dual-port RAM in one clock: one write port, one registered read port.
//
// For the hot path's tables, which live in the datapath clock. One clock lets the table sit in
// UltraRAM, which has no second clock. Reading an address in the cycle it is written gives the
// old data.
// Parameters : W (bits per word), DEPTH (words), STYLE ("block", "ultra" or "distributed"),
//              OUT_REG (1: a second output register, for UltraRAM or long routes)
// Latency    : rd_data 1 + OUT_REG cycles after rd_en
// Back-press.: none
// Resources  : DEPTH x W bits of the chosen RAM, plus W flip-flops with OUT_REG

`default_nettype none

module ram_sdp #(
    parameter int unsigned W       = 64,
    parameter int unsigned DEPTH   = 1024,
    parameter string       STYLE   = "block",
    parameter bit          OUT_REG = 1'b0
) (
    input  wire                      clk,
    input  wire                      wr_en,
    input  wire  [$clog2(DEPTH)-1:0] wr_addr,
    input  wire  [W-1:0]             wr_data,
    input  wire                      rd_en,
    input  wire  [$clog2(DEPTH)-1:0] rd_addr,
    output logic [W-1:0]             rd_data
);

    logic [W-1:0] word;

    // One body per style: ram_style takes a constant, not a parameter.
    if (STYLE == "ultra") begin : g_ultra
        (* ram_style = "ultra" *) logic [W-1:0] mem [DEPTH];
        always_ff @(posedge clk) begin
            if (wr_en) mem[wr_addr] <= wr_data;
            if (rd_en) word <= mem[rd_addr];
        end
    end else if (STYLE == "distributed") begin : g_distributed
        (* ram_style = "distributed" *) logic [W-1:0] mem [DEPTH];
        always_ff @(posedge clk) begin
            if (wr_en) mem[wr_addr] <= wr_data;
            if (rd_en) word <= mem[rd_addr];
        end
    end else if (STYLE == "block") begin : g_block
        (* ram_style = "block" *) logic [W-1:0] mem [DEPTH];
        always_ff @(posedge clk) begin
            if (wr_en) mem[wr_addr] <= wr_data;
            if (rd_en) word <= mem[rd_addr];
        end
    end else begin : g_bad_style
        $error("ram_sdp: STYLE must be \"block\", \"ultra\" or \"distributed\"");
    end

    if (OUT_REG) begin : g_out_reg
        always_ff @(posedge clk) rd_data <= word;
    end else begin : g_out_direct
        assign rd_data = word;
    end

endmodule

`default_nettype wire
