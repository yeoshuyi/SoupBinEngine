// A byte_tap that waits for all of a message's fields and gives them as one record.
//
// ref_valid starts a message (ref_pos, ref_len and sel as for byte_tap; ref_tag is carried to the
// record). m_valid then gives the record: m_present, the fields its offset set has that lie inside
// the message, and their values. It comes once each of them has arrived, and no sooner than 2
// cycles after ref_valid (a field's own soonest), so records of messages without fields stay in
// order with the rest. m_missed says a field's byte had gone by (byte_tap's missed): the
// record comes anyway, with that field's value stale. A ref_valid while a message is waiting
// starts the new one; the old one gives its record in that cycle if it is complete, and is dropped
// (dropped pulses) if not. flush drops a waiting message the same way, and without ref_valid
// starts none.
// A field's valid in the cycle after ref_valid is from the capture before it (a field can't arrive
// sooner than 2 cycles after its arm) and is ignored.
// Parameters : as for byte_tap, and TAG_W (ref_tag bits)
// Latency    : m_valid in the cycle of the last field's valid: 1 cycle after the block holding the
//              message's last tapped byte, and at least 2 after ref_valid
// Back-press.: none
// Resources  : byte_tap, about N + TAG_W + 3 flip-flops

`default_nettype none

module byte_tap_msg #(
    parameter int unsigned N = 2,
    parameter int unsigned SETS = 2,
    parameter logic [15:0][3:0]        WIDTHS = '{default: 4'd1},
    parameter logic [15:0][15:0][15:0] OFFS   = '{default: '{default: 16'hFFFF}},
    parameter int unsigned TAG_W = 8,
    localparam int unsigned SW = SETS > 1 ? $clog2(SETS) : 1
) (
    input  wire                     clk,
    input  wire                     rst,

    input  wire                     blk_valid,
    input  wire  [63:0]             blk,
    input  wire  signed [16:0]      blk_idx,

    input  wire                     ref_valid,
    input  wire  signed [16:0]      ref_pos,
    input  wire  [15:0]             ref_len,
    input  wire  [SW-1:0]           sel,
    input  wire  [TAG_W-1:0]        ref_tag,
    input  wire                     flush,

    output logic                    m_valid,
    output logic [TAG_W-1:0]        m_tag,
    output logic [N-1:0]            m_present,
    output logic [N-1:0][63:0]      m_value,
    output logic                    m_missed,
    output logic                    dropped
);

    logic [N-1:0] valid, missed;

    byte_tap #(.N(N), .SETS(SETS), .WIDTHS(WIDTHS), .OFFS(OFFS)) u_tap (
        .clk, .rst, .blk_valid, .blk, .blk_idx, .ref_valid, .ref_pos, .ref_len, .sel,
        .present(m_present), .valid, .value(m_value), .missed
    );

    logic         busy;    // a message is waiting
    logic         fresh;   // its first cycle after ref_valid
    logic [N-1:0] got;     // its fields that have arrived
    logic         miss_q;

    wire [N-1:0] now  = fresh ? '0 : valid | missed;
    assign m_valid    = busy && !fresh && (m_present & ~(got | now)) == '0;
    assign m_missed   = miss_q || (m_present & missed & ~{N{fresh}}) != '0;
    assign dropped    = (ref_valid || flush) && busy && !m_valid;

    always_ff @(posedge clk) begin
        fresh  <= 1'b0;
        got    <= got | now;
        miss_q <= m_missed;
        if (m_valid || flush) busy <= 1'b0;
        if (ref_valid) begin
            busy   <= 1'b1;
            fresh  <= 1'b1;
            got    <= '0;
            miss_q <= 1'b0;
            m_tag  <= ref_tag;
        end
        if (rst) begin
            busy  <= 1'b0;
            fresh <= 1'b0;
        end
    end

endmodule

`default_nettype wire
