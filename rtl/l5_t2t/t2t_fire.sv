// The host fire: a write of fire.entry sends that entry's order through the risk gates, as the
// card model's fire does (sw/hal/mock_t2t.py, docs/t2t.md). No feed message is behind it, so
// there are no rules and no deadline.
//
// The decision is made in the strobe's cycle. The risk gate's reason (the state of the cycle
// before) stops first, with a CAM row that is not valid, or a flow without a header row, ranked as
// BAD_TEMPLATE; then BUSY. A stop is reported at once (stop, stop_*). An order that goes is
// handed to t2t_emit (go_*), takes its flow's bucket token (bucket_take), and commits or is
// poisoned when the MAC takes its last beat (commit or poison, end_*). Both reports can come in
// one cycle: a fire stopped while the last beat leaves.
//
// BUSY lasts for the model's time on the line (order_end), while the emitter is busy, and until 1
// cycle after hot_tx_end. A host frame ahead in the transmit mux, or the MAC's own delays, put
// the real end after order_end, so only one order is in flight and the next fire's gates have seen
// this one's commit.
//
// A header length above 240 bytes is cut to 240, the frame a whole template slot fills, as the
// model sends it; order_end then counts the cut length.
//
// order_end counts from the fire: TX_START (1) + the beat of the last FCS byte after the 8
// preamble bytes. A record's fire offset is 0 and its message fields are 0. The log fills in
// credit (read after the commit) and tcp_seq (the flow's SEQ when the frame starts).
// swap_hold keeps the tables from swapping from the fire's own cycle until the emitter has read
// the last beat.
// An order in flight waits for hot_tx_end with no timeout, so rst must be the same line-side reset
// as the order port's: a reset that abandons the frame there clears the wait here.
// Parameters : F (flows built, up to 16), SLOTS (template slots, up to 64; a power of two)
// Latency    : go 1 cycle after fire_wr, so t2t_emit's beat 0 is valid 2 cycles after it; stop,
//              bucket_take and swap_hold in the strobe's cycle; commit and poison in the
//              hot_tx_end cycle
// Back-press.: none; a fire while busy is stopped as BUSY
// Resources  : about 110 flip-flops, a 32-bit compare and a few adders

`default_nettype none

module t2t_fire #(
    parameter int unsigned F     = 16,
    parameter int unsigned SLOTS = 64,
    localparam int unsigned FW = F > 1 ? $clog2(F) : 1,
    localparam int unsigned SW = $clog2(SLOTS)
) (
    input  wire           clk,
    input  wire           rst,
    input  wire  [63:0]   now,         // the card's cycle count

    // the fire register
    input  wire           fire_wr,
    input  wire  [5:0]    fire_entry,

    // the entry: its risk gate, its live CAM row, and its flow's header row
    input  wire           allow,
    input  wire  [4:0]    reason,
    input  wire           cam_valid,
    input  wire  [3:0]    cam_flow,
    input  wire  [SW-1:0] cam_slot,
    input  wire  [31:0]   len,         // the frame's length without FCS
    input  wire           header_ok,

    // t2t_emit
    input  wire           emit_idle,
    output logic          go,
    output logic [FW-1:0] go_flow,
    output logic [SW-1:0] go_slot,
    output logic [7:0]    go_len,

    // the order port's feedback (nic_port)
    input  wire           hot_tx_end,
    input  wire           hot_tx_poisoned,

    // the flow's token bucket
    output logic          bucket_take,
    output logic [3:0]    bucket_flow,

    // a stopped fire, with now as its start
    output logic          stop,
    output logic [4:0]    stop_reason,
    output logic [5:0]    stop_entry,
    output logic [3:0]    stop_flow,
    output logic [5:0]    stop_order_end,

    // the end of a sent order
    output logic          commit,
    output logic          poison,
    output logic [4:0]    end_reason,
    output logic [5:0]    end_entry,
    output logic [3:0]    end_flow,
    output logic [63:0]   end_sof,
    output logic [5:0]    end_order_end,

    output logic          swap_hold
);

    localparam logic [4:0] NONE = 5'd0, COMMITTED = 5'd1, BUSY = 5'd5, OUTSTANDING = 5'd16;
    localparam logic [4:0] BAD_TEMPLATE = 5'd11, BUCKET = 5'd15, POISON_RATE = 5'd17;
    localparam logic [31:0] MAX_FRAME = 32'd240;
    // 8 preamble and 4 FCS bytes, less 1 for the last byte's place
    localparam logic [7:0] LINE_EXTRA = 8'd11;
    localparam logic [5:0] TX_START = 6'd1;

    logic       pending;    // an order is between its fire and its last beat
    logic       ended;      // its commit is not yet in the risk gate's answer
    logic [5:0] line_left;  // cycles left of the model's time on the line

    wire [7:0] cut_len   = len > MAX_FRAME ? MAX_FRAME[7:0] : len[7:0];
    wire [5:0] order_end = TX_START + 6'((cut_len + LINE_EXTRA) >> 3);

    wire busy = line_left != '0 || !emit_idle || pending || ended;

    // The template check ranks after the card-wide, credit and ownership gates and before the
    // flow's limits, so it replaces only those.
    wire no_template = !cam_valid || !header_ok;
    wire late_gate   = allow || reason == OUTSTANDING || reason == BUCKET || reason == POISON_RATE;

    logic [4:0] verdict;
    always_comb begin
        if (no_template && late_gate) begin
            verdict = BAD_TEMPLATE;
        end else if (!allow) begin
            verdict = reason;
        end else begin
            verdict = busy ? BUSY : NONE;
        end
    end

    wire accept = fire_wr && verdict == NONE;
    wire last   = pending && hot_tx_end;

    always_ff @(posedge clk) begin
        go    <= accept;
        ended <= last;
        if (line_left != '0) line_left <= line_left - 6'd1;
        if (last) pending <= 1'b0;
        if (accept) begin
            go_flow       <= FW'(cam_flow);
            go_slot       <= cam_slot;
            go_len        <= cut_len;
            end_entry     <= fire_entry;
            end_flow      <= cam_flow;
            end_sof       <= now;
            end_order_end <= order_end;
            line_left     <= order_end;
            pending       <= 1'b1;
        end
        if (rst) begin
            go        <= 1'b0;
            ended     <= 1'b0;
            pending   <= 1'b0;
            line_left <= '0;
        end
    end

    assign bucket_take = accept;
    assign bucket_flow = cam_flow;

    assign stop           = fire_wr && verdict != NONE;
    assign stop_reason    = verdict;
    assign stop_entry     = fire_entry;
    assign stop_flow      = cam_flow;
    assign stop_order_end = order_end;

    assign commit     = last && !hot_tx_poisoned;
    assign poison     = last && hot_tx_poisoned;
    // Only the stamper poisons a host fire's frame: a header row that is not of its flow.
    assign end_reason = hot_tx_poisoned ? BAD_TEMPLATE : COMMITTED;

    assign swap_hold = accept || go || !emit_idle;

endmodule

`default_nettype wire
