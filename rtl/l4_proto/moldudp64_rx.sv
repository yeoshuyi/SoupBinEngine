// MoldUDP64 receive: reads each packet's header from the frame stream and classifies it against
// the per-session sequence tracker (mold_hdr_tap, then mold_seq_check).
//
// One event per packet header (mold_rx_pkg::ev_e: in order, gap, duplicate, overlap, late, end
// of session, unknown session), with the fields mold_seq_check gives. A session's expected number
// moves only when the frame's verdict (end_valid with end_ok, e.g. the FCS check) is good; a
// verdict waits while the frame's header is still being read, so it may come any time from the
// frame's last beat until the next frame's header begins. Session entries are set by the host
// in this clock (see mold_seq_check).
// Parameters : S (session entries, 1..16)
// Latency    : 4 cycles from the beat holding the header's last byte to ev_valid
// Back-press.: none; s_axis_tvalid may have gaps
// Resources  : mold_hdr_tap and mold_seq_check (3,558 LUTs, 2,131 FFs at S 4)
`default_nettype none
module moldudp64_rx #(
    parameter  int unsigned S  = 4,
    localparam int unsigned IW = S > 1 ? $clog2(S) : 1
) (
    input  wire              clk,
    input  wire              rst,
    input  wire  [63:0]      s_axis_tdata,
    input  wire  [7:0]       s_axis_tkeep,
    input  wire              s_axis_tvalid,
    input  wire              s_axis_tlast,
    input  wire              pay_valid,
    input  wire  [15:0]      pay_off,
    input  wire  [15:0]      pay_len,
    input  wire              end_valid,
    input  wire              end_ok,
    output logic             ev_valid,
    output mold_rx_pkg::ev_e ev,
    output logic [IW-1:0]    ev_sess,
    output logic [63:0]      ev_seq,
    output logic [15:0]      ev_count,
    output logic [15:0]      ev_skip,
    output logic [63:0]      ev_gap_first,
    output logic [63:0]      ev_gap_count,
    input  wire              h_wr,
    input  wire  [IW-1:0]    h_idx,
    input  wire  [79:0]      h_name,
    input  wire  [63:0]      h_expected,
    input  wire              h_valid,
    input  wire              h_learn,
    input  wire  [IW-1:0]    h_rd_idx,
    output logic [63:0]      h_rd_expected,
    output logic             h_rd_valid,
    output logic             h_rd_learn
);
    logic        hdr_valid, busy;
    logic [79:0] session;
    logic [63:0] seq_num;
    logic [15:0] count;

    mold_hdr_tap u_tap (
        .clk, .rst, .s_axis_tdata, .s_axis_tkeep, .s_axis_tvalid, .s_axis_tlast,
        .pay_valid, .pay_off, .pay_len, .hdr_valid, .session, .seq_num, .count, .busy
    );

    mold_seq_check #(.S(S)) u_check (
        .clk, .rst, .hdr_valid, .session, .seq_num, .count, .busy, .end_valid, .end_ok,
        .ev_valid, .ev, .ev_sess, .ev_seq, .ev_count, .ev_skip, .ev_gap_first, .ev_gap_count,
        .h_wr, .h_idx, .h_name, .h_expected, .h_valid, .h_learn,
        .h_rd_idx, .h_rd_expected, .h_rd_valid, .h_rd_learn
    );

endmodule

`default_nettype wire
