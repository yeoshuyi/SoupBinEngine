// Frames the host sends: written by the host into a ring of 2 KB slots, streamed to the line.
//
// The host side runs in host_clk: it writes a frame's data words (word k of slot s at
// host_wr_addr = s * SLOT_WORDS + k) and its header (host_pkt_pkg::pkt_hdr_t: length in bytes,
// poison), then advances host_head past it; host_tail shows the frames sent, whose slots are free
// again. On the line side ring_reader streams each frame with no gap inside it, tuser (poison) on
// the last beat and the header's stamp, ctr and flow on every beat (the frame's tag for the order
// port's stamper), into a transmit mux input. A frame of length 0, or longer than a slot, is skipped
// and counted. Resets: rst and host_rst clear the ring on both sides and must come together
// (ring_reset_bridge); frame_rst, a reset of the line side alone, abandons a frame in progress,
// which is sent again from its start, and keeps the ring.
// Parameters : SLOTS, SLOT_WORDS (powers of 2; 256 words = 2 KB)
// Latency    : first beat about 10 clk cycles after host_head moves past the frame
// Back-press.: m_axis_tready
// Resources  : SLOTS x SLOT_WORDS x 64 bits of block RAM, SLOTS x 128 bits of distributed RAM,
//              ring_reader, three index crossings

`default_nettype none

module host_pkt_tx
    import host_pkt_pkg::*;
#(
    parameter int unsigned SLOTS      = 64,
    parameter int unsigned SLOT_WORDS = 256,
    localparam int unsigned IW        = $clog2(SLOTS),
    localparam int unsigned AW        = IW + $clog2(SLOT_WORDS)
) (
    input  wire              host_clk,
    input  wire              host_rst,
    input  wire              host_wr_en,
    input  wire  [AW-1:0]    host_wr_addr,
    input  wire  [63:0]      host_wr_data,
    input  wire              host_hdr_wr_en,
    input  wire  [IW-1:0]    host_hdr_wr_addr,
    input  pkt_hdr_t         host_hdr_wr_data,
    input  wire  [IW:0]      host_head,
    output logic [IW:0]      host_tail,
    output logic [31:0]      host_bad_frames,

    input  wire              clk,
    input  wire              rst,
    input  wire              frame_rst,
    output logic [63:0]      m_axis_tdata,
    output logic [7:0]       m_axis_tkeep,
    output logic             m_axis_tvalid,
    input  wire              m_axis_tready,
    output logic             m_axis_tlast,
    output logic             m_axis_tuser,
    output logic             m_stamp,
    output logic             m_ctr,
    output logic [3:0]       m_flow
);

    logic [IW:0]   head, tail;
    logic          rd_en, hdr_rd_en;
    logic [AW-1:0] rd_addr;
    logic [IW-1:0] hdr_rd_addr;
    logic [63:0]   rd_data;
    pkt_hdr_t      hdr_rd_data, frame_hdr;
    logic [31:0]   bad_frames;

    ram_dp #(.W(64), .DEPTH(SLOTS * SLOT_WORDS)) data_i (
        .wr_clk(host_clk), .wr_en(host_wr_en), .wr_addr(host_wr_addr), .wr_data(host_wr_data),
        .rd_clk(clk), .rd_en(rd_en), .rd_addr(rd_addr), .rd_data(rd_data)
    );

    ram_dp #(.W(128), .DEPTH(SLOTS), .BLOCK(1'b0)) hdr_i (
        .wr_clk(host_clk), .wr_en(host_hdr_wr_en), .wr_addr(host_hdr_wr_addr),
        .wr_data(host_hdr_wr_data), .rd_clk(clk), .rd_en(hdr_rd_en), .rd_addr(hdr_rd_addr),
        .rd_data(hdr_rd_data)
    );

    ring_reader #(.W(64), .SLOTS(SLOTS), .SLOT_WORDS(SLOT_WORDS), .HDR_W(128)) reader_i (
        .clk(clk), .rst(rst), .frame_rst(frame_rst), .head(head), .tail(tail),
        .ram_rd_en(rd_en), .ram_rd_addr(rd_addr), .ram_rd_data(rd_data),
        .hdr_rd_en(hdr_rd_en), .hdr_rd_addr(hdr_rd_addr), .hdr_rd_data(hdr_rd_data),
        .m_axis_tdata(m_axis_tdata), .m_axis_tkeep(m_axis_tkeep), .m_axis_tvalid(m_axis_tvalid),
        .m_axis_tready(m_axis_tready), .m_axis_tlast(m_axis_tlast), .m_hdr(frame_hdr),
        .bad_records(bad_frames)
    );

    assign m_axis_tuser = m_axis_tlast && frame_hdr.poison;
    assign m_stamp      = frame_hdr.stamp;
    assign m_ctr        = frame_hdr.ctr;
    assign m_flow       = frame_hdr.flow;

    // Only the poison flag and the tag matter once a frame is being sent; ring_reader used the length.
    wire unused_ok = &{1'b0, frame_hdr.ts_sof, frame_hdr.reserved, frame_hdr.port, frame_hdr.bad,
                       frame_hdr.length, 1'b0};

    ring_index_cdc #(.W(IW + 1)) head_cdc_i (
        .src_clk(host_clk), .src_rst(host_rst), .src_index(host_head), .dst_clk(clk),
        .dst_index(head)
    );
    bsp_cdc_gray_count #(.WIDTH(IW + 1)) tail_cdc_i (
        .src_clk(clk), .src_count(tail), .dst_clk(host_clk), .dst_count(host_tail)
    );
    bsp_cdc_gray_count #(.WIDTH(32)) bad_cdc_i (
        .src_clk(clk), .src_count(bad_frames), .dst_clk(host_clk), .dst_count(host_bad_frames)
    );

endmodule

`default_nettype wire
