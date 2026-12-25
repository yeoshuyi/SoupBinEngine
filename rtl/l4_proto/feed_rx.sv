// The SGX feed decode on one hot receive port: each frame's Ethernet, IPv4 and UDP headers
// (hdr_parse_l2l4) locate the UDP payload, which moldudp64_rx checks against the session table and
// sgx_titan_itch_taps reads message by message.
//
// The input is the NIC's hot receive stream (nic_port's hot_rx_*): frames with the FCS stripped,
// lane 0 aligned, tuser on the last beat for a bad FCS. A frame that is not UDP over IPv4 (a TCP
// session frame, say) gives no payload, so neither block sees anything of it. The IPv4 header
// checksum is not checked: the match table has already picked the feed's frames, and the FCS
// covers the header. The last beat is the frame's verdict for the sequence check: a session entry
// moves only on a good one. The taps don't wait for it; a consumer of the records holds them
// against the verdict (see sgx_titan_itch_taps). Frames must be at least one idle cycle apart, as
// the MAC gives them.
// Parameters : S (MoldUDP64 session entries, 1..16)
// Latency    : the event 4 cycles after the beat with the MoldUDP64 header's last byte; a message
//              record as sgx_titan_itch_taps gives it. The payload location is known 1 cycle
//              after the beat with the UDP header's last byte, as both blocks expect.
// Back-press.: none; s_axis_tvalid may have gaps
// Resources  : hdr_parse_l2l4, moldudp64_rx, sgx_titan_itch_taps (16,013 LUTs, 3,981 FFs at S 4)

`default_nettype none

module feed_rx
    import sgx_titan_itch_pkg::*;
#(
    parameter  int unsigned S  = 4,
    localparam int unsigned IW = S > 1 ? $clog2(S) : 1
) (
    input  wire                        clk,
    input  wire                        rst,

    input  wire  [63:0]                s_axis_tdata,
    input  wire  [7:0]                 s_axis_tkeep,
    input  wire                        s_axis_tvalid,
    input  wire                        s_axis_tlast,
    input  wire                        s_axis_tuser,

    output logic                       ev_valid,
    output mold_rx_pkg::ev_e           ev,
    output logic [IW-1:0]              ev_sess,
    output logic [63:0]                ev_seq,
    output logic [15:0]                ev_count,
    output logic [15:0]                ev_skip,
    output logic [63:0]                ev_gap_first,
    output logic [63:0]                ev_gap_count,

    output logic [1:0]                 m_valid,
    output logic [1:0][7:0]            m_type,
    output logic [1:0][TAP_N-1:0]      m_present,
    output logic [1:0][31:0]           m_order_book_id,
    output logic [1:0][7:0]            m_side,
    output logic [1:0][63:0]           m_quantity,
    output logic [1:0][31:0]           m_price,
    output logic [1:0][31:0]           m_timestamp_ns,
    output logic [1:0][31:0]           m_second,
    output logic [1:0][7:0]            m_printable,
    output logic [1:0]                 m_state,
    output logic [1:0]                 m_missed,
    output logic                       lost,
    output logic                       dropped,
    output logic                       error,

    input  wire                        h_wr,
    input  wire  [IW-1:0]              h_idx,
    input  wire  [79:0]                h_name,
    input  wire  [63:0]                h_expected,
    input  wire                        h_valid,
    input  wire                        h_learn,
    input  wire  [IW-1:0]              h_rd_idx,
    output logic [63:0]                h_rd_expected,
    output logic                       h_rd_valid,
    output logic                       h_rd_learn
);

    localparam int unsigned UDP_HEADER = 8;

    logic                  l4_valid;
    l2_pkt_pkg::l4_hdr_t   l4;

    hdr_parse_l2l4 u_parse (
        .clk, .rst, .s_axis_tdata, .s_axis_tkeep, .s_axis_tvalid, .s_axis_tlast,
        .eth_valid(), .eth(), .ipv4_valid(), .ipv4(), .l4_valid, .l4
    );

    // A UDP length below its own header is malformed: no payload.
    wire        pay_valid = l4_valid && l4.udp && l4.udp_len >= 16'(UDP_HEADER);
    wire [15:0] pay_off   = 16'(l4.payload_off);
    wire [15:0] pay_len   = l4.udp_len - 16'(UDP_HEADER);
    wire        end_valid = s_axis_tvalid && s_axis_tlast;
    wire        unused_ok = &{1'b0, l4, 1'b0};  // the payload location is all it needs

    moldudp64_rx #(.S(S)) u_mold (
        .clk, .rst, .s_axis_tdata, .s_axis_tkeep, .s_axis_tvalid, .s_axis_tlast,
        .pay_valid, .pay_off, .pay_len, .end_valid, .end_ok(!s_axis_tuser),
        .ev_valid, .ev, .ev_sess, .ev_seq, .ev_count, .ev_skip, .ev_gap_first, .ev_gap_count,
        .h_wr, .h_idx, .h_name, .h_expected, .h_valid, .h_learn,
        .h_rd_idx, .h_rd_expected, .h_rd_valid, .h_rd_learn
    );

    sgx_titan_itch_taps u_taps (
        .clk, .rst, .s_axis_tdata, .s_axis_tkeep, .s_axis_tvalid, .s_axis_tlast,
        .pay_valid, .pay_off, .pay_len,
        .m_valid, .m_type, .m_present, .m_order_book_id, .m_side, .m_quantity, .m_price,
        .m_timestamp_ns, .m_second, .m_printable, .m_state, .m_missed, .lost, .dropped, .error
    );

endmodule

`default_nettype wire
