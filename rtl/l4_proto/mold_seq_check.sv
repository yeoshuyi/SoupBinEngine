// Tracks the next expected MoldUDP64 sequence number of each session and classifies every packet
// header against it (mold_rx_pkg::ev_e).
//
// A header (hdr_valid with session, seq_num, count) gives one event, ev_valid with ev, the
// session entry, the header's sequence and count and:
//   ev_skip       OVERLAP: the leading messages already seen;
//   ev_gap_first  GAP: the first missing sequence number;
//   ev_gap_count  GAP: how many are missing.
// Rules, in order, against entry e (lowest valid entry whose name matches):
//   no entry UNKNOWN; count 0xFFFF END; e learning, or sequence == expected NEW;
//   sequence > expected GAP (a heartbeat ahead too); a packet with messages that meets e's last
//   gap [first, first + count) LATE; next sequence <= expected DUP; otherwise OVERLAP.
// The hardware never holds a packet: after a gap it goes on from the packet's next sequence
// number, so the late packet that would have filled the hole is LATE.
// The entry changes only by the frame's verdict: end_valid with end_ok, after the event. A
// verdict is kept until no header is in flight (busy from the tap, or this module's own stages),
// then applies to the event before it, if any: NEW and OVERLAP move expected to the packet's next
// sequence number and stop learning; GAP also records the gap. A bad verdict drops the event's
// change. A verdict must come before the next frame's header starts (pay_valid).
// The host writes an entry (h_wr: name, expected, valid, learn: take expected from the first
// packet) in this clock; a write drops a pending change to the same entry and clears its gap,
// and a header compared in the cycle of a write does not see the entry written (UNKNOWN).
// h_rd_idx reads an entry's expected number and flags a cycle later.
// Parameters : S (session entries, 1..16)
// Latency    : 2 cycles from hdr_valid to ev_valid
// Back-press.: none; headers come at most every few cycles (one per frame)
// Resources  : S x (80 + 64 + 2 x 64 + 3) flip-flops, S 80-bit compares, 64-bit compares
`default_nettype none
module mold_seq_check #(
    parameter  int unsigned S  = 4,
    localparam int unsigned IW = S > 1 ? $clog2(S) : 1
) (
    input  wire              clk,
    input  wire              rst,
    input  wire              hdr_valid,
    input  wire  [79:0]      session,
    input  wire  [63:0]      seq_num,
    input  wire  [15:0]      count,
    input  wire              busy,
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
    import mold_rx_pkg::*;

    if (S < 1 || S > 16) begin : g_bad
        $error("mold_seq_check: S must be 1..16");
    end

    logic [S-1:0][79:0] name;
    logic [S-1:0][63:0] expected, gap_first, gap_end;
    logic [S-1:0]       valid, learn, has_gap;

    // ------------------------------------------------------------------ stage 1: which entry
    logic [S-1:0] match_q;
    logic         s1;
    logic [63:0]  seq_q, next_q;
    logic [15:0]  cnt_q;

    always_ff @(posedge clk) begin
        s1 <= hdr_valid && !rst;
        if (hdr_valid) begin
            // an entry the host writes in this cycle is not compared: its old name is going
            for (int unsigned i = 0; i < S; i++)
                match_q[i] <= valid[i] && name[i] == session && !(h_wr && h_idx == IW'(i));
            seq_q  <= seq_num;
            cnt_q  <= count;
            next_q <= seq_num + (count == END_OF_SESSION ? 64'd0 : 64'(count));
        end
    end

    // ------------------------------------------------------------------ stage 2: the event
    logic [S-1:0]  low;
    logic [IW-1:0] idx;
    logic          hit;
    always_comb begin
        low = match_q & (~match_q + 1'b1);  // the lowest matching entry
        idx = '0;
        for (int unsigned i = 0; i < S; i++) if (low[i]) idx |= IW'(i);
        hit = |match_q;
    end

    wire [63:0] e      = expected[idx];
    wire        late   = has_gap[idx] && cnt_q != 16'd0 && seq_q < gap_end[idx]
                      && next_q > gap_first[idx];
    ev_e        kind;
    always_comb begin
        if (!hit)                          kind = EV_UNKNOWN;
        else if (cnt_q == END_OF_SESSION)  kind = EV_END;
        else if (learn[idx] || seq_q == e) kind = EV_NEW;
        else if (seq_q > e)                kind = EV_GAP;
        else if (late)                     kind = EV_LATE;
        else if (next_q <= e)              kind = EV_DUP;
        else                               kind = EV_OVERLAP;
    end

    // the change the event makes once its frame is good
    logic          pend;
    ev_e           pend_ev;
    logic [IW-1:0] pend_idx;
    logic [63:0]   pend_next, pend_seq, pend_e;
    logic          v_have, v_ok;  // a verdict waiting for the header in flight

    wire in_flight = busy || hdr_valid || s1;
    wire apply     = v_have && !in_flight;

    always_ff @(posedge clk) begin
        ev_valid <= s1;
        if (s1) begin
            ev           <= kind;
            ev_sess      <= idx;
            ev_seq       <= seq_q;
            ev_count     <= cnt_q;
            ev_skip      <= kind == EV_OVERLAP ? 16'(e - seq_q) : '0;
            ev_gap_first <= kind == EV_GAP ? e : '0;
            ev_gap_count <= kind == EV_GAP ? seq_q - e : '0;
            pend         <= kind inside {EV_NEW, EV_OVERLAP, EV_GAP} && !(h_wr && h_idx == idx);
            pend_ev      <= kind;
            pend_idx     <= idx;
            pend_next    <= next_q;
            pend_seq     <= seq_q;
            pend_e       <= e;
        end
        if (end_valid) begin
            v_have <= 1'b1;
            v_ok   <= end_ok;
        end
        if (apply) begin
            v_have <= end_valid;  // a second verdict in the same cycle waits its turn
            pend   <= 1'b0;
            if (pend && v_ok) begin
                expected[pend_idx] <= pend_next;
                learn[pend_idx]    <= 1'b0;
                if (pend_ev == EV_GAP) begin
                    has_gap[pend_idx]   <= 1'b1;
                    gap_first[pend_idx] <= pend_e;
                    gap_end[pend_idx]   <= pend_seq;
                end
            end
        end
        if (h_wr) begin
            name[h_idx]     <= h_name;
            expected[h_idx] <= h_expected;
            valid[h_idx]    <= h_valid;
            learn[h_idx]    <= h_learn;
            has_gap[h_idx]  <= 1'b0;
            if (pend_idx == h_idx && !s1) pend <= 1'b0;  // (with s1, the event's own check)
        end
        h_rd_expected <= expected[h_rd_idx];
        h_rd_valid    <= valid[h_rd_idx];
        h_rd_learn    <= learn[h_rd_idx];
        if (rst) begin
            ev_valid <= 1'b0;
            pend     <= 1'b0;
            v_have   <= 1'b0;
            valid    <= '0;
            has_gap  <= '0;
        end
    end

endmodule

`default_nettype wire
