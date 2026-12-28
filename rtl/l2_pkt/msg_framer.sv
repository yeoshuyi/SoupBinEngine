// Finds the length-prefixed records in a frame's payload as the beats stream, and marks every lane
// of the current beat with the record it belongs to, in the same cycle.
//
// The payload (pay_off, pay_len: from the header parser, e.g. the UDP payload) holds a header of
// HDR_SKIP bytes, then records: a LEN_W-byte big-endian length, then that many message bytes
// (MoldUDP64: 20 and 2). From registered state and the current beat, the framer decodes up to
// ceil(8/LEN_W) lengths (four for MoldUDP64), including a length split across beats. For each
// lane it gives:
//   lane_msg   the lane holds a message byte (not a length, the payload header or what follows);
//   lane_off   its offset in that message (0 is the first byte, e.g. an ITCH message type);
//   lane_idx   the record's index in the payload, from 0.
// rec_valid[k] announces a record whose length completed in this beat (k = 0 first), with the
// frame offset of its first message byte, its length and index. accepted marks the lanes
// where those lengths end. A record that runs past the
// payload sets error for the rest of the frame and stops framing. Earlier lanes stay marked.
//
// Each possible last byte of a length selects a fixed window of the input. Decode these windows
// in parallel. A short length selects the next window by its distance, so only the selection
// bits propagate from slot to slot. Even a run of empty messages fits: length completions are
// at least LEN_W lanes apart. The last accepted record sets the next length's position.
//
// pay_valid rises a cycle after the beat that completes the header before the payload, as
// hdr_parse_l2l4's l4_valid does, and may stay high from the previous frame through the next
// frame's first beat. It is registered here, so the first length must come at least two beats
// later: HDR_SKIP >= 16.
// Parameters : HDR_SKIP (payload header bytes, at least 16), LEN_W (length bytes, 1..4)
// Latency    : 0: the lane marks and records are for the beat on the bus (from registered state)
// Back-press.: none; s_axis_tvalid may have gaps
// Resources  : about 100 flip-flops (LEN_W=2), eight length windows, eight lane classifiers

`default_nettype none

module msg_framer #(
    parameter int unsigned HDR_SKIP = 20,
    parameter int unsigned LEN_W    = 2,
    localparam int unsigned SLOTS   = (8 + LEN_W - 1) / LEN_W,
    localparam int unsigned FW      = 16   // frame byte offsets and lengths
) (
    input  wire              clk,
    input  wire              rst,

    input  wire  [63:0]      s_axis_tdata,
    input  wire  [7:0]       s_axis_tkeep,
    input  wire              s_axis_tvalid,
    input  wire              s_axis_tlast,

    input  wire              pay_valid,
    input  wire  [FW-1:0]    pay_off,
    input  wire  [FW-1:0]    pay_len,

    output logic [7:0]       lane_msg,
    output logic [7:0][FW-1:0] lane_off,
    output logic [7:0][7:0]  lane_idx,
    output logic [SLOTS-1:0]       rec_valid,
    output logic [SLOTS-1:0][FW-1:0] rec_start,
    output logic [SLOTS-1:0][FW-1:0] rec_len,
    output logic [SLOTS-1:0][7:0]  rec_idx,
    output logic [7:0]       accepted,
    output logic             error
);

    if (HDR_SKIP < 16 || LEN_W < 1 || LEN_W > 4) begin : g_bad
        $error("msg_framer: HDR_SKIP must be at least 16 and LEN_W 1..4");
    end

    localparam int unsigned RW = FW + 2;  // signed distances from a beat's first byte
    typedef logic signed [RW-1:0] dist_t;

    // ------------------------------------------------------------------ registered state
    logic            in_frame;   // a beat of this frame has been seen
    logic [FW-1:0]   nbytes;     // bytes of this frame before the next beat
    logic [63:0]     prev;       // the previous beat (a length may begin there)
    logic            active;     // framing this frame's payload
    logic            bad;        // stopped by an error
    dist_t           len_at;     // where the next length starts
    dist_t           pay_end;    // where the payload ends
    logic [7:0]      idx_q;      // index of the next record
    logic            cur_q;      // a message is streaming
    logic [FW-1:0]   cur_off;    // its offset at the next beat's first byte
    logic [7:0]      cur_idx;

    // ------------------------------------------------------------------ this beat
    // State belongs to this frame only once its first beat has gone by.
    wire          act  = active && in_frame && s_axis_tvalid;
    wire          cur  = cur_q && in_frame;
    wire [FW-1:0] base = in_frame ? nbytes : '0;
    wire [3:0]    n    = 4'($countones(s_axis_tkeep));
    dist_t        nd;
    assign nd = dist_t'(n);

    typedef logic signed [6:0] near_t;   // a distance inside this beat or just past it

    // Byte at distance d from this beat's first byte (-8..7: this beat or the one before).
    function automatic logic [7:0] byte_at(input near_t d);
        logic [2:0] k;
        k = d[2:0];
        return d < 0 ? prev[8*k +: 8] : s_axis_tdata[8*k +: 8];
    endfunction

    function automatic logic [FW-1:0] length_at(input near_t d);
        logic [31:0] v;
        v = '0;
        for (int unsigned i = 0; i < LEN_W; i++) v = {v[23:0], byte_at(d + near_t'(i))};
        return v[31:FW] != '0 ? '1 : v[FW-1:0];  // too long for any frame: runs past the payload
    endfunction

    // Candidate j has its last length byte in lane j and starts its data at j+1.
    logic [7:0][FW-1:0] lengths;
    dist_t ends [8];
    logic [7:0] lands, over;
    logic [SLOTS-1:0][7:0] hit;  // hit[k][j]: slot k finishes its length in lane j
    logic overflow;

    always_comb begin
        for (int j = 0; j < 8; j++) begin
            lengths[j] = length_at(near_t'(j + 1 - LEN_W));
            ends[j] = dist_t'(j + 1) + dist_t'({2'b00, lengths[j]});
            lands[j] = nd > dist_t'(j) && pay_end > dist_t'(j);
            over[j] = ends[j] > pay_end;
            hit[0][j] = act && len_at == dist_t'(j + 1 - LEN_W);
        end
        for (int k = 1; k < SLOTS; k++) begin
            hit[k] = '0;
            for (int j = 0; j < 8; j++) begin
                for (int i = 0; i + LEN_W <= j; i++) begin
                    hit[k][j] |= hit[k - 1][i] && lengths[i] == FW'(j - i - LEN_W);
                end
            end
        end

        // If a later length lands, all preceding records necessarily fit.
        overflow = 1'b0;
        accepted = '0;
        rec_valid = '0;
        rec_start = '0;
        rec_len = '0;
        lane_msg = '0;
        lane_off = '0;
        lane_idx = '0;
        for (int j = 0; j < 8; j++) begin
            if (cur && dist_t'(j) < len_at) begin
                lane_msg[j] = 1'b1;
                lane_off[j] = cur_off + FW'(j);
                lane_idx[j] = cur_idx;
            end
        end
        for (int k = 0; k < SLOTS; k++) begin
            rec_idx[k] = idx_q + 8'(k);
            overflow |= |(hit[k] & lands & over);
            for (int j = 0; j < 8; j++) begin
                if (hit[k][j] && lands[j] && !over[j]) begin
                    accepted[j] = 1'b1;
                    rec_valid[k] = 1'b1;
                    rec_start[k] |= base + FW'(j + 1);
                    rec_len[k] |= lengths[j];
                    for (int l = j + 1; l < 8; l++) begin
                        if (lengths[j] >= FW'(l - j)) begin
                            lane_msg[l] = 1'b1;
                            lane_off[l] |= FW'(l - j - 1);
                            lane_idx[l] |= rec_idx[k];
                        end
                    end
                end
            end
        end
        lane_msg &= s_axis_tkeep & {8{s_axis_tvalid}};
        error = (bad && in_frame) || overflow;
    end

    // ------------------------------------------------------------------ next state
    // Where the next beat starts, and the payload's start when it is first seen.
    wire [FW-1:0] next_base = s_axis_tvalid ? base + FW'(n) : base;
    wire          start     = in_frame && !active && !bad && pay_valid;

    always_ff @(posedge clk) begin
        if (s_axis_tvalid) begin
            prev     <= s_axis_tdata;
            nbytes   <= next_base;
            in_frame <= !s_axis_tlast;
            len_at   <= len_at - nd;
            pay_end  <= pay_end - nd;
            cur_off  <= cur_off + FW'(n);
        end
        if (overflow) begin
            active <= 1'b0;
            bad    <= 1'b1;
            cur_q  <= 1'b0;
        end else begin
            for (int j = 0; j < 8; j++) begin
                // Later lanes override earlier ones, leaving the last record for the next beat.
                if (accepted[j]) begin
                    cur_q   <= 1'b1;
                    cur_off <= FW'(nd - dist_t'(j + 1));
                    len_at  <= ends[j] - nd;
                end
            end
            for (int k = 0; k < SLOTS; k++) begin
                if (rec_valid[k]) begin
                    cur_idx <= rec_idx[k];
                    idx_q   <= rec_idx[k] + 8'd1;
                end
            end
        end
        if (start) begin
            active  <= 1'b1;
            len_at  <= dist_t'({2'b00, pay_off}) + dist_t'(HDR_SKIP) - dist_t'({2'b00, next_base});
            pay_end <= dist_t'({2'b00, pay_off}) + dist_t'({2'b00, pay_len})
                     - dist_t'({2'b00, next_base});
        end
        if (s_axis_tvalid && !in_frame) begin  // a new frame
            active <= 1'b0;
            bad    <= 1'b0;
            cur_q  <= 1'b0;
            idx_q  <= '0;
        end
        if (rst) begin
            in_frame <= 1'b0;
            nbytes   <= '0;
            active   <= 1'b0;
            bad      <= 1'b0;
            cur_q    <= 1'b0;
            idx_q    <= '0;
        end
    end

endmodule

`default_nettype wire
