// Gives the first byte of each length-prefixed record (an ITCH message's type byte), with the
// record's frame offset and length, in the cycle of the beat that carries it.
//
// The records come from msg_framer (rec_valid, rec_start, rec_len), in the beat where a record's
// length completes. Its first byte is then in that beat, or in lane 0 of the next beat if the
// length ends in lane 7; such a record waits in a register for the next beat. head_valid gives up
// to two first bytes a beat, slot 0 first (slot 1 only with slot 0). A third first byte in one
// beat needs records of 3 bytes or less: it is dropped, and lost pulses. A record of length 0 has
// no first byte and gives nothing, and neither does one whose first byte is past the frame's end
// (a lane tkeep leaves out: a frame cut short). The beats are the aligned stream: lane 0 of a
// frame's beat k is frame byte 8k (beat_at), and every beat but the last is full.
// Parameters : none
// Latency    : 0: the heads are for the beat on the bus
// Back-press.: none; s_axis_tvalid may have gaps
// Resources  : about 50 flip-flops, two 8-to-1 byte muxes

`default_nettype none

module msg_head (
    input  wire               clk,
    input  wire               rst,

    input  wire  [63:0]       s_axis_tdata,
    input  wire  [7:0]        s_axis_tkeep,
    input  wire               s_axis_tvalid,
    input  wire               s_axis_tlast,

    input  wire  [3:0]        rec_valid,
    input  wire  [3:0][15:0]  rec_start,
    input  wire  [3:0][15:0]  rec_len,

    output logic [15:0]       beat_at,     // frame index of this beat's lane 0
    output logic [1:0]        head_valid,
    output logic [1:0][15:0]  head_pos,    // the record's first byte: its frame offset
    output logic [1:0][15:0]  head_len,
    output logic [1:0][7:0]   head_byte,
    output logic              lost
);

    logic        pend_q;
    logic [15:0] pend_len;

    // The candidates in stream order: the record waiting from the last beat (its first byte is
    // lane 0 of this one), then this beat's records whose first byte is in this beat.
    logic [4:0]       here;
    logic [4:0][15:0] c_pos, c_len;
    logic [3:0]       later;   // this beat's records whose first byte is in the next beat

    always_comb begin
        here[0]  = s_axis_tvalid && pend_q && s_axis_tkeep[0];
        c_pos[0] = beat_at;
        c_len[0] = pend_len;
        for (int unsigned k = 0; k < 4; k++) begin
            logic rec;
            logic in_beat;
            rec          = s_axis_tvalid && rec_valid[k] && rec_len[k] != '0;
            // The length ends in this beat, so the first byte is in lanes 1..7
            // or in lane 0 of the next beat. Only its lane matters here.
            in_beat      = rec_start[k][2:0] != '0;
            here[k + 1]  = rec && in_beat && s_axis_tkeep[rec_start[k][2:0]];
            later[k]     = rec && !in_beat;
            c_pos[k + 1] = rec_start[k];
            c_len[k + 1] = rec_len[k];
        end
    end

    // The first two candidates, in order.
    always_comb begin
        int unsigned n;
        n          = 0;
        head_valid = '0;
        head_pos   = '0;
        head_len   = '0;
        head_byte  = '0;
        lost       = 1'b0;
        for (int unsigned c = 0; c < 5; c++) begin
            if (here[c]) begin
                if (n < 2) begin
                    head_valid[n] = 1'b1;
                    head_pos[n]   = c_pos[c];
                    head_len[n]   = c_len[c];
                    head_byte[n]  = s_axis_tdata[8*c_pos[c][2:0] +: 8];
                end else begin
                    lost = 1'b1;
                end
                n++;
            end
        end
    end

    always_ff @(posedge clk) begin
        if (s_axis_tvalid) begin
            beat_at  <= s_axis_tlast ? '0 : beat_at + 16'd8;
            pend_q   <= !s_axis_tlast && |later;
            for (int k = 0; k < 4; k++) begin
                if (later[k]) pend_len <= rec_len[k];
            end
        end
        if (rst) begin
            beat_at <= '0;
            pend_q  <= 1'b0;
        end
    end

endmodule

`default_nettype wire
