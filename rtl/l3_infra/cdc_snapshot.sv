// Carries a multi-bit value that changes all the time, such as a byte counter, into another clock
// domain as a series of whole snapshots: q is always a value d had, never a mix of two.
//
// A toggle handshake: the source copies d into hold and flips req; the destination sees req flip
// through a synchroniser, copies hold into q (hold is still, since the source waits), and flips ack
// back; the source sees ack through its own synchroniser and takes the next snapshot. A Gray
// crossing (bsp_cdc_gray_count) is cheaper, but needs a value that steps by at most one.
// There is no reset: the handshake starts from its power-up values, and a reset of either side
// would add a toggle to the loop, after which hold could change as the destination samples it.
// To clear the value, clear d; the next snapshot carries it.
// Parameters : W (width), STAGES (synchroniser flops, 2 or more)
// Latency    : q is at most about 2 x STAGES + 2 cycles of the slower clock behind d
// Back-press.: none
// Resources  : 2 x W flip-flops, and 2 x STAGES + 4 for the handshake
// Constraints: hold -> snap: set_bus_skew of one dst_clk period (hold is still for at least
//              STAGES - 1 dst_clk cycles before snap takes it); req and ack cross through
//              ASYNC_REG synchronisers

`default_nettype none

module cdc_snapshot #(
    parameter int unsigned W      = 32,
    parameter int unsigned STAGES = 2
) (
    input  wire          src_clk,
    input  wire  [W-1:0] d,
    input  wire          dst_clk,
    output logic [W-1:0] q
);

    logic [W-1:0] hold = '0;
    logic [W-1:0] snap = '0;
    logic         req  = 1'b0;
    logic         ack  = 1'b0;
    (* ASYNC_REG = "TRUE" *) logic [STAGES-1:0] req_sync = '0;
    (* ASYNC_REG = "TRUE" *) logic [STAGES-1:0] ack_sync = '0;

    // ------------------------------------------------------------------ source
    always_ff @(posedge src_clk) begin
        ack_sync <= {ack_sync[STAGES-2:0], ack};
        if (ack_sync[STAGES-1] == req) begin  // the last snapshot was taken: take the next
            hold <= d;
            req  <= !req;
        end
    end

    // ------------------------------------------------------------------ destination
    always_ff @(posedge dst_clk) begin
        req_sync <= {req_sync[STAGES-2:0], req};
        if (req_sync[STAGES-1] != ack) begin
            snap <= hold;
            ack  <= req_sync[STAGES-1];
        end
    end

    assign q = snap;

endmodule

`default_nettype wire
