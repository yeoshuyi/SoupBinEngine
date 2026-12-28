// The feed trigger's receive front end: from the NIC port's trigger taps to the Order Book ID
// for obid_cam, the rule fields of each message and the MoldUDP64 sequence events.
//
// The aligned stream (FCS included) goes through hdr_parse_l2l4, msg_framer and msg_head, as in
// feed_rx; itch_trig_win places the fields on the early window, and mold_next_track follows the
// sequence numbers. A frame is a feed packet if it is IPv4 without options (no VLAN tag, not a
// fragment), UDP with a payload that holds the MoldUDP64 header, and the port's match table sends
// it to the hot path (trig_class_*). Messages past the header's count, duplicates and messages
// too short for their type's fields give nothing. Nothing here waits for the FCS verdict: the
// trigger does.
//
// Where it differs from the card model (docs/t2t.md): the message list and the MoldUDP64 header end
// by the UDP length, the model's by the frame's bytes; an O message is compared late (see
// itch_trig_win), and so are lane-4 frames' later messages.
//
// Outputs. in_* are obid_cam's, with in_kind the message's type for its take input: bits 4:0 A E
// C D P as a rule's type mask, bit 5 an Order Book State message (every entry takes it); msg_*
// describe that message. rec_* is a message's field record. mold_* are disarm_events' mold
// inputs. pkt_seq and pkt_ts are the packet's sequence number and the cycle the early view
// showed its block 0, less 2 (the model's sof); a message's sequence number is pkt_seq + its
// index. Both change the cycle after the header's beat of a feed packet, and no other frame
// touches them. ip_total_len is the IPv4 Total Length of the last parsed header: a feed packet's
// holds while its messages are decided, long before the next frame's header.
//
// Parameters : none
// Latency    : in cycles from the one in which the early view shows the block with the last byte
//              concerned (t0 + (byte + 4 * shift) / 8, t0 being block 0's cycle):
//                in_valid   0 (an Order Book ID)
//                rec_valid  1 (the message's last side, quantity or price byte)
//              Exact for every A/E/C/D/P message of a lane-0 frame and for the first message of
//              any frame. Up to 1 later for a lane-4 frame's other messages. An O message only
//              disarms, and may be later: see itch_trig_win.
//              mold_valid for a gap or duplicate at the first message is at t0 + 9 (lane 0) or
//              t0 + 10 (lane 4), before the first ID's match.
// Back-press.: none; every input may have gaps
// Resources  : hdr_parse_l2l4, msg_framer, msg_head, itch_trig_win, mold_next_track (3,138 LUTs,
//              1,401 FFs)
// Timing     : +0.422 ns slack at 161.13 MHz out of context. in_word and in_valid are
//              combinational from the heads and the early window.
//              Before the framer supported four records per beat, a routed wrapper with a
//              64-entry obid_cam behind itch_trig_rx had +0.091 ns slack (Vivado 2025.1,
//              xcku3p-1, scripts/ooc_timing.tcl). It used 3 ns of input delay on the early
//              window's FIFO-read signals (bytes, valid, last, n). blk, prev and shift
//              were registered.

`default_nettype none

module itch_trig_rx (
    input  wire         clk,
    input  wire         rst,
    input  wire  [63:0] now,               // the card's cycle count

    input  wire         trig_early_valid,
    input  wire  [63:0] trig_early_bytes,
    input  wire  [63:0] trig_early_prev,
    input  wire  [11:0] trig_early_blk,
    input  wire         trig_early_shift,
    input  wire         trig_early_last,
    input  wire  [2:0]  trig_early_n,
    input  wire  [63:0] trig_rx_tdata,
    input  wire  [7:0]  trig_rx_tkeep,
    input  wire         trig_rx_tvalid,
    input  wire         trig_rx_tlast,
    input  wire         trig_fcs_valid,
    input  wire         trig_fcs_bad,
    input  wire         trig_sof,
    input  wire         trig_class_valid,
    input  wire         trig_class_hot,

    output logic        in_valid,
    output logic        in_first,
    output logic        in_last,
    output logic [3:0]  in_mask,
    output logic [31:0] in_word,
    output logic [5:0]  in_kind,

    output logic [7:0]  msg_type,
    output logic [15:0] msg_idx,
    output logic [11:0] msg_id_blk,
    output logic [11:0] msg_last_blk,

    output logic        rec_valid,
    output logic [7:0]  rec_type,
    output logic [15:0] rec_idx,
    output logic [7:0]  rec_side,
    output logic [63:0] rec_quantity,
    output logic [31:0] rec_price,
    output logic        rec_has_quantity,
    output logic        rec_has_price,
    output logic [11:0] rec_id_blk,
    output logic [11:0] rec_last_blk,

    output logic        mold_valid,
    output logic        mold_dup,
    output logic [63:0] mold_seq,
    output logic [63:0] mold_ts,
    output logic [63:0] pkt_seq,
    output logic [63:0] pkt_ts,
    output logic [15:0] ip_total_len,
    output logic [63:0] mold_next
);

    localparam int unsigned UDP_HEADER = 8;
    localparam int unsigned MOLD_HEADER = moldudp64_pkg::DOWNSTREAM_HEADER_LEN;
    localparam logic [15:0] SOF_BEFORE_BLOCK0 = 16'd2;

    // ------------------------------------------------------------------ headers
    logic                  eth_valid, ipv4_valid, l4_valid;
    l2_pkt_pkg::eth_hdr_t  eth;
    l2_pkt_pkg::ipv4_hdr_t ipv4;
    l2_pkt_pkg::l4_hdr_t   l4;

    hdr_parse_l2l4 u_parse (
        .clk, .rst, .s_axis_tdata(trig_rx_tdata), .s_axis_tkeep(trig_rx_tkeep),
        .s_axis_tvalid(trig_rx_tvalid), .s_axis_tlast(trig_rx_tlast),
        .eth_valid, .eth, .ipv4_valid, .ipv4, .l4_valid, .l4
    );

    logic [15:0] beat_at;  // the frame offset of the beat on the aligned stream
    logic        hot_q;

    always_ff @(posedge clk) begin
        if (trig_class_valid) hot_q <= trig_class_hot;
        else if (trig_rx_tvalid && beat_at == '0) hot_q <= 1'b0;
        if (rst) hot_q <= 1'b0;
    end

    wire feed = l4_valid && l4.udp && !eth.vlan && ipv4.ihl == 4'd5
             && l4.udp_len >= 16'(UDP_HEADER) && hot_q;
    wire [15:0] pay_off = 16'(l4.payload_off);
    wire [15:0] pay_len = l4.udp_len - 16'(UDP_HEADER);

    // ------------------------------------------------------------------ messages
    logic [3:0]       r_valid;
    logic [3:0][15:0] r_start, r_len;

    msg_framer #(
        .HDR_SKIP(MOLD_HEADER),
        .LEN_W(moldudp64_pkg::MESSAGE_BLOCK_MESSAGE_LENGTH_SIZE)
    ) u_framer (
        .clk, .rst, .s_axis_tdata(trig_rx_tdata), .s_axis_tkeep(trig_rx_tkeep),
        .s_axis_tvalid(trig_rx_tvalid), .s_axis_tlast(trig_rx_tlast),
        .pay_valid(feed), .pay_off, .pay_len,
        .lane_msg(), .lane_off(), .lane_idx(),
        .rec_valid(r_valid), .rec_start(r_start), .rec_len(r_len), .rec_idx(), .error()
    );

    logic [1:0]       head_valid;
    logic [1:0][15:0] head_pos, head_len;
    logic [1:0][7:0]  head_byte;

    // Tiny messages count toward sequence numbers but cannot hold any trigger fields.
    // Skip them before selecting two heads so they cannot crowd out a following Add.
    logic [3:0] head_candidates;
    for (genvar i = 0; i < 4; i++) begin : g_candidate
        assign head_candidates[i] = r_valid[i] && r_len[i] >= 16'd4;
    end

    msg_head u_head (
        .clk, .rst, .s_axis_tdata(trig_rx_tdata), .s_axis_tkeep(trig_rx_tkeep),
        .s_axis_tvalid(trig_rx_tvalid), .s_axis_tlast(trig_rx_tlast),
        .rec_valid(head_candidates), .rec_start(r_start), .rec_len(r_len),
        .beat_at, .head_valid, .head_pos, .head_len, .head_byte, .lost()
    );

    // The heads and the message count, a cycle later: the framer's length decode and the window
    // logic don't fit in one cycle together.
    logic [1:0]       hq_valid;
    logic [1:0][15:0] hq_pos, hq_len;
    logic [1:0][7:0]  hq_byte;
    logic [15:0]      msgs;

    always_ff @(posedge clk) begin
        hq_valid <= head_valid;
        hq_pos   <= head_pos;
        hq_len   <= head_len;
        hq_byte  <= head_byte;
        if (trig_rx_tvalid) begin
            msgs <= (beat_at == '0 ? 16'd0 : msgs) + 16'($countones(r_valid));
        end
        if (rst) begin
            hq_valid <= '0;
            msgs     <= '0;
        end
    end

    // ------------------------------------------------------------------ the MoldUDP64 header
    // With the payload at frame byte 42, the sequence number is bytes 52..59 and the count
    // 60..61: the upper half of the beat at 48 and the first six bytes of the beat at 56.
    logic [31:0] seq_hi;

    always_ff @(posedge clk) begin
        if (trig_rx_tvalid && beat_at == 16'd48) seq_hi <= trig_rx_tdata[63:32];
    end

    wire hdr_valid = trig_rx_tvalid && beat_at == 16'd56 && trig_rx_tkeep[5] && feed
                  && pay_len >= 16'(MOLD_HEADER);
    wire [63:0] hdr_seq_le = {trig_rx_tdata[31:0], seq_hi};
    wire [63:0] hdr_seq = {<<8{hdr_seq_le}};
    wire [15:0] hdr_count = {trig_rx_tdata[39:32], trig_rx_tdata[47:40]};

    logic [63:0] frame_ts;  // of the frame in the early view, a feed packet or not

    always_ff @(posedge clk) begin
        if (trig_early_valid && trig_early_blk == '0) frame_ts <= now - 64'(SOF_BEFORE_BLOCK0);
    end

    logic [15:0] count, dup_msgs;

    mold_next_track u_mold (
        .clk, .rst, .hdr_valid, .hdr_seq, .hdr_count, .hdr_ts(frame_ts), .msgs,
        .mold_valid, .mold_dup, .mold_seq, .mold_ts, .pkt_seq, .pkt_count(count),
        .dup_msgs, .mold_next
    );

    assign pkt_ts = mold_ts;  // taken with the header, as pkt_seq is

    // ------------------------------------------------------------------ fields
    logic cam_valid;

    itch_trig_win u_win (
        .clk, .rst, .early_valid(trig_early_valid), .early_bytes(trig_early_bytes),
        .early_prev(trig_early_prev), .early_blk(trig_early_blk), .early_shift(trig_early_shift),
        .head_valid(hq_valid), .head_pos(hq_pos), .head_len(hq_len), .head_byte(hq_byte),
        .msgs, .count, .dup_msgs,
        .cam_valid, .cam_word(in_word), .cam_kind(in_kind),
        .msg_type, .msg_idx, .msg_id_blk, .msg_last_blk,
        .rec_valid, .rec_type, .rec_idx, .rec_side, .rec_quantity, .rec_price,
        .rec_has_quantity, .rec_has_price, .rec_id_blk, .rec_last_blk
    );

    assign ip_total_len = ipv4.total_len;

    // The ID comes whole, in one cycle.
    assign in_valid = cam_valid;
    assign in_first = cam_valid;
    assign in_last  = cam_valid;
    assign in_mask  = 4'hF;

    // The taps come as the NIC port gives them. The verdict and the start are the trigger's to
    // use, and a frame's end shows in the streams themselves.
    wire unused_ok = &{1'b0, trig_early_last, trig_early_n, trig_fcs_valid, trig_fcs_bad,
                       trig_sof, eth_valid, eth, ipv4_valid, ipv4, l4, 1'b0};

endmodule

`default_nettype wire
