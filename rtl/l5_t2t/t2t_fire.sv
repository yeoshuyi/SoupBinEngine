// The host fire: a write of fire.entry sends that entry's order through the risk gates, as the
// card model's fire does (sw/hal/mock_t2t.py, docs/t2t.md). No feed message is behind it, so
// there are no rules and no deadline.
//
// The decision is made in the fire strobe's cycle (t2t_inflight gives the strobe, a cycle later
// if the trigger decides in the write's own). The risk gate's reason (the state of the cycle
// before) stops first, with a CAM row that is not valid, or a flow without a header row, ranked as
// BAD_TEMPLATE; then BUSY, from t2t_inflight. A stop is reported at once (stop, stop_*). An order
// that goes is handed to t2t_emit (go_*) and to t2t_inflight (bucket_take, order_end), and takes
// its flow's bucket token. t2t_inflight ends it: commit, or poison, which for a host fire only the
// stamper can do (a header row that is not of its flow).
//
// A header length above 240 bytes is cut to 240, the frame a whole template slot fills, as the
// model does; order_end then counts the cut length.
//
// order_end counts from the fire: TX_START (1) + the beat of the last FCS byte after the 8
// preamble bytes. A record's fire offset is 0 and its message fields are 0. The log fills in
// credit (read after the commit) and tcp_seq (the flow's SEQ when the frame starts).
// swap_hold keeps the tables from swapping from the fire's own cycle until the emitter has read
// the last beat.
// Parameters : F (flows built, up to 16), SLOTS (template slots, up to 64; a power of two)
// Latency    : go 1 cycle after fire_wr, with t2t_emit's beat 0 valid in the same cycle; stop,
//              bucket_take and swap_hold in the strobe's cycle
// Back-press.: none; a fire while busy is stopped as BUSY
// Resources  : about 20 flip-flops, a compare and a few adders

`default_nettype none

module t2t_fire #(
    parameter int unsigned F     = 16,
    parameter int unsigned SLOTS = 64,
    localparam int unsigned FW = F > 1 ? $clog2(F) : 1,
    localparam int unsigned SW = $clog2(SLOTS)
) (
    input  wire           clk,
    input  wire           rst,

    // the fire register, through t2t_inflight's arbitration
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

    input  wire           busy,        // t2t_inflight

    // t2t_emit
    input  wire           emit_idle,
    output logic          go,
    output logic [FW-1:0] go_flow,
    output logic [SW-1:0] go_slot,
    output logic [7:0]    go_len,

    // the flow's token bucket
    output logic          bucket_take,
    output logic [3:0]    bucket_flow,

    // a stopped fire
    output logic          stop,
    output logic [4:0]    stop_reason,
    output logic [5:0]    stop_entry,
    output logic [3:0]    stop_flow,
    output logic [5:0]    order_end,   // the fired entry's, stopped or taken

    output logic          swap_hold
);

    localparam logic [4:0] NONE = 5'd0, BUSY = 5'd5, OUTSTANDING = 5'd16;
    localparam logic [4:0] BAD_TEMPLATE = 5'd11, BUCKET = 5'd15, POISON_RATE = 5'd17;
    localparam logic [31:0] MAX_FRAME = 32'd240;
    // 8 preamble and 4 FCS bytes, less 1 for the last byte's place
    localparam logic [7:0] LINE_EXTRA = 8'd11;
    localparam logic [5:0] TX_START = 6'd1;

    wire [7:0] cut_len   = len > MAX_FRAME ? MAX_FRAME[7:0] : len[7:0];
    assign order_end = TX_START + 6'((cut_len + LINE_EXTRA) >> 3);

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

    always_ff @(posedge clk) begin
        go <= accept;
        if (accept) begin
            go_flow <= FW'(cam_flow);
            go_slot <= cam_slot;
            go_len  <= cut_len;
        end
        if (rst) go <= 1'b0;
    end

    assign bucket_take = accept;
    assign bucket_flow = cam_flow;

    assign stop        = fire_wr && verdict != NONE;
    assign stop_reason = verdict;
    assign stop_entry  = fire_entry;
    assign stop_flow   = cam_flow;

    assign swap_hold = accept || go || !emit_idle;

endmodule

`default_nettype wire
