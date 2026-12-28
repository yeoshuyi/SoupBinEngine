// The flow header rows of the trigger's order frames: F rows of 13 words, double-banked in
// registers so that every flow's length and the selected flow's first bytes are there at once.
//
// A row is the host's header_words: words 0 to 11 are the frame's first 48 bytes (the first byte
// in the low bits), word 12 the frame's length without FCS. Host writes go to the shadow bank and
// swap makes it live, with no copy (the bank that was live becomes the shadow, still holding its
// image). The host port is in this clock; h_row must be below F and h_word below 13.
// header_ok says the flow has a row an order can use: a length above the 48 header bytes.
// head is the sel flow's first 48 bytes as six 64-bit beats (beat k is words 2k and 2k+1), for
// the emitter to stream from the bank it started on. Only head follows head_shadow.
// The banks keep their contents through rst and live returns to bank 0, as in lut_banked: the
// card's tables must share one reset to stay aligned.
// Parameters : F (flows, up to 16)
// Latency    : h_rdata 1 cycle after h_rd; len, header_ok and head 0 cycles (combinational from
//              the banks and sel)
// Back-press.: none
// Resources  : 2 x F x 416 flip-flops, a 2F x 13 to 1 read mux of 32 bits, F comparators

`default_nettype none

module t2t_hdr_regs #(
    parameter int unsigned F  = 16,
    localparam int unsigned FW = F > 1 ? $clog2(F) : 1
) (
    input  wire                 clk,
    input  wire                 rst,

    // the host's table port
    input  wire                 h_wr,
    input  wire  [FW-1:0]       h_row,
    input  wire  [3:0]          h_word,
    input  wire  [31:0]         h_wdata,
    input  wire                 h_rd,
    input  wire                 h_rd_live,  // read the live bank, not the shadow
    output logic [31:0]         h_rdata,
    input  wire                 swap,
    output logic                live,

    // the live bank
    output logic [F-1:0][31:0]  len,
    output logic [F-1:0]        header_ok,
    input  wire                 head_shadow,
    input  wire  [FW-1:0]       sel,
    output logic [5:0][63:0]    head
);

    localparam int unsigned WORDS = 13;
    localparam int unsigned LEN_WORD = 12;
    localparam logic [31:0] HEADER_BYTES = 32'd48;

    logic [31:0] bank [2][F][WORDS];

    always_ff @(posedge clk) begin
        if (h_wr) bank[!live][h_row][h_word] <= h_wdata;
        if (h_rd) h_rdata <= bank[h_rd_live ? live : !live][h_row][h_word];
        if (swap) live <= !live;
        if (rst) live <= 1'b0;
    end

    for (genvar f = 0; f < F; f++) begin : g_flow
        assign len[f]       = bank[live][f][LEN_WORD];
        assign header_ok[f] = len[f] > HEADER_BYTES;
    end

    wire head_bank = live ^ head_shadow;
    for (genvar k = 0; k < 6; k++) begin : g_beat
        assign head[k] = {bank[head_bank][sel][2*k+1], bank[head_bank][sel][2*k]};
    end

endmodule

`default_nettype wire
