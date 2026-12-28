// Whether the feed port is in the middle of a frame the trigger may still be working on, so that
// the tables must not swap: they swap between frames, and no frame sees two images.
//
// A frame is open from block OPEN_BLK of the MAC's early view, before the first table it can use
// (the CAM, in the block with the first message's Order Book ID, block 9 at the earliest), until
// CLOSE_AFTER cycles after the aligned stream's last beat, past the last decision its messages can
// take. A frame shorter than that uses no table and never opens. Waiting for the frame's FCS
// verdict instead would not do: a frame that follows closely starts before it, so back-to-back
// frames would hold a swap, and the host behind it, for as long as they come. This way every frame
// boundary has a free cycle.
// Parameters : none
// Latency    : open 0 cycles from block OPEN_BLK; closed CLOSE_AFTER cycles after tlast
// Back-press.: none
// Resources  : 4 flip-flops and a compare

`default_nettype none

module t2t_feed_open (
    input  wire         clk,
    input  wire         rst,
    input  wire         early_valid,
    input  wire  [11:0] early_blk,
    input  wire         rx_tvalid,  // the aligned stream
    input  wire         rx_tlast,
    output logic        open
);

    // the registered state of the new image must have settled by the first compare
    localparam logic [11:0] OPEN_BLK = 12'd6;
    // the last compare is at most 1 cycle after tlast, its match 1 later, and a deferred or a
    // confirmed decision 1 after that. Registered go can coincide with the first free
    // swap edge: beat 0 still sees the old bank and t2t_emit follows it into shadow.
    localparam int unsigned CLOSE_AFTER = 4;

    logic                   held;
    logic [CLOSE_AFTER-2:0] closing;  // tlast, 1, 2, ... cycles ago

    wire begins = early_valid && early_blk >= OPEN_BLK;

    assign open = held || begins;

    always_ff @(posedge clk) begin
        closing <= {closing[CLOSE_AFTER-3:0], rx_tvalid && rx_tlast};
        if (closing[CLOSE_AFTER-2]) held <= 1'b0;
        if (begins) begin
            held    <= 1'b1;
            closing <= '0;
        end
        if (rst) begin
            held    <= 1'b0;
            closing <= '0;
        end
    end

endmodule

`default_nettype wire
