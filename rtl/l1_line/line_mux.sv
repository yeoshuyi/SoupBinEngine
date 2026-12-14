// Transmit mux: N frame sources share one MAC, frame by frame, highest priority first (input 0,
// the hot order path), with no gap inside a frame.
//
// - One register stage between every input and the MAC, so the mux adds no logic to the MAC's
//   own critical path. A source must keep tvalid high from a frame's first beat to its last: a gap
//   reaches the MAC, which aborts the frame.
// - Input 0's early start (s0_tstart) goes straight to the MAC, and its first beat is loaded in the
//   same cycle, so the start block leaves as the hot path fires and beat 0 follows one cycle later.
//   s0_started reports the MAC taking input 0's start.
// - Input 0 goes before another input's frame that the MAC hasn't started: that frame's first
//   beat, already in the register, is parked and sent first when the frame resumes, before any
//   other input's frame.
//   With preempt_en, input 0 also cuts a frame the MAC is sending: the MAC ends it with an error
//   block (line_preempt), the rest of that frame is taken from its source and dropped, and input
//   0's frame follows after the MAC's minimum gap.
// - tuser (poison) passes through with each frame's last beat; ttag (TAG_W bits, held for the
//   whole frame by its source) passes through with every beat, the cut frame's last one included.
// - stall_cycles[i] counts cycles input i had a frame waiting without being taken; preemptions
//   counts cut frames.
// Parameters : N (inputs, input 0 has priority and pre-empts), TAG_W (frame tag bits)
// Latency    : 1 cycle (the register stage); a cut adds about 4 cycles before input 0's frame
// Back-press.: per input tready, from the MAC's tready through the register stage
// Resources  : about 160 + 32 x N + 2 x TAG_W flip-flops, an (N + 1)-way (74 + TAG_W)-bit mux

`default_nettype none

module line_mux #(
    parameter int unsigned N     = 3,
    parameter int unsigned TAG_W = 1
) (
    input  wire                 clk,
    input  wire                 rst,
    input  wire                 preempt_en,

    input  wire  [N-1:0][63:0]  s_axis_tdata,
    input  wire  [N-1:0][7:0]   s_axis_tkeep,
    input  wire  [N-1:0]        s_axis_tvalid,
    output logic [N-1:0]        s_axis_tready,
    input  wire  [N-1:0]        s_axis_tlast,
    input  wire  [N-1:0]        s_axis_tuser,
    input  wire  [N-1:0][TAG_W-1:0] s_axis_ttag,
    input  wire                 s0_tstart,
    output logic                s0_started,

    output logic [63:0]         m_axis_tdata,
    output logic [7:0]          m_axis_tkeep,
    output logic                m_axis_tvalid,
    input  wire                 m_axis_tready,
    output logic                m_axis_tlast,
    output logic                m_axis_tuser,
    output logic [TAG_W-1:0]    m_axis_ttag,
    output logic                m_axis_tstart,
    input  wire                 m_started,     // the MAC took a frame start
    input  wire                 m_aborted,     // the MAC sent an error block

    output logic [N-1:0][31:0]  stall_cycles,
    output logic [31:0]         preemptions
);

    localparam int unsigned SW = N > 1 ? $clog2(N) : 1;

    function automatic logic [SW-1:0] index(input logic [N-1:0] onehot);
        for (int i = 0; i < N; i++) if (onehot[i]) return SW'(i);
        return '0;
    endfunction

    // ------------------------------------------------------------------ register stage
    logic          reg_valid, reg_last, reg_user;
    logic [63:0]   reg_data;
    logic [7:0]    reg_keep;
    logic [TAG_W-1:0] reg_tag;
    logic [SW-1:0] reg_src;

    // ------------------------------------------------------------------ arbitration and cutting
    logic [N-1:0]  grant, drain;
    logic          busy, begun, cutting, send_last, cut_done, cut_start, park;
    logic          sink_idle, parked;
    localparam int unsigned BW = 74 + TAG_W;  // a beat: data, keep, last, user, tag
    logic [BW-1:0] park_beat;
    logic [SW-1:0] park_src;

    wire [N-1:0]   req0      = N'(s_axis_tvalid[0] || s0_tstart);
    // While a frame is parked, only input 0 and that frame may take the port, so it resumes next.
    wire [N-1:0]   req_park  = N'(1) << park_src;
    wire [N-1:0]   req_all   = (s_axis_tvalid & ~drain) | req0 | (parked ? req_park : '0);
    wire [N-1:0]   req       = cutting ? '0 : parked ? req_all & (req0 | req_park) : req_all;
    wire [SW-1:0]  g         = index(grant);
    wire           unpark    = parked && park_src == g;  // the granted frame resumes: parked beat first
    wire [BW-1:0]  next_beat = unpark ? park_beat
                             : {s_axis_tdata[g], s_axis_tkeep[g], s_axis_tlast[g], s_axis_tuser[g],
                                s_axis_ttag[g]};
    wire           can_load  = (!reg_valid || m_axis_tready) && !cutting && grant != '0;
    wire           load      = can_load && (unpark || s_axis_tvalid[g]);
    wire           last_load = load && next_beat[TAG_W + 1];

    line_mux_arb #(.N(N)) arb_i (
        .clk(clk), .rst(rst), .req(req), .last_taken(last_load),
        .cut(cut_start || park),
        .grant(grant), .busy(busy)
    );

    // When input 0 wants the port while another input holds it: a frame whose first beat waits
    // for the MAC to start it is parked; one the MAC is sending, with beats still to come, is cut.
    // (A frame that hasn't loaded a beat yet loads it first, then is parked.)
    wire   others    = busy && !grant[0] && req0[0] && !cutting;
    wire   on_wire   = !sink_idle || m_started;
    assign park      = others && begun && !last_load && !on_wire && reg_valid && !load;
    assign cut_start = others && begun && !last_load && on_wire && preempt_en;

    line_preempt preempt_i (
        .clk(clk), .rst(rst), .start(cut_start), .sink_started(m_started),
        .sink_aborted(m_aborted), .last_taken(m_axis_tvalid && m_axis_tready && m_axis_tlast),
        .active(cutting), .send_last(send_last), .done(cut_done), .sink_idle(sink_idle)
    );

    for (genvar i = 0; i < N; i++) begin : g_ready
        assign s_axis_tready[i] = (load && !unpark && g == SW'(i)) || drain[i];
    end

    always_ff @(posedge clk) begin
        if (load) begin
            reg_valid <= 1'b1;
            {reg_data, reg_keep, reg_last, reg_user, reg_tag} <= next_beat;
            reg_src   <= g;
            if (unpark) parked <= 1'b0;
        end else if (m_axis_tready) begin
            reg_valid <= 1'b0;
        end
        if (park) begin
            // The MAC hasn't started this frame: keep its first beat for when it resumes.
            parked    <= 1'b1;
            park_beat <= {reg_data, reg_keep, reg_last, reg_user, reg_tag};
            park_src  <= reg_src;
            reg_valid <= 1'b0;
            begun     <= 1'b0;
        end
        for (int i = 0; i < N; i++) begin
            // The cut frame's remaining beats are taken from its source and dropped.
            if (cut_start && grant[i]) drain[i] <= 1'b1;
            if (drain[i] && s_axis_tvalid[i] && s_axis_tlast[i]) drain[i] <= 1'b0;
        end
        if (load) begun <= !last_load;  // the granted frame has beats in flight
        if (cut_start) begin
            reg_valid <= 1'b0;
            begun     <= 1'b0;
        end
        if (rst) begin
            reg_valid <= 1'b0;
            begun     <= 1'b0;
            parked    <= 1'b0;
            drain     <= '0;
        end
    end

    assign m_axis_tvalid = (reg_valid && !cutting) || send_last;
    assign m_axis_tdata  = reg_data;
    assign m_axis_tkeep  = send_last ? 8'hFF : reg_keep;
    assign m_axis_tlast  = send_last || reg_last;
    assign m_axis_tuser  = send_last || reg_user;
    assign m_axis_ttag   = reg_tag;
    assign m_axis_tstart = s0_tstart && grant[0] && !cutting;
    assign s0_started    = m_started && (reg_valid ? reg_src == '0 : grant[0]);

    // ------------------------------------------------------------------ counters
    always_ff @(posedge clk) begin
        for (int i = 0; i < N; i++) begin
            if ((s_axis_tvalid[i] || (i == 0 && s0_tstart)) && !s_axis_tready[i] && !drain[i]) begin
                stall_cycles[i] <= stall_cycles[i] + 32'd1;
            end
        end
        if (cut_start) preemptions <= preemptions + 32'd1;
        if (rst) begin
            stall_cycles <= '0;
            preemptions  <= '0;
        end
    end

    wire unused_ok = &{1'b0, cut_done, 1'b0};

endmodule

`default_nettype wire
