// Frames for the host, into a ring of 2 KB slots that the host drains in its own clock.
//
// Input: the receive classifier's host sink (no back-pressure, no FCS, tuser on the last beat for a
// bad frame), with the line port and the frame's start time (line_ts) valid with the first beat.
// Each frame goes into one slot, with a header (host_pkt_pkg::pkt_hdr_t: length in bytes, bad flag,
// port, start time) in a separate header RAM. A frame that finds the ring full, or that is longer
// than a slot, is dropped and counted. The host side runs in host_clk: it reads data words
// (word k of slot s at host_rd_addr = s * SLOT_WORDS + k) and headers, sees host_head (frames
// written, wrapping at 2 x SLOTS) and the drop counts, and writes host_tail as it frees slots.
// Resets: rst and host_rst clear the ring on both sides and must come together (ring_reset_bridge);
// frame_rst, a reset of the line side alone, drops a frame in progress and keeps the ring.
// Parameters : SLOTS, SLOT_WORDS (powers of 2; 256 words = 2 KB)
// Latency    : a frame is readable once host_head moves past it, about 4 host_clk cycles after
//              its last beat; host reads return 1 host_clk cycle after the enable
// Back-press.: none
// Resources  : SLOTS x SLOT_WORDS x 64 bits of block RAM, SLOTS x 128 bits of distributed RAM,
//              ring_writer, four index crossings

`default_nettype none

module host_pkt_rx
    import host_pkt_pkg::*;
#(
    parameter int unsigned SLOTS      = 64,
    parameter int unsigned SLOT_WORDS = 256,
    localparam int unsigned IW        = $clog2(SLOTS),
    localparam int unsigned AW        = IW + $clog2(SLOT_WORDS)
) (
    input  wire              clk,
    input  wire              rst,
    input  wire              frame_rst,
    input  wire  [1:0]       port,
    input  wire  [63:0]      ts_sof,
    input  wire  [63:0]      s_axis_tdata,
    input  wire  [7:0]       s_axis_tkeep,
    input  wire              s_axis_tvalid,
    input  wire              s_axis_tlast,
    input  wire              s_axis_tuser,

    input  wire              host_clk,
    input  wire              host_rst,
    input  wire              host_rd_en,
    input  wire  [AW-1:0]    host_rd_addr,
    output logic [63:0]      host_rd_data,
    input  wire              host_hdr_rd_en,
    input  wire  [IW-1:0]    host_hdr_rd_addr,
    output pkt_hdr_t         host_hdr_rd_data,
    output logic [IW:0]      host_head,
    input  wire  [IW:0]      host_tail,
    output logic [31:0]      host_drops,
    output logic [31:0]      host_oversize
);

    // ------------------------------------------------------------------ frame header
    logic        in_frame;
    logic [15:0] bytes;
    logic [63:0] ts;

    wire [15:0] total = (in_frame ? bytes : '0) + 16'($countones(s_axis_tkeep));
    wire [63:0] frame_ts = in_frame ? ts : ts_sof;
    pkt_hdr_t hdr;
    assign hdr = '{ts_sof: frame_ts, reserved: '0, stamp: 1'b0, ctr: 1'b0, flow: '0, port: port,
                   poison: 1'b0, bad: s_axis_tuser, length: total};

    always_ff @(posedge clk) begin
        if (s_axis_tvalid) begin
            in_frame <= !s_axis_tlast;
            bytes    <= total;
            if (!in_frame) ts <= ts_sof;
        end
        if (rst || frame_rst) in_frame <= 1'b0;
    end

    // ------------------------------------------------------------------ ring
    logic [IW:0]   head, tail;
    logic          we, hdr_we;
    logic [AW-1:0] waddr;
    logic [IW-1:0] hdr_waddr;
    logic [63:0]   wdata;
    logic [127:0]  hdr_wdata;
    logic [31:0]   drops, oversize;

    ring_writer #(.W(64), .SLOTS(SLOTS), .SLOT_WORDS(SLOT_WORDS), .HDR_W(128)) writer_i (
        .clk(clk), .rst(rst), .frame_rst(frame_rst), .in_valid(s_axis_tvalid),
        .in_data(s_axis_tdata),
        .in_last(s_axis_tlast), .in_hdr(hdr), .tail(tail), .head(head),
        .ram_we(we), .ram_addr(waddr), .ram_data(wdata),
        .hdr_we(hdr_we), .hdr_addr(hdr_waddr), .hdr_data(hdr_wdata),
        .drops(drops), .oversize(oversize)
    );

    ram_dp #(.W(64), .DEPTH(SLOTS * SLOT_WORDS)) data_i (
        .wr_clk(clk), .wr_en(we), .wr_addr(waddr), .wr_data(wdata),
        .rd_clk(host_clk), .rd_en(host_rd_en), .rd_addr(host_rd_addr), .rd_data(host_rd_data)
    );

    ram_dp #(.W(128), .DEPTH(SLOTS), .BLOCK(1'b0)) hdr_i (
        .wr_clk(clk), .wr_en(hdr_we), .wr_addr(hdr_waddr), .wr_data(hdr_wdata),
        .rd_clk(host_clk), .rd_en(host_hdr_rd_en), .rd_addr(host_hdr_rd_addr),
        .rd_data(host_hdr_rd_data)
    );

    // ------------------------------------------------------------------ indices and counts
    bsp_cdc_gray_count #(.WIDTH(IW + 1)) head_cdc_i (
        .src_clk(clk), .src_count(head), .dst_clk(host_clk), .dst_count(host_head)
    );
    bsp_cdc_gray_count #(.WIDTH(32)) drops_cdc_i (
        .src_clk(clk), .src_count(drops), .dst_clk(host_clk), .dst_count(host_drops)
    );
    bsp_cdc_gray_count #(.WIDTH(32)) oversize_cdc_i (
        .src_clk(clk), .src_count(oversize), .dst_clk(host_clk), .dst_count(host_oversize)
    );
    ring_index_cdc #(.W(IW + 1)) tail_cdc_i (
        .src_clk(host_clk), .src_rst(host_rst), .src_index(host_tail), .dst_clk(clk),
        .dst_index(tail)
    );

endmodule

`default_nettype wire
