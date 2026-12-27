// The feed trigger's MoldUDP64 sequence tracking, as the card model's (docs/t2t.md): one
// expected sequence number for the feed, moved by every packet whatever its FCS verdict will
// be. mold_next is 0 until a first sequence number is seen. A packet's messages behind it are
// duplicates, each with its own event; a packet or heartbeat ahead of it is a gap, with one
// event. It is apart from moldudp64_rx's tracker, which is per session and moves only on a good
// frame.
//
// hdr_valid brings a packet's header. msgs is the number of the packet's messages framed so far
// (bytes past the header's count included: they are capped here), from the cycle after
// hdr_valid; it may rise by any step and may return to 0 once the packet is over. Events come one
// a cycle, so a run of duplicates trails its messages when they come faster; a new header drops
// what is left of the last packet's.
// dup_msgs is how many of the packet's first messages are duplicates (65535 or more reads
// 65535).
// Parameters : none
// Latency    : dup_msgs, pkt_seq and pkt_count 1 cycle after hdr_valid; a heartbeat's gap event
//              1 cycle after hdr_valid; a message's event in the cycle msgs counts it;
//              mold_next 1 cycle after that
// Back-press.: none
// Resources  : about 250 flip-flops, a 64-bit subtractor and two 64-bit adders

`default_nettype none

module mold_next_track (
    input  wire         clk,
    input  wire         rst,

    input  wire         hdr_valid,
    input  wire  [63:0] hdr_seq,
    input  wire  [15:0] hdr_count,
    input  wire  [63:0] hdr_ts,     // the packet's time, given back with its events
    input  wire  [15:0] msgs,

    output logic        mold_valid,
    output logic        mold_dup,   // 1 a duplicate, 0 a gap
    output logic [63:0] mold_seq,
    output logic [63:0] mold_ts,

    output logic [63:0] pkt_seq,
    output logic [15:0] pkt_count,
    output logic [15:0] dup_msgs,
    output logic [63:0] mold_next
);

    logic        gap;    // this packet starts ahead of mold_next
    logic        beat0;  // the cycle after hdr_valid
    logic        ahead;  // this packet starts past mold_next, known or not
    logic [15:0] done;   // events given

    // mold_next - hdr_seq: a borrow says the packet starts ahead.
    wire [64:0] diff  = {1'b0, mold_next} - {1'b0, hdr_seq};
    wire        known = mold_next != '0;

    wire [15:0] seen    = msgs < pkt_count ? msgs : pkt_count;
    wire        dup_now = done < seen && done < dup_msgs;
    wire        gap_now = gap && done == '0 && (pkt_count == '0 || seen != '0);

    assign mold_valid = dup_now || gap_now;
    assign mold_dup   = dup_now;
    assign mold_seq   = pkt_seq + 64'(done);

    always_ff @(posedge clk) begin
        beat0 <= hdr_valid;
        if (mold_valid) done <= done + 1'b1;

        if (beat0 && pkt_count == '0 && ahead) begin  // a heartbeat: where the feed is
            mold_next <= pkt_seq;
        end else if (seen > dup_msgs) begin
            mold_next <= pkt_seq + 64'(seen);
        end

        if (hdr_valid) begin
            pkt_seq   <= hdr_seq;
            pkt_count <= hdr_count;
            mold_ts   <= hdr_ts;
            gap       <= known && diff[64];
            ahead     <= diff[64];
            dup_msgs  <= !known || diff[64] ? 16'd0 : diff[63:16] != '0 ? 16'hFFFF : diff[15:0];
            done      <= '0;
        end

        if (rst) begin
            beat0     <= 1'b0;
            gap       <= 1'b0;
            pkt_count <= '0;
            dup_msgs  <= '0;
            done      <= '0;
            mold_next <= '0;
        end
    end

endmodule

`default_nettype wire
