// The trigger block's rules table: N rows of 8 words, double-banked in distributed RAM so that the
// whole row of a CAM hit is read in the cycle the hit is known.
//
// Host writes go to the shadow bank and swap makes it live, with no copy (the bank that was live
// becomes the shadow, still holding its image). The host port is in this clock. rule_row is the
// live bank's row at hit_idx, as t2t_rules takes it. masks holds, for every entry at once, the two
// masks of the live row's word 0: bits 4:0 the type mask (the word's bits 4:0: A E C D P), bits
// 6:5 the side mask (bits 9:8: B S). They are copies in registers, written with word 0 and banked
// like the rows, so that each CAM entry's type mask is there before any row is read. A swap must
// not fall between a hit and the last use of its row: the table port swaps between frames.
// The banks keep their contents through rst and live returns to bank 0, as in lut_banked: the
// card's tables must share one reset to stay aligned.
// Parameters : N (rows, a power of two up to 64)
// Latency    : rule_row 0 cycles after hit_idx (asynchronous read); masks 0 cycles; h_rdata 1
//              cycle after h_rd; rule_row and masks show the other bank the cycle after swap
// Back-press.: none
// Resources  : 2 x N x 8 x 32 bits of distributed RAM (two read ports), 2 x N x 7 flip-flops, a
//              256-bit bank mux; OOC at 161.13 MHz: 1,658 LUTs (1,024 as RAM), 936 FF

`default_nettype none

module t2t_rule_tbl #(
    parameter int unsigned N   = 64,
    localparam int unsigned IW = $clog2(N)
) (
    input  wire               clk,
    input  wire               rst,

    // the host's table port
    input  wire               h_wr,
    input  wire  [IW-1:0]     h_row,
    input  wire  [2:0]        h_word,
    input  wire  [31:0]       h_wdata,
    input  wire               h_rd,
    input  wire               h_rd_live,  // read the live bank, not the shadow
    output logic [31:0]       h_rdata,
    input  wire               swap,
    output logic              live,

    // the live bank
    input  wire  [IW-1:0]     hit_idx,
    output logic [7:0][31:0]  rule_row,
    output logic [N-1:0][6:0] masks
);

    logic [7:0][31:0]  hot_row   [2];  // each bank's row at hit_idx
    logic [7:0][31:0]  host_row  [2];  // each bank's row at h_row
    logic [N-1:0][6:0] bank_mask [2];

    // One RAM a word and bank, so a row is read at once. The host's read shares the write address,
    // which keeps each RAM dual-port.
    for (genvar b = 0; b < 2; b++) begin : g_bank
        for (genvar w = 0; w < 8; w++) begin : g_word
            (* ram_style = "distributed" *) logic [31:0] mem [N];

            always_ff @(posedge clk)
                if (h_wr && live != 1'(b) && h_word == 3'(w)) mem[h_row] <= h_wdata;

            assign hot_row[b][w]  = mem[hit_idx];
            assign host_row[b][w] = mem[h_row];
        end
    end

    always_ff @(posedge clk) begin
        if (h_wr && h_word == 3'd0) bank_mask[!live][h_row] <= {h_wdata[9:8], h_wdata[4:0]};
        if (h_rd) h_rdata <= host_row[h_rd_live ? live : !live][h_word];
        if (swap) live <= !live;
        if (rst) live <= 1'b0;
    end

    assign rule_row = hot_row[live];
    assign masks    = bank_mask[live];

endmodule

`default_nettype wire
