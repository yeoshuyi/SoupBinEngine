// Reads a MoldUDP64 packet's header (session, sequence number, message count) from the frame
// as its beats stream, at any alignment.
//
// The payload (pay_off, pay_len: from the header parser, the UDP payload) starts with the
// 20-byte header. pay_valid rises a cycle after the beat that completes the header before the
// payload, as hdr_parse_l2l4's l4_valid does, and may stay high from the previous frame through
// the next frame's first beat: it counts only once a beat of the frame has been seen, as in
// msg_framer. A payload shorter than the header is not read. Four byte_tap_field taps take the
// fields; hdr_valid pulses once all four have, and the fields are meaningful with it.
// A frame that ends before its header does gives no header. busy is high from the cycle after
// pay_valid is taken until hdr_valid, or until the frame's last beat if it cut the header short,
// or a tap missed its field; a verdict on the frame waits while it is high.
// Parameters : none
// Latency    : 2 cycles from the beat holding the header's last byte to hdr_valid
// Back-press.: none; s_axis_tvalid may have gaps
// Resources  : four byte_tap_field (20 bytes), about 40 flip-flops more
`default_nettype none
module mold_hdr_tap (
    input  wire              clk,
    input  wire              rst,
    input  wire  [63:0]      s_axis_tdata,
    input  wire  [7:0]       s_axis_tkeep,
    input  wire              s_axis_tvalid,
    input  wire              s_axis_tlast,
    input  wire              pay_valid,
    input  wire  [15:0]      pay_off,
    input  wire  [15:0]      pay_len,
    output logic             hdr_valid,
    output logic [79:0]      session,
    output logic [63:0]      seq_num,
    output logic [15:0]      count,
    output logic             busy
);
    import moldudp64_pkg::*;

    logic        in_frame;  // a beat of this frame has been seen
    logic [15:0] nbytes;    // bytes of this frame before the next beat
    logic        started;   // this frame's header is being read, or was
    logic [3:0]  got;       // the taps that have their field
    logic [15:0] need_q;    // the frame length that holds the whole header

    wire [15:0] base      = in_frame ? nbytes : '0;
    wire        new_frame = s_axis_tvalid && !in_frame;
    wire        start     = in_frame && !started && pay_valid
                         && pay_len >= 16'(DOWNSTREAM_HEADER_LEN);
    wire [15:0] fill      = base + 16'($countones(s_axis_tkeep));  // the frame so far, this beat
    wire [15:0] need      = start ? pay_off + 16'(DOWNSTREAM_HEADER_LEN) : need_q;
    // The frame ends before its header does: the taps would take lanes past tkeep.
    wire        cut       = (busy || start) && s_axis_tvalid && s_axis_tlast && fill < need;
    wire        stop      = new_frame || cut;
    wire signed [16:0] blk_idx = {1'b0, base};
    wire signed [16:0] at      = {1'b0, pay_off};

    logic [3:0] valid, missed;
    logic [63:0] session_hi;
    logic [15:0] session_lo;

    byte_tap_field #(.W(8)) u_session_hi (
        .clk, .rst, .blk_valid(s_axis_tvalid), .blk(s_axis_tdata), .blk_idx,
        .arm(start), .pos(at + 17'(DOWNSTREAM_HEADER_SESSION_OFF)), .cancel(stop),
        .valid(valid[0]), .value(session_hi), .missed(missed[0])
    );
    byte_tap_field #(.W(2)) u_session_lo (
        .clk, .rst, .blk_valid(s_axis_tvalid), .blk(s_axis_tdata), .blk_idx,
        .arm(start), .pos(at + 17'(DOWNSTREAM_HEADER_SESSION_OFF + 8)), .cancel(stop),
        .valid(valid[1]), .value(session_lo), .missed(missed[1])
    );
    byte_tap_field #(.W(8)) u_sequence (
        .clk, .rst, .blk_valid(s_axis_tvalid), .blk(s_axis_tdata), .blk_idx,
        .arm(start), .pos(at + 17'(DOWNSTREAM_HEADER_SEQUENCE_NUMBER_OFF)), .cancel(stop),
        .valid(valid[2]), .value(seq_num), .missed(missed[2])
    );
    byte_tap_field #(.W(2)) u_count (
        .clk, .rst, .blk_valid(s_axis_tvalid), .blk(s_axis_tdata), .blk_idx,
        .arm(start), .pos(at + 17'(DOWNSTREAM_HEADER_MESSAGE_COUNT_OFF)), .cancel(stop),
        .valid(valid[3]), .value(count), .missed(missed[3])
    );
    assign session = {session_hi, session_lo};

    wire all = &(got | valid);

    always_ff @(posedge clk) begin
        hdr_valid <= 1'b0;
        if (s_axis_tvalid) begin
            nbytes   <= fill;
            in_frame <= !s_axis_tlast;
        end
        if (busy) begin
            got <= got | valid;
            if (all) begin
                busy      <= 1'b0;
                hdr_valid <= 1'b1;
            end else if (missed != '0) begin  // the header was not in the frame after all
                busy <= 1'b0;
            end
        end
        if (new_frame) begin
            started <= 1'b0;
            busy    <= 1'b0;
        end
        if (start) begin
            started <= 1'b1;
            busy    <= 1'b1;
            got     <= '0;
            need_q  <= need;
        end
        if (cut) busy <= 1'b0;
        if (rst) begin
            in_frame  <= 1'b0;
            nbytes    <= '0;
            started   <= 1'b0;
            busy      <= 1'b0;
            hdr_valid <= 1'b0;
        end
    end

endmodule

`default_nettype wire
