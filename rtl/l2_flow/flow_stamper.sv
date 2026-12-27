// Stamps the order port's frames for the flows the card owns, between the transmit mux and the MAC,
// and advances a flow only by frames that reach the wire whole.
//
// Every beat carries the frame's tag: s_hot (a frame already pre-stamped by the hot path), s_stamp
// (a frame asking to be stamped, from the host or the hot path), s_ctr (the frame carries the app
// counter), s_flow and s_from0 (the frame came from the hot input; it only passes through, as
// m_hot, for the taps after the stamper). At a frame's first beat the flow's state is read from
// flow_table (st_flow, st, st_ctr). If the card owns the flow and the frame is hot (s_hot) or
// tagged for stamping (s_stamp), it is tracked (frm_begin, so the flow's owner can't flip under
// it) and:
// - a frame with s_stamp and not s_hot gets the IP ID, SEQ, ACK and, with s_ctr, the counter
//   written in as its bytes pass, and both checksums fixed by adding the new values (RFC 1624 with
//   old words of zero). Its source, a template or a stamped hot frame, leaves those fields zero
//   and computes its checksums that way.
//   It is checked as it passes, and poisoned (tuser on its last beat, so it fails FCS) if its
//   4-tuple isn't the flow's, it has IPv4 or TCP options, or with s_ctr its payload byte type_off
//   isn't type_val;
// - an s_hot frame passes untouched.
// At the last beat, frm_end commits the frame unless it was poisoned (by its source or here) or the
// MAC aborted it (m_aborted: a pre-emption cut): SEQ advances by the payload, plus one for SYN or
// FIN; the IP ID by one; the counter if s_ctr. A frame of a flow the card doesn't own passes
// untouched and untracked.
// A frame from the hot input that is stamped here reports the SEQ written into it: m_seq_valid
// pulses once, with m_seq, at its first beat, whether or not the frame is poisoned later. No other
// frame pulses: not the host's, not one already stamped (s_hot), not one of a flow the card
// doesn't own.
// The layout is fixed: Ethernet, IPv4 and TCP without options, the payload from byte 54; the
// counter at payload offset cfg.offset. The stream passes straight through, tstart included.
// Parameters : N (flows, as flow_table)
// Latency    : 0; m_seq_valid and m_seq 1 cycle after the first-beat handshake
// Back-press.: s_axis_tready = m_axis_tready
// Resources  : about 200 flip-flops, per-lane byte multiplexers, two checksum adds

`default_nettype none

module flow_stamper
    import flow_pkg::*;
#(
    parameter int unsigned N = 4,
    localparam int unsigned FW = N > 1 ? $clog2(N) : 1
) (
    input  wire              clk,
    input  wire              rst,

    input  wire  [63:0]      s_axis_tdata,
    input  wire  [7:0]       s_axis_tkeep,
    input  wire              s_axis_tvalid,
    output logic             s_axis_tready,
    input  wire              s_axis_tlast,
    input  wire              s_axis_tuser,
    input  wire              s_axis_tstart,
    input  wire              s_hot,
    input  wire              s_stamp,
    input  wire              s_ctr,
    input  wire  [FW-1:0]    s_flow,
    input  wire              s_from0,

    output logic [63:0]      m_axis_tdata,
    output logic [7:0]       m_axis_tkeep,
    output logic             m_axis_tvalid,
    input  wire              m_axis_tready,
    output logic             m_axis_tlast,
    output logic             m_axis_tuser,
    output logic             m_axis_tstart,
    output logic             m_hot,          // the m_axis frame came from the hot input
    input  wire              m_aborted,
    output logic             m_seq_valid,
    output logic [31:0]      m_seq,

    output logic [FW-1:0]    st_flow,
    input  var flow_t        st,
    input  wire  [127:0]     st_ctr,
    output logic             frm_begin,
    output logic [FW-1:0]    frm_begin_flow,
    output logic             frm_end,
    output logic [FW-1:0]    frm_end_flow,
    output logic             frm_commit,
    output logic [15:0]      frm_seq_adv,
    output logic             frm_ctr_used
);

    localparam int unsigned PAYLOAD = 54, IP_CS = 24, TCP_CS = 50, TCP_START = 34;
    localparam int unsigned IP_CS_BEAT = IP_CS / 8 * 8, TCP_CS_BEAT = TCP_CS / 8 * 8;

    wire take  = s_axis_tvalid && s_axis_tready;

    // ------------------------------------------------------------------ per frame
    logic          in_frame;
    logic [12:0]   beat;
    logic          track, stamp, ctr, hot_q, bad, aborted, summed;
    logic [FW-1:0] flow_q;
    logic [15:0]   ip_id;
    logic [31:0]   seq, ack;
    logic [127:0]  ctr_v;
    logic [4:0]    ctr_w;
    logic [15:0]   ctr_off;      // frame byte of the counter
    flow_key_t     key;
    logic          type_en;
    logic [15:0]   type_at;
    logic [7:0]    type_val;
    logic [15:0]   total_len;
    logic [1:0]    syn_fin;
    logic [15:0]   ip_delta, tcp_delta;
    logic [8:0]    stamp_q [8];  // the current beat's stamp bytes: write flag, value
    logic [20:0]   ctr_sum;
    logic          summed2;

    wire first = !in_frame;
    assign st_flow = first ? s_flow : flow_q;
    wire owned = st.enable && st.fpga;

    assign m_seq = seq;

    // The counter's bytes as 16-bit words on the TCP checksum's grid, summed.
    function automatic logic [20:0] ctr_words(input logic [127:0] v, input logic [4:0] w,
                                              input bit odd);
        logic [20:0] acc;
        acc = '0;
        for (int unsigned b = 0; b < 16; b++) begin
            if (b < 32'(w)) begin
                logic [7:0] byt;
                byt = v[8*(32'(w)-1-b) +: 8];
                if (((b + (odd ? 1 : 0)) % 2) == 0) acc += {5'd0, byt, 8'd0};
                else                                acc += {13'd0, byt};
            end
        end
        return acc;
    endfunction

    function automatic logic [15:0] fold(input logic [22:0] v);
        logic [16:0] a;
        a = 17'(v[15:0]) + 17'(v[22:16]);
        return a[15:0] + 16'(a[16]);
    endfunction

    // The table hears of a frame on the beats that start and end it, so it changes on the same edge:
    // a frame of the same flow right behind reads the new state, and an owner flip can't slip in
    // under a frame that has begun.
    wire track_now = first ? owned && (s_hot || s_stamp) : track;
    always_comb begin
        frm_begin      = take && first && owned && (s_hot || s_stamp);
        frm_begin_flow = s_flow;
        frm_end        = take && s_axis_tlast && track_now;
        frm_end_flow   = first ? s_flow : flow_q;
        frm_commit     = !(s_axis_tuser || bad || bad_now || aborted || m_aborted);
        frm_seq_adv    = total_len - 16'd40 + 16'(syn_fin[1]) + 16'(syn_fin[0]);
        frm_ctr_used   = first ? s_ctr : ctr;
    end

    always_ff @(posedge clk) begin
        m_seq_valid <= take && first && owned && s_from0 && s_stamp && !s_hot;
        if (m_aborted && in_frame) aborted <= 1'b1;
        if (take) begin
            in_frame <= !s_axis_tlast;
            beat     <= s_axis_tlast ? '0 : beat + 13'd1;
            if (first) begin
                track    <= owned && (s_hot || s_stamp);
                stamp    <= owned && !s_hot && s_stamp;
                ctr      <= s_ctr;
                hot_q    <= s_hot;
                flow_q   <= s_flow;
                ip_id    <= st.ip_id;
                seq      <= st.seq;
                ack      <= st.ack;
                ctr_v    <= st_ctr;
                ctr_w    <= s_ctr ? st.cfg.width : 5'd0;
                ctr_off  <= 16'(PAYLOAD) + st.cfg.offset;
                key      <= st.key;
                type_en  <= st.cfg.type_en;
                type_at  <= 16'(PAYLOAD) + st.cfg.type_off;
                type_val <= st.cfg.type_val;
                bad      <= 1'b0;
                aborted  <= 1'b0;
                summed   <= 1'b0;
            end
            if (bad_now) bad <= 1'b1;
            // The next beat's stamp bytes, worked out now so the beat itself only selects them
            // (the bus feeds the MAC's transmit path directly). At the first beat the flow's
            // values come straight from the table.
            for (int unsigned j = 0; j < 8; j++) begin
                logic [15:0] nb;
                nb = first ? 16'(8 + j) : base + 16'(8 + j);
                if (first)
                    stamp_q[j] <= stamp_byte(nb, st.ip_id, st.seq, st.ack, st_ctr,
                                             s_ctr ? st.cfg.width : 5'd0,
                                             16'(PAYLOAD) + st.cfg.offset);
                else
                    stamp_q[j] <= stamp_byte(nb, ip_id, seq, ack, ctr_v, ctr_w, ctr_off);
            end
            // Fields the frame's end needs: the IPv4 total length (bytes 16-17), SYN and FIN (47).
            for (int unsigned j = 0; j < 8; j++) begin
                logic [15:0] o;
                o = 16'({beat, 3'b000}) + 16'(j);
                if (s_axis_tkeep[j]) begin
                    if (o == 16'd16) total_len[15:8] <= s_axis_tdata[8*j +: 8];
                    if (o == 16'd17) total_len[7:0]  <= s_axis_tdata[8*j +: 8];
                    if (o == 16'd47) syn_fin <= s_axis_tdata[8*j +: 2];
                end
            end
        end
        // Over the two cycles after the first beat, the checksums' changes from the latched values
        // (the IPv4 checksum passes in beat 3, TCP's in beat 6).
        if (in_frame && !summed) begin
            ip_delta  <= fold(23'(ip_id));
            ctr_sum   <= ctr_words(ctr_v, ctr_w, ((ctr_off - 16'(TCP_START)) % 2) != 0);
            summed    <= 1'b1;
            summed2   <= 1'b0;
        end
        if (summed && !summed2) begin
            tcp_delta <= fold(23'(seq[31:16]) + 23'(seq[15:0]) + 23'(ack[31:16]) + 23'(ack[15:0])
                              + 23'(ctr_sum));
            summed2   <= 1'b1;
        end
        if (rst) begin
            in_frame    <= 1'b0;
            beat        <= '0;
            track       <= 1'b0;
            m_seq_valid <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ the beat on the bus
    logic        bad_now;   // a check failed in this beat
    logic [15:0] base;
    assign base = 16'({beat, 3'b000});

    // The value to write at frame byte o, if any, from a flow's values.
    function automatic logic [8:0] stamp_byte(
        input logic [15:0] o, input logic [15:0] id, input logic [31:0] sq, input logic [31:0] ak,
        input logic [127:0] cv, input logic [4:0] cw, input logic [15:0] co
    );
        logic [15:0] k;
        if (o == 16'd18) return {1'b1, id[15:8]};
        if (o == 16'd19) return {1'b1, id[7:0]};
        if (o >= 16'd38 && o < 16'd42) begin
            k = o - 16'd38;
            return {1'b1, sq[8*(32'd3 - 32'(k[1:0])) +: 8]};
        end
        if (o >= 16'd42 && o < 16'd46) begin
            k = o - 16'd42;
            return {1'b1, ak[8*(32'd3 - 32'(k[1:0])) +: 8]};
        end
        k = o - co;
        if (o >= co && k < 16'(cw)) return {1'b1, cv[8*(32'(cw)-1-32'(k[3:0])) +: 8]};
        return 9'd0;
    endfunction

    // A fixed checksum, from the checksum word on the bus and its change.
    function automatic logic [15:0] fixed(input logic [15:0] hc, input logic [15:0] delta);
        logic [15:0] not_hc;
        logic [16:0] s;
        not_hc = ~hc;
        s      = 17'(not_hc) + 17'(delta);
        return ~(s[15:0] + 16'(s[16]));
    endfunction

    always_comb begin
        logic [15:0] o;
        logic [8:0]  sb;
        logic [15:0] hc;
        logic [95:0] k96;
        logic [7:0]  b, want;
        o    = '0;
        sb   = '0;
        k96  = key;
        b    = '0;
        want = '0;
        s_axis_tready = m_axis_tready;
        m_hot         = s_from0;
        m_axis_tvalid = s_axis_tvalid;
        m_axis_tkeep  = s_axis_tkeep;
        m_axis_tlast  = s_axis_tlast;
        m_axis_tstart = s_axis_tstart;
        m_axis_tdata  = s_axis_tdata;
        bad_now       = 1'b0;
        hc            = '0;
        for (int unsigned j = 0; j < 8; j++) begin
            o  = base + 16'(j);
            b  = s_axis_tdata[8*j +: 8];
            sb = stamp_q[j];
            if (!first && stamp && s_axis_tkeep[j]) begin
                if (sb[8]) m_axis_tdata[8*j +: 8] = sb[7:0];
                // Checks: no options, the flow's 4-tuple, the message type.
                if (o == 16'd14 && b != 8'h45) bad_now = 1'b1;
                if (o == 16'd46 && b[7:4] != 4'd5) bad_now = 1'b1;
                want = k96[8*(37 - 32'(o[5:0])) +: 8];
                if (o >= 16'd26 && o < 16'd38 && b != want) bad_now = 1'b1;
                if (ctr && type_en && o == type_at && b != type_val) bad_now = 1'b1;
            end
        end
        // The checksums are whole words of one beat (even offsets).
        if (!first && stamp && base == 16'(IP_CS_BEAT)) begin
            hc = {s_axis_tdata[8*(IP_CS%8) +: 8], s_axis_tdata[8*(IP_CS%8+1) +: 8]};
            {m_axis_tdata[8*(IP_CS%8) +: 8], m_axis_tdata[8*(IP_CS%8+1) +: 8]} = fixed(hc, ip_delta);
        end
        if (!first && stamp && base == 16'(TCP_CS_BEAT)) begin
            hc = {s_axis_tdata[8*(TCP_CS%8) +: 8], s_axis_tdata[8*(TCP_CS%8+1) +: 8]};
            {m_axis_tdata[8*(TCP_CS%8) +: 8], m_axis_tdata[8*(TCP_CS%8+1) +: 8]} =
                fixed(hc, tcp_delta);
        end
        m_axis_tuser = s_axis_tuser || (s_axis_tlast && stamp && !first && (bad || bad_now));
    end

    // The counter comes as its wire bytes (st_ctr); the table keeps the rest.
    wire unused_ok = &{1'b0, hot_q, st.ctr, st.wrapped, 1'b0};

endmodule

`default_nettype wire
