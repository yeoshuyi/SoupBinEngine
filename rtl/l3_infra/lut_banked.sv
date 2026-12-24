// A table in two banks: the hot path reads the live one, the host fills the other and swaps.
//
// The host side runs one command at a time in its own clock: write a word of the shadow bank,
// read a word of either bank, or swap. Its fields need only be valid in the cycle of h_go.
// Commands cross into the datapath clock through cdc_cmd, so both banks live in that clock (each
// its own ram_sdp, which may be UltraRAM). A swap waits for swap_ok, which the hot path raises
// between frames, so no frame reads from two banks. Nothing is copied on a swap: the bank that was
// live becomes the shadow with its old contents, and the host writes a whole image before each
// swap. Tables that must change together need one swap for all of them, not a command each, or
// a frame could see one table's new image with another's old one.
// The hot path owns the live bank's read port. A host read of the live bank takes a cycle in
// which rd_en is low, and holds the command channel (swaps included) until it gets one, so the
// hot path must leave gaps, as it does between frames. A host read of the shadow bank and every
// host write use the shadow bank's ports, which the hot path never touches.
// rd_data is valid exactly 1 + OUT_REG cycles after rd_en and may change in any other cycle.
// Parameters : W (bits per word), DEPTH (words per bank), STYLE (ram_sdp's), OUT_REG (ram_sdp's)
// Latency    : rd_data 1 + OUT_REG cycles after rd_en. For a write, h_busy reads low 4 to 5 clk
//              cycles plus 3 to 4 h_clk cycles after the h_clk edge that takes h_go; a read of
//              the live bank adds its wait for a free cycle, and a swap its wait for swap_ok
// Back-press.: h_busy (h_go while busy is dropped and counted in h_lost)
// Resources  : 2 x DEPTH x W bits of RAM, about 4W + 65 flip-flops (321 at W 64, DEPTH 64)

`default_nettype none

module lut_banked #(
    parameter int unsigned W       = 64,
    parameter int unsigned DEPTH   = 64,
    parameter string       STYLE   = "block",
    parameter bit          OUT_REG = 1'b0,
    localparam int unsigned AW     = $clog2(DEPTH)
) (
    // datapath clock: the hot path
    input  wire           clk,
    input  wire           rst,
    input  wire           rd_en,
    input  wire  [AW-1:0] rd_addr,
    output logic [W-1:0]  rd_data,
    input  wire           swap_ok,   // between frames: a swap may happen in this cycle
    output logic          live,      // the bank the hot path reads
    output logic          swapped,   // one cycle: live changed

    // host clock: one command at a time
    input  wire           h_clk,
    input  wire           h_rst,
    input  wire           h_go,
    input  wire  [1:0]    h_op,      // lut_banked_pkg::op_e
    input  wire  [AW-1:0] h_addr,
    input  wire  [W-1:0]  h_wdata,
    output logic          h_busy,
    output logic [W-1:0]  h_rdata,   // a read's word, held until the next command ends
    output logic          h_live,    // live, as of the last command's end
    output logic [31:0]   h_lost
);

    import lut_banked_pkg::*;

    localparam int unsigned LAT = 1 + int'(OUT_REG);
    localparam int unsigned CW  = 2 + AW + W;

    // ------------------------------------------------------------------ clock crossing
    logic          c_valid, c_done;
    logic [CW-1:0] c_cmd, h_cmd;
    logic [W:0]    c_result;

    // cdc_cmd samples its command bus cycles after src_go: hold it here, so the host's fields
    // need only be valid with h_go
    always_ff @(posedge h_clk) if (h_go && !h_busy) h_cmd <= {h_op, h_addr, h_wdata};

    cdc_cmd #(.W(CW), .RW(W + 1)) u_cdc (
        .src_clk(h_clk), .src_rst(h_rst), .src_go(h_go), .src_cmd(h_cmd),
        .src_busy(h_busy), .src_result({h_live, h_rdata}), .src_lost(h_lost),
        .dst_clk(clk), .dst_rst(rst), .dst_valid(c_valid), .dst_cmd(c_cmd),
        .dst_done(c_done), .dst_result(c_result)
    );

    // ------------------------------------------------------------------ host commands, datapath side
    // cdc_cmd holds dst_cmd until the next command, so it is decoded in place
    op_e           op;
    logic [AW-1:0] addr;
    logic [W-1:0]  wdata;
    assign {op, addr, wdata} = {op_e'(c_cmd[CW-1 -: 2]), c_cmd[W +: AW], c_cmd[W-1:0]};

    logic          pending;            // a command waits for its turn
    logic [LAT-1:0] reading;           // a host read in flight, one bit per cycle of latency
    logic          read_bank;          // the bank that read went to

    wire  hit_live   = op == OP_READ_LIVE;
    // the live bank's read port is the hot path's unless it is idle this cycle
    wire  can_read   = !hit_live || !rd_en;
    wire  issue_read = pending && (op == OP_READ_SHADOW || hit_live) && can_read;
    wire  do_write   = pending && op == OP_WRITE;
    wire  do_swap    = pending && op == OP_SWAP && swap_ok;

    always_ff @(posedge clk) begin
        swapped <= 1'b0;
        if (c_valid) pending <= 1'b1;
        if (issue_read) begin
            pending   <= 1'b0;
            read_bank <= hit_live ? live : !live;
        end
        if (do_write) pending <= 1'b0;
        if (do_swap) begin
            pending <= 1'b0;
            live    <= !live;
            swapped <= 1'b1;
        end
        if (rst) begin
            pending <= 1'b0;
            live    <= 1'b0;
            swapped <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ the banks
    logic [W-1:0] word [2];

    for (genvar b = 0; b < 2; b++) begin : g_bank
        wire is_live = live == 1'(b);
        wire host_rd = issue_read && (hit_live ? is_live : !is_live);
        ram_sdp #(.W(W), .DEPTH(DEPTH), .STYLE(STYLE), .OUT_REG(OUT_REG)) u_ram (
            .clk(clk),
            .wr_en(do_write && !is_live), .wr_addr(addr), .wr_data(wdata),
            .rd_en(host_rd || (rd_en && is_live)),
            .rd_addr(host_rd ? addr : rd_addr),
            .rd_data(word[b])
        );
    end

    // each read's bank travels with it, so a read just before a swap still comes from its bank
    logic [LAT-1:0] rd_bank;
    always_ff @(posedge clk) begin
        rd_bank[0] <= live;
        reading[0] <= issue_read && !rst;
        for (int i = 1; i < LAT; i++) begin
            rd_bank[i] <= rd_bank[i-1];
            reading[i] <= reading[i-1] && !rst;
        end
    end
    assign rd_data = word[rd_bank[LAT-1]];

    // a host read answers when its word is out; a write or a swap answers in its cycle
    assign c_done   = reading[LAT-1] || do_write || do_swap;
    assign c_result = {live ^ do_swap, word[read_bank]};

endmodule

`default_nettype wire
