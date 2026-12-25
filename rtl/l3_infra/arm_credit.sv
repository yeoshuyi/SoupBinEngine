// Credits per CAM entry: how many more orders an entry may commit. An entry with no credit is
// disarmed; the host arms it by giving it credits, and nothing on the card ever adds any.
//
// - The host's command (credit_cmd: entry, value, add, with its write strobe) sets an entry's
//   credits to `value`, or adds `value` and saturates at 255, in one cycle: no read-modify-write
//   races a commit. An entry number past N is ignored.
// - `commit` takes one credit from `commit_entry`: only a committed order does, so a poisoned or
//   stopped one leaves the credit for the next trigger. It never takes the last below zero.
// - `clr` clears every entry in `clr_mask` (an auto-disarm event).
// In one cycle the commit comes first, then the host's command, then the clear: a disarm always
// wins, and a host set means the value it names. The card model handles one event at a time, and
// this order is the one its events would have if they came a cycle apart.
// Parameters : N (entries, up to 256), CW (credit bits, 8 as in the register)
// Latency    : credits and armed change 1 cycle after the command, commit or clear
// Back-press.: none
// Resources  : N x CW flip-flops, an adder and a compare per entry

`default_nettype none

module arm_credit #(
    parameter int unsigned N  = 64,
    parameter int unsigned CW = 8
) (
    input  wire                  clk,
    input  wire                  rst,

    input  wire                  host_wr,
    input  wire  [7:0]           host_entry,
    input  wire  [CW-1:0]        host_value,
    input  wire                  host_add,

    input  wire                  commit,
    input  wire  [7:0]           commit_entry,

    input  wire                  clr,
    input  wire  [N-1:0]         clr_mask,

    output logic [N-1:0][CW-1:0] credits,
    output logic [N-1:0]         armed
);

    localparam logic [CW-1:0] MAX = '1;

    if (N < 1 || N > 256) begin : g_bad
        $error("arm_credit: N must be 1..256");
    end

    for (genvar i = 0; i < N; i++) begin : g_entry
        logic [CW-1:0] after_commit;
        logic [CW:0]   sum;

        assign after_commit = credits[i] - CW'(commit && commit_entry == 8'(i) && credits[i] != '0);
        assign sum          = {1'b0, after_commit} + {1'b0, host_value};
        assign armed[i]     = credits[i] != '0;

        always_ff @(posedge clk) begin
            if (clr && clr_mask[i]) begin
                credits[i] <= '0;
            end else if (host_wr && host_entry == 8'(i)) begin
                credits[i] <= !host_add ? host_value : sum[CW] ? MAX : sum[CW-1:0];
            end else begin
                credits[i] <= after_commit;
            end
            if (rst) begin
                credits[i] <= '0;
            end
        end
    end

endmodule

`default_nettype wire
