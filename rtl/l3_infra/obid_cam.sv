// The CAM of armed Order Book IDs: N register entries, each compared byte by byte as the ID's
// bytes arrive, so the hit is known one cycle after the ID's last byte.
//
// The ID's bytes come as for cam_entry. An entry is two words, as in the host's table: word 0 is
// the Order Book ID; word 1 holds valid (bit 31), the flow (bits 11:8) and the template slot (bits
// 5:0). take[i], sampled in the in_last cycle, says entry i's rule takes this message's type (the
// type byte comes before the ID). The hit is the lowest valid entry that holds the ID and takes the
// type, with its flow and slot, so one book can have an entry per message type. The host refuses
// two entries for one book whose rules take the same type: the second could never fire on it.
// The entries are double-banked in registers: host writes go to the shadow bank and swap makes it
// live, with no copy (the bank that was live becomes the shadow, still holding its image). The
// host port is in this clock; the card's table port does the crossing, and times swap between
// frames for every banked table at once, so no ID straddles a swap. A swap in an ID's in_last
// cycle is safe: the hit's flow and slot come from the bank that ID was compared with.
// live_valid, live_flow and live_slot show the live bank's rows, for a lookup by entry number with
// no search (a host fire). They change in the cycle after swap.
// The banks keep their contents through rst and live returns to bank 0, as in lut_banked: the
// card's tables must share one reset to stay aligned.
// Parameters : N (entries, up to 64)
// Latency    : hit (and match) 1 cycle after the in_last cycle; h_rdata 1 cycle after h_rd; the
//              live_ outputs 0 cycles (from the banks, through the bank mux)
// Back-press.: none
// Resources  : 2 x N x 43 flip-flops, N cam_entry, a 43-bit bank mux and a 10-bit hit-field
//              mux per entry, an N-way lowest-bit select (5,265 LUTs, 5,951 FFs at N 64)

`default_nettype none

module obid_cam #(
    parameter int unsigned N  = 64,
    localparam int unsigned IW = N > 1 ? $clog2(N) : 1
) (
    input  wire           clk,
    input  wire           rst,

    // the ID's bytes
    input  wire           in_valid,
    input  wire           in_first,
    input  wire           in_last,
    input  wire  [3:0]    in_mask,
    input  wire  [31:0]   in_word,
    input  wire  [N-1:0]  take,

    output logic [N-1:0]  match,     // every entry that matched
    output logic          hit,
    output logic [IW-1:0] hit_idx,   // the lowest of them
    output logic [3:0]    hit_flow,
    output logic [5:0]    hit_slot,

    // the live bank's rows
    output logic [N-1:0]      live_valid,
    output logic [N-1:0][3:0] live_flow,
    output logic [N-1:0][5:0] live_slot,

    // the host's table port, in this clock
    input  wire           h_wr,
    input  wire  [IW-1:0] h_row,
    input  wire           h_word,
    input  wire  [31:0]   h_wdata,
    input  wire           h_rd,
    input  wire           h_rd_live,  // read the live bank, not the shadow
    output logic [31:0]   h_rdata,
    input  wire           swap,
    output logic          live
);

    typedef struct packed {
        logic [31:0] obid;
        logic        valid;
        logic [3:0]  flow;
        logic [5:0]  slot;
    } entry_t;

    entry_t bank [2][N];

    // ------------------------------------------------------------------ host side
    function automatic logic [31:0] word_of(entry_t e, logic w);
        return w ? {e.valid, 19'b0, e.flow, 2'b0, e.slot} : e.obid;
    endfunction

    always_ff @(posedge clk) begin
        if (h_wr) begin
            if (h_word) begin
                bank[!live][h_row].valid <= h_wdata[31];
                bank[!live][h_row].flow  <= h_wdata[11:8];
                bank[!live][h_row].slot  <= h_wdata[5:0];
            end else begin
                bank[!live][h_row].obid <= h_wdata;
            end
        end
        if (h_rd) h_rdata <= word_of(bank[h_rd_live ? live : !live][h_row], h_word);
        if (swap) live <= !live;
        if (rst) live <= 1'b0;
    end

    // ------------------------------------------------------------------ the compare
    entry_t cur [N];
    logic   hit_bank;  // the bank the last ID was compared with, for its flow and slot

    always_ff @(posedge clk) if (in_valid && in_last) hit_bank <= live;

    for (genvar i = 0; i < N; i++) begin : g_entry
        assign cur[i] = bank[live][i];
        assign live_valid[i] = cur[i].valid;
        assign live_flow[i]  = cur[i].flow;
        assign live_slot[i]  = cur[i].slot;
        cam_entry u_entry (
            .clk, .rst, .in_valid, .in_first, .in_last, .in_mask, .in_word,
            .key(cur[i].obid), .key_valid(cur[i].valid && take[i]), .match(match[i])
        );
    end

    // The lowest entry that matched: match & -match keeps only the lowest set bit (on the carry
    // chain, faster than a priority scan), so an OR of the fields it selects is that entry's.
    wire [N-1:0] lowest = match & (~match + 1'b1);
    always_comb begin
        hit_idx  = '0;
        hit_flow = '0;
        hit_slot = '0;
        for (int i = 0; i < N; i++) begin
            if (lowest[i]) begin
                hit_idx  |= IW'(i);
                hit_flow |= bank[hit_bank][i].flow;
                hit_slot |= bank[hit_bank][i].slot;
            end
        end
    end

    assign hit = |match;

endmodule

`default_nettype wire
