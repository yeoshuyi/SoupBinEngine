// The TCP flows of the order port, which the host sets up and hands to the FPGA (flow_pkg).
//
// Host side:
// - host_wr sets one field of a flow. While the FPGA owns a flow, only F_ACK may be written (the
//   host tracks inbound ACKs); any other write is refused with host_refused. Write a flow, then
//   hand it over.
// - own_req asks for a flow's owner to become own_fpga. The flip waits until no frame of that
//   flow is in progress (between frm_begin and frm_end), so it is atomic under traffic;
//   own_pending shows it waiting. After taking a flow back, read its state (rd_flow, rd).
// Datapath side:
// - lk_key finds a frame's flow among the enabled entries: lk_hit, lk_flow (combinational).
// - st_flow gives a flow's state (st) and its counter's bytes as they go on the wire (st_ctr:
//   right-aligned, width bytes), combinationally.
// - owned marks the flows that are enabled and the FPGA's, and keys gives every flow's 4-tuple,
//   for logic that watches traffic of the card's flows (flow_watch).
// - frm_begin marks a frame of a flow in progress; frm_end finishes it. With frm_commit, SEQ
//   advances by frm_seq_adv (payload bytes, plus one for SYN or FIN), the IP ID by one, and the
//   counter by one if frm_ctr_used (it was stamped into the frame); without, nothing changes (a
//   poisoned or pre-empted frame leaves no gap). A counter that steps past its last value wraps
//   and sets wrapped.
// One frame is in progress at a time; a frm_end and the next frm_begin may share a cycle.
// Resets: rst clears the table; frm_rst (a reset of the datapath alone) abandons the frame in
// progress, which ends no frame and changes no flow, so a flow's waiting hand-over can go ahead.
// Parameters : N (flows, 1..16)
// Latency    : state changes 1 cycle after a write, a flip or frm_end; lookups, reads, owned and
//              keys 0
// Back-press.: n/a
// Resources  : N x 300 flip-flops, N 96-bit key comparators

`default_nettype none

module flow_table
    import flow_pkg::*;
#(
    parameter int unsigned N = 4,
    localparam int unsigned FW = N > 1 ? $clog2(N) : 1
) (
    input  wire              clk,
    input  wire              rst,

    input  wire              host_wr,
    input  wire  [FW-1:0]    host_wr_flow,
    input  var field_t       host_wr_field,
    input  wire  [63:0]      host_wr_value,
    output logic             host_refused,
    input  wire              own_req,
    input  wire  [FW-1:0]    own_flow,
    input  wire              own_fpga,
    output logic [N-1:0]     own_pending,
    input  wire  [FW-1:0]    rd_flow,
    output flow_t            rd,

    input  var flow_key_t    lk_key,
    output logic             lk_hit,
    output logic [FW-1:0]    lk_flow,
    input  wire  [FW-1:0]    st_flow,
    output flow_t            st,
    output logic [127:0]     st_ctr,
    output logic [N-1:0]     owned,
    output flow_key_t [N-1:0] keys,

    input  wire              frm_begin,
    input  wire  [FW-1:0]    frm_begin_flow,
    input  wire              frm_end,
    input  wire  [FW-1:0]    frm_end_flow,
    input  wire              frm_commit,
    input  wire  [15:0]      frm_seq_adv,
    input  wire              frm_ctr_used,
    input  wire              frm_rst
);

    if (N < 1 || N > 16) begin : g_bad
        $error("flow_table: N must be 1..16");
    end

    flow_t        f [N];
    logic [N-1:0] busy, want_fpga;

    // ------------------------------------------------------------------ lookup and reads
    always_comb begin
        lk_hit  = 1'b0;
        lk_flow = '0;
        for (int i = N - 1; i >= 0; i--) begin  // the lowest matching entry wins
            if (f[i].enable && f[i].key == lk_key) begin
                lk_hit  = 1'b1;
                lk_flow = FW'(i);
            end
        end
    end
    assign rd = f[rd_flow];
    assign st = f[st_flow];
    for (genvar i = 0; i < N; i++) begin : g_flow
        assign owned[i] = f[i].enable && f[i].fpga;
        assign keys[i]  = f[i].key;
    end

    // The counter as its bytes go on the wire.
    function automatic logic [127:0] ctr_bytes(input logic [63:0] v, input ctr_fmt_t fmt,
                                               input logic [4:0] width);
        logic [127:0] out;
        out = '0;
        for (int unsigned i = 0; i < 16; i++) begin
            if (i < 32'(width)) begin
                logic [7:0] b;
                if (fmt == CTR_BIN) begin
                    b = i < 8 ? v[8*i +: 8] : 8'd0;
                end else begin
                    logic [3:0] d;
                    d = v[4*i +: 4];
                    b = d < 4'd10 ? 8'h30 + 8'(d) : 8'h41 + 8'(d) - 8'd10;
                end
                out[8*i +: 8] = b;  // byte i from the end: the value is right-aligned
            end
        end
        return out;
    endfunction
    assign st_ctr = ctr_bytes(st.ctr, st.cfg.fmt, st.cfg.width);

    // The counter after one step, and whether it wrapped.
    function automatic logic [64:0] ctr_step(input logic [63:0] v, input ctr_fmt_t fmt,
                                             input logic [4:0] width);
        logic [63:0] next;
        logic        carry;
        next  = v;
        carry = 1'b1;
        if (fmt == CTR_BIN) begin
            for (int unsigned i = 0; i < 64; i++) begin
                if (i < 8 * 32'(width)) begin
                    next[i] = v[i] ^ carry;
                    carry   = carry & v[i];
                end
            end
        end else begin
            for (int unsigned i = 0; i < 16; i++) begin
                if (i < 32'(width)) begin
                    logic [3:0] d, top;
                    d   = v[4*i +: 4];
                    top = fmt == CTR_DEC ? 4'd9 : 4'd15;
                    if (carry) next[4*i +: 4] = d == top ? 4'd0 : d + 4'd1;
                    carry = carry && d == top;
                end
            end
        end
        return {carry, next};
    endfunction

    // ------------------------------------------------------------------ changes
    always_ff @(posedge clk) begin
        host_refused <= 1'b0;
        if (own_req) want_fpga[own_flow] <= own_fpga;
        if (own_req && f[own_flow].fpga != own_fpga) own_pending[own_flow] <= 1'b1;
        for (int i = 0; i < N; i++) begin
            // A flip waits for the flow's frame to finish, and for no frame of it starting now.
            if (own_pending[i] && !busy[i] && !(frm_begin && frm_begin_flow == FW'(i))
                && !(own_req && own_flow == FW'(i))) begin
                f[i].fpga      <= want_fpga[i];
                own_pending[i] <= 1'b0;
            end
        end
        if (frm_end) begin
            busy[frm_end_flow] <= 1'b0;
            if (frm_commit) begin
                logic [64:0] stepped;
                stepped = ctr_step(f[frm_end_flow].ctr, f[frm_end_flow].cfg.fmt,
                                   f[frm_end_flow].cfg.width);
                f[frm_end_flow].seq   <= f[frm_end_flow].seq + 32'(frm_seq_adv);
                f[frm_end_flow].ip_id <= f[frm_end_flow].ip_id + 16'd1;
                if (frm_ctr_used) begin
                    f[frm_end_flow].ctr <= stepped[63:0];
                    if (stepped[64]) f[frm_end_flow].wrapped <= 1'b1;
                end
            end
        end
        if (frm_begin) busy[frm_begin_flow] <= 1'b1;
        if (frm_rst) busy <= '0;
        if (host_wr) begin
            if (f[host_wr_flow].fpga && host_wr_field != F_ACK) begin
                host_refused <= 1'b1;
            end else begin
                unique case (host_wr_field)
                    F_LOCAL_IP:  f[host_wr_flow].key.local_ip  <= host_wr_value[31:0];
                    F_REMOTE_IP: f[host_wr_flow].key.remote_ip <= host_wr_value[31:0];
                    F_PORTS: begin
                        f[host_wr_flow].key.local_port  <= host_wr_value[31:16];
                        f[host_wr_flow].key.remote_port <= host_wr_value[15:0];
                    end
                    F_SEQ:     f[host_wr_flow].seq    <= host_wr_value[31:0];
                    F_ACK:     f[host_wr_flow].ack    <= host_wr_value[31:0];
                    F_IP_ID:   f[host_wr_flow].ip_id  <= host_wr_value[15:0];
                    F_CTR: begin
                        f[host_wr_flow].ctr     <= host_wr_value;
                        f[host_wr_flow].wrapped <= 1'b0;
                    end
                    F_CTR_CFG: f[host_wr_flow].cfg    <= host_wr_value[$bits(ctr_cfg_t)-1:0];
                    F_ENABLE:  f[host_wr_flow].enable <= host_wr_value[0];
                    default: host_refused <= 1'b1;
                endcase
            end
        end
        if (rst) begin
            for (int i = 0; i < N; i++) begin
                f[i]           <= '0;
                busy[i]        <= 1'b0;
                own_pending[i] <= 1'b0;
                want_fpga[i]   <= 1'b0;
            end
            host_refused <= 1'b0;
        end
    end

endmodule

`default_nettype wire
