// Decides where a frame goes from its header, as the frame arrives: the match table's lowest
// matching entry, for line_demux's routing and for early hot/host flags on the MAC's stream.
//
// line_hdr_fields captures the header fields, every table entry (line_match_entry) compares them,
// and the lowest-numbered matching entry decides. The frame goes to that entry's sinks, plus the
// host sink if its mirror bit is set; with no match it goes to the host sink alone. class_valid
// pulses once per frame, in order; class_route (the sinks), class_entry (the deciding entry,
// ENTRIES for none) and class_hot (the sinks include HOT_SINK) are valid with it and hold until
// the next frame's, while the table holds still.
// Input: frames aligned to lane 0 with no back-pressure. The stream may include the FCS
// (eth_rx_deframe's aligned stream): a frame of 38 bytes or more without it, so every legal one,
// gets the same decision either way. A shorter frame's FCS bytes would be read as header bytes.
// Parameters : ENTRIES (table size), SINKS (at most line_pkg::MAX_SINKS), HOST_SINK (default sink),
//              HOT_SINK (the sink class_hot reports)
// Latency    : class_valid 1 cycle after the beat holding byte 37, or 2 cycles after the last beat
//              of a shorter frame; the decision is combinational from line_hdr_fields' registers
// Back-press.: none
// Resources  : about 410 LUTs and 240 flip-flops at 4 entries (line_hdr_fields and ENTRIES x
//              line_match_entry; no flip-flops of its own)

`default_nettype none

module line_classify
    import line_pkg::*;
#(
    parameter int unsigned ENTRIES   = 4,
    parameter int unsigned SINKS     = 2,
    parameter int unsigned HOST_SINK = 0,
    parameter int unsigned HOT_SINK  = 1
) (
    input  wire                     clk,
    input  wire                     rst,
    input  match_entry_t [ENTRIES-1:0] entries,

    input  wire  [63:0]             tdata,
    input  wire  [7:0]              tkeep,
    input  wire                     tvalid,
    input  wire                     tlast,

    output logic                    class_valid,
    output logic                    class_hot,
    output logic [SINKS-1:0]        class_route,
    output logic [$clog2(ENTRIES+1)-1:0] class_entry
);

    if (SINKS > MAX_SINKS || HOST_SINK >= SINKS || HOT_SINK >= SINKS) begin : g_bad_sinks
        $error("line_classify: SINKS must be at most MAX_SINKS, HOST_SINK and HOT_SINK below it");
    end

    localparam int unsigned CW = $clog2(ENTRIES + 1);

    hdr_fields_t fields;
    logic        is_ipv4, has_port;

    line_hdr_fields hdr_i (
        .clk(clk), .rst(rst), .tdata(tdata), .tkeep(tkeep), .tvalid(tvalid), .tlast(tlast),
        .fields(fields), .is_ipv4(is_ipv4), .has_port(has_port), .done(class_valid)
    );

    logic [ENTRIES-1:0] hit;
    for (genvar e = 0; e < ENTRIES; e++) begin : g_entry
        line_match_entry match_i (
            .key(entries[e].key), .fields(fields), .is_ipv4(is_ipv4), .has_port(has_port),
            .match(hit[e])
        );
    end

    always_comb begin
        class_route = SINKS'(1) << HOST_SINK;
        class_entry = CW'(ENTRIES);
        for (int e = ENTRIES - 1; e >= 0; e--) begin
            if (hit[e]) begin
                class_route = entries[e].sinks[SINKS-1:0]
                            | (SINKS'(entries[e].mirror) << HOST_SINK);
                class_entry = CW'(e);
            end
        end
    end

    assign class_hot = class_route[HOT_SINK];

endmodule

`default_nettype wire
