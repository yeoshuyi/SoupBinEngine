// The retransmit ring: a copy of every frame the card commits on a flow it owns that takes sequence
// space, as it leaves the stamper (without FCS or MAC padding), so the host can send it again.
//
// The ring watches the stamper's output beats (s_*) and flow_table's end of frame: frm_end, on the
// last beat of a tracked frame, with frm_commit, frm_seq_adv, the frame's flow (frm_flow) and from0
// (the card sent it itself). The inputs are registered once, so the ring adds only flip-flop loads
// to the stamper's nets. A frame's words are written into slot head % SLOTS as they pass, words 1
// up, little-endian. If the frame commits with frm_seq_adv != 0, word 0 gets
// {hot [24], flow [19:16], length [15:0]} and head steps; otherwise head stays and the next frame
// overwrites the slot. A frame too long for a slot ((SLOT_WORDS - 1) x 8 bytes) is not kept, and
// oversize counts it if it would have been. The slot at head % SLOTS is always being written over,
// so a reader may only take the SLOTS - 1 newest; bytes past a frame's length are undefined.
// Frames need at least one cycle without a transfer between them, which the MAC always gives: the
// header word takes the write port in the cycle after the last data word.
// rst (a reset of the line side) abandons the frame in progress, which is not kept. A frame that
// has ended is kept as the flow table commits it, even if rst comes before its header is written:
// the table has moved the flow's SEQ past it, so the host may need to resend it. Only ring_rst
// clears head and oversize, and the RAM is never cleared.
// Parameters : SLOTS (a power of 2), SLOT_WORDS (8-byte words per slot, a power of 2)
// Latency    : head steps 2 clock edges after the edge that takes a kept frame's last beat, with the
//              header word written on that same edge; oversize steps 1 edge after it; rd_data is
//              2 cycles after rd_en
// Back-press.: none; the stream is only watched
// Resources  : SLOTS x SLOT_WORDS x 64 bits of UltraRAM, about 70 LUTs and 180 flip-flops

`default_nettype none

module retx_ring #(
    parameter int unsigned SLOTS      = flow_pkg::RETX_SLOTS,
    parameter int unsigned SLOT_WORDS = flow_pkg::RETX_SLOT_WORDS,
    localparam int unsigned SW = $clog2(SLOTS),
    localparam int unsigned WW = $clog2(SLOT_WORDS),
    localparam int unsigned AW = SW + WW
) (
    input  wire              clk,
    input  wire              rst,
    input  wire              ring_rst,

    input  wire  [63:0]      s_tdata,
    input  wire  [7:0]       s_tkeep,
    input  wire              s_tvalid,
    input  wire              s_tready,
    input  wire              s_tlast,
    input  wire              from0,
    input  wire              frm_end,
    input  wire              frm_commit,
    input  wire  [15:0]      frm_seq_adv,
    input  wire  [3:0]       frm_flow,

    output logic [31:0]      head,
    output logic [31:0]      oversize,

    input  wire              rd_en,
    input  wire  [AW-1:0]    rd_addr,
    output logic [63:0]      rd_data
);

    if (SLOTS < 2 || (SLOTS & (SLOTS - 1)) != 0 || (SLOT_WORDS & (SLOT_WORDS - 1)) != 0
        || SLOT_WORDS < 2) begin : g_bad
        $error("retx_ring: SLOTS and SLOT_WORDS must be powers of 2");
    end

    localparam logic [WW-1:0] TOO_LONG = '1;  // the beat count of a frame past its slot

    // ------------------------------------------------------------------ the inputs, registered
    logic [63:0] data_q;
    logic [7:0]  keep_q;
    logic        valid_q, ready_q, last_q, from0_q, end_q, commit_q, rst_q;
    logic [15:0] adv_q;
    logic [3:0]  flow_q;

    always_ff @(posedge clk) begin
        data_q   <= s_tdata;
        keep_q   <= s_tkeep;
        valid_q  <= s_tvalid;
        ready_q  <= s_tready;
        last_q   <= s_tlast;
        from0_q  <= from0;
        end_q    <= frm_end;
        commit_q <= frm_commit;
        adv_q    <= frm_seq_adv;
        flow_q   <= frm_flow;
        rst_q    <= rst;
        if (ring_rst) begin
            valid_q <= 1'b0;
            end_q   <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ the frame
    logic [WW-1:0] beat;     // beats taken of the frame, up to TOO_LONG
    logic          pending;  // the header word goes in next
    logic [63:0]   header;

    wire take = valid_q && ready_q;
    wire fits = beat != TOO_LONG;
    wire kept = end_q && commit_q && adv_q != 16'd0;
    wire put  = pending && !ring_rst;

    always_ff @(posedge clk) begin
        if (take) beat <= last_q ? '0 : fits ? beat + 1'b1 : beat;
        pending <= kept && fits;
        header  <= {39'd0, from0_q, 4'd0, flow_q, 16'({beat, 3'b000}) + 16'($countones(keep_q))};
        if (put) head <= head + 32'd1;
        if (kept && !fits) oversize <= oversize + 32'd1;
        // rst lines up with the registered beats: the frame it abandons is the one in them.
        if (rst_q && !kept) beat <= '0;
        if (ring_rst) begin
            beat    <= '0;
            pending <= 1'b0;
        end
        if (ring_rst) begin
            head     <= '0;
            oversize <= '0;
        end
    end

    // ------------------------------------------------------------------ the RAM
    ram_sdp #(.W(64), .DEPTH(SLOTS * SLOT_WORDS), .STYLE("ultra"), .OUT_REG(1'b1)) ram_i (
        .clk(clk),
        .wr_en(put || (take && fits)),
        .wr_addr({head[SW-1:0], put ? WW'(0) : WW'(beat + 1'b1)}),
        .wr_data(put ? header : data_q),
        .rd_en(rd_en), .rd_addr(rd_addr), .rd_data(rd_data)
    );

endmodule

`default_nettype wire
