// Outstanding orders per flow: committed hot frames the host has not yet reported done (filled,
// canceled or rejected) through outstanding_cmd. The risk gate stops a flow at max_outstanding.
//
// In a cycle the host's report comes first (never below 0), then the commit (at most 255), as
// the card model counts them (sw/hal/mock_t2t.py).
// Parameters : F (flows)
// Latency    : count 1 cycle after the commit or the report
// Back-press.: none
// Resources  : F x 8 flip-flops

`default_nettype none

module outstanding #(
    parameter int unsigned F = 16
) (
    input  wire               clk,
    input  wire               rst,
    input  wire               commit,       // a committed hot frame's last beat
    input  wire  [3:0]        commit_flow,
    input  wire               done_wr,      // an outstanding_cmd write
    input  wire  [3:0]        done_flow,
    input  wire  [7:0]        done,
    output logic [F-1:0][7:0] count
);

    if (F < 1 || F > 16) begin : g_bad
        $error("outstanding: F must be 1..16");
    end

    always_ff @(posedge clk) begin
        for (int f = 0; f < F; f++) begin
            logic [7:0] left;
            left = done_wr && done_flow == 4'(f) ? (count[f] > done ? count[f] - done : 8'd0)
                                                 : count[f];
            if (commit && commit_flow == 4'(f) && left != 8'hFF) begin
                left = left + 8'd1;
            end
            count[f] <= left;
        end
        if (rst) begin
            count <= '0;
        end
    end

endmodule

`default_nettype wire
