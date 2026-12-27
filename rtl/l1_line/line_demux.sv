// Receive classifier: routes each frame to the sinks its header matches in a table.
//
// line_classify decides as the frame arrives: the lowest-numbered table entry that matches its
// header sends it to that entry's sinks, plus the host sink if its mirror bit is set; with no match
// it goes to the host sink alone. An entry with no sinks and no mirror drops what it matches.
// Frames are held in a small buffer until their decision is made (after byte 37), then sent in
// order.
// Input: frames aligned to lane 0 with no back-pressure (eth_rx_strip_fcs's output: no FCS, tuser
// on the last beat for a bad frame), with per-frame metadata on s_meta (for example its start
// time) valid with the first beat. Output: one shared stream, with a tvalid per sink, and the
// deciding entry on m_class (ENTRIES for none) and the frame's metadata on m_meta, both with the
// first beat and held to the last. The buffer only fills
// if the input runs faster than one beat per cycle; overflow is sticky in case it ever does.
// Parameters : ENTRIES (table size), SINKS (at most line_pkg::MAX_SINKS), HOST_SINK (default sink),
//              DEPTH (buffer beats, power of 2), META_W (metadata bits)
// Latency    : first beat out 2 cycles after the beat holding byte 37 (6 cycles after the first
//              beat with no input gaps), then one beat per cycle; not on the hot path
// Back-press.: none
// Resources  : line_classify, DEPTH x (75 + SINKS + 4 + META_W) + 4 x META_W LUTRAM
//              bits, about 200 + META_W flip-flops

`default_nettype none

module line_demux
    import line_pkg::*;
#(
    parameter int unsigned ENTRIES   = 8,
    parameter int unsigned SINKS     = 4,
    parameter int unsigned HOST_SINK = 0,
    parameter int unsigned DEPTH     = 16,
    parameter int unsigned META_W    = 1
) (
    input  wire                     clk,
    input  wire                     rst,
    input  match_entry_t [ENTRIES-1:0] entries,

    input  wire  [63:0]             s_axis_tdata,
    input  wire  [7:0]              s_axis_tkeep,
    input  wire                     s_axis_tvalid,
    input  wire                     s_axis_tlast,
    input  wire                     s_axis_tuser,
    input  wire  [META_W-1:0]       s_meta,

    output logic [63:0]             m_axis_tdata,
    output logic [7:0]              m_axis_tkeep,
    output logic [SINKS-1:0]        m_axis_tvalid,
    output logic                    m_axis_tlast,
    output logic                    m_axis_tuser,
    output logic [$clog2(ENTRIES+1)-1:0] m_class,
    output logic [META_W-1:0]       m_meta,

    output logic                    overflow
);

    if (SINKS > MAX_SINKS || HOST_SINK >= SINKS) begin : g_bad_sinks
        $error("line_demux: SINKS must be at most MAX_SINKS and HOST_SINK below SINKS");
    end

    localparam int unsigned CW = $clog2(ENTRIES + 1);

    // ------------------------------------------------------------------ decision
    logic             decided;
    logic [SINKS-1:0] route;
    logic [CW-1:0]    route_class;

    line_classify #(
        .ENTRIES(ENTRIES), .SINKS(SINKS), .HOST_SINK(HOST_SINK), .HOT_SINK(HOST_SINK)
    ) classify_i (
        .clk(clk), .rst(rst), .entries(entries),
        .tdata(s_axis_tdata), .tkeep(s_axis_tkeep), .tvalid(s_axis_tvalid), .tlast(s_axis_tlast),
        .class_valid(decided), .class_hot(), .class_route(route), .class_entry(route_class)
    );

    // Each frame's metadata, queued at its first beat and paired with its decision (a decision can
    // come after the next frame has started: a runt is decided 2 cycles after its last beat).
    logic              in_frame;
    logic [META_W-1:0] meta_head;
    logic              meta_empty, meta_full, meta_overflow;

    fifo_sync #(.WIDTH(META_W), .DEPTH(4)) metas_i (
        .clk(clk), .rst(rst), .wr_en(s_axis_tvalid && !in_frame), .wr_data(s_meta),
        .full(meta_full), .overflow(meta_overflow), .rd_en(decided), .rd_data(meta_head),
        .empty(meta_empty), .count()
    );

    always_ff @(posedge clk) begin
        if (s_axis_tvalid) in_frame <= !s_axis_tlast;
        if (rst) in_frame <= 1'b0;
    end

    // ------------------------------------------------------------------ buffers
    logic [META_W+SINKS+CW-1:0] dec_head;
    logic                dec_empty, dec_overflow, dec_full;
    logic [73:0]         beat_head;
    logic                beat_empty, beat_overflow, beat_full;
    logic                pop, out_frame;
    logic [SINKS-1:0]    frame_route;

    wire take_decision = pop && !out_frame;

    fifo_sync #(.WIDTH(META_W + SINKS + CW), .DEPTH(DEPTH)) decisions_i (
        .clk(clk), .rst(rst), .wr_en(decided), .wr_data({meta_head, route, route_class}),
        .full(dec_full), .overflow(dec_overflow), .rd_en(take_decision), .rd_data(dec_head),
        .empty(dec_empty), .count()
    );

    fifo_sync #(.WIDTH(74), .DEPTH(DEPTH)) beats_i (
        .clk(clk), .rst(rst), .wr_en(s_axis_tvalid),
        .wr_data({s_axis_tdata, s_axis_tkeep, s_axis_tlast, s_axis_tuser}),
        .full(beat_full), .overflow(beat_overflow), .rd_en(pop), .rd_data(beat_head),
        .empty(beat_empty), .count()
    );

    // A frame's first beat waits for its decision; the rest follow at one beat per cycle.
    assign pop = !beat_empty && (out_frame || !dec_empty);

    wire              head_last = beat_head[1];
    wire [SINKS-1:0]  head_route = out_frame ? frame_route : dec_head[CW +: SINKS];

    always_ff @(posedge clk) begin
        m_axis_tvalid <= pop ? head_route : '0;
        {m_axis_tdata, m_axis_tkeep, m_axis_tlast, m_axis_tuser} <= beat_head;
        if (take_decision) begin
            frame_route <= dec_head[CW +: SINKS];
            m_class     <= dec_head[CW-1:0];
            m_meta      <= dec_head[CW + SINKS +: META_W];
        end
        if (pop) out_frame <= !head_last;
        if (beat_overflow || dec_overflow || meta_overflow) overflow <= 1'b1;
        if (rst) begin
            m_axis_tvalid <= '0;
            out_frame     <= 1'b0;
            overflow      <= 1'b0;
        end
    end

    wire unused_ok = &{1'b0, dec_full, beat_full, meta_full, meta_empty, 1'b0};

endmodule

`default_nettype wire
