// Test harness: byte_tap_msg with an offset table shaped like ITCH's: four fields (1, 4, 8 and 2
// bytes) in three message layouts, each without one of them.

`default_nettype none

module byte_tap_msg_itchlike (
    input  wire                 clk,
    input  wire                 rst,
    input  wire                 blk_valid,
    input  wire  [63:0]         blk,
    input  wire  signed [16:0]  blk_idx,
    input  wire                 ref_valid,
    input  wire  signed [16:0]  ref_pos,
    input  wire  [15:0]         ref_len,
    input  wire  [1:0]          sel,
    input  wire  [7:0]          ref_tag,
    input  wire                 flush,
    output logic                m_valid,
    output logic [7:0]          m_tag,
    output logic [3:0]          m_present,
    output logic [3:0][63:0]    m_value,
    output logic                m_missed,
    output logic                dropped
);

    byte_tap_msg #(
        .N(4), .SETS(3), .TAG_W(8),
        .WIDTHS('{0: 4'd1, 1: 4'd4, 2: 4'd8, 3: 4'd2, default: 4'd1}),
        .OFFS('{
            0: '{0: 16'd0, 1: 16'd1, 2: 16'd5, default: 16'hFFFF},
            1: '{0: 16'd0, 2: 16'd1, 3: 16'd9, default: 16'hFFFF},
            2: '{0: 16'd0, 1: 16'd3, 3: 16'd13, default: 16'hFFFF},
            default: '{default: 16'hFFFF}
        })
    ) msg_i (
        .clk, .rst, .blk_valid, .blk, .blk_idx, .ref_valid, .ref_pos, .ref_len, .sel, .ref_tag,
        .flush, .m_valid, .m_tag, .m_present, .m_value, .m_missed, .dropped
    );

endmodule

`default_nettype wire
