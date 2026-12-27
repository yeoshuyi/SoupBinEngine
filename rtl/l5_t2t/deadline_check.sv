// The DEADLINE gate: whether the ingress frame's FCS verdict would come too late to still poison
// the order, as the card model decides it (sw/hal/mock_t2t.py, docs/t2t.md). Cycles are counted
// from the ingress frame's first beat, 8 bytes a beat:
//   verdict   = beat of the ingress frame's last FCS byte, plus 7, the first cycle a registered
//               poison can use the verdict. On the MAC, fcs_valid is high 3 or 4 cycles after the
//               early block of the last byte (the deframer's register and eth_rx_fcs's two, one
//               more when the terminate block or the tail beat follows; tb/l0_eth/
//               test_eth_rx_ll.py). This count starts 2 cycles before the early view, which makes
//               6 for the slowest alignment of either start lane, and the poison's register adds
//               1: the verdict is kept out of the combinational path from tuser to the MAC. The
//               frame's end is taken from its IPv4 Total Length (14 + Total Length + 4 bytes), so
//               it is known early.
//   poison_at = fire + the order's beats - 1: the emitter's last beat, as it starts in fire's cycle.
//               Its tuser is the last chance to poison (tb/top/test_top_t2t.py).
//   late      = verdict + margin > poison_at; equal is in time.
//   order_end = fire + 1 (the preamble block) + the beat of the order's last FCS byte after 8
//               preamble bytes: the order's last beat on the line, for the log record.
// The order's length is the flow header row's (header and template). The send mode is in fire:
// speculative fires after the Order Book ID, confirmed after the last rule field. A header length
// above 240 bytes is cut to 240, the frame t2t_emit sends, as in t2t_fire. A host fire has no
// ingress frame, so this gate is not for it. Not wired into t2t_top yet: the feed trigger will use
// it.
//
// Parameters : FIRE_W (bits of the fire cycle; 14 covers any IPv4 Total Length)
// Latency    : 1 cycle: late, verdict and order_end are those of the inputs of the cycle before
// Back-press.: none; a new check every cycle
// Resources  : OOC at 161.13 MHz: WNS 3.38 ns, 59 LUTs, 30 FF

`default_nettype none

module deadline_check #(
    parameter int unsigned FIRE_W = 14
) (
    input  wire               clk,
    input  wire  [15:0]       ip_total_len,  // the ingress frame's IPv4 Total Length
    input  wire  [FIRE_W-1:0] fire,          // the fire cycle
    input  wire  [31:0]       len,           // the order's length without FCS (header row)
    input  wire  [7:0]        margin,        // ctrl.deadline_margin
    output logic              late,
    output logic [13:0]       verdict,
    output logic [FIRE_W:0]   order_end
);

    // 14 Ethernet header and 4 FCS bytes, less 1 for the last byte's place
    localparam logic [16:0] INGRESS_EXTRA = 17'd17;
    localparam logic [13:0] VERDICT_DELAY = 14'd7;
    // 8 preamble and 4 FCS bytes, less 1 for the last byte's place
    localparam logic [7:0]      LINE_EXTRA = 8'd11;
    localparam logic [7:0]      ROUND_UP   = 8'd7;  // bytes to whole beats
    localparam logic [FIRE_W:0] TX_START   = (FIRE_W + 1)'(1);
    localparam logic [31:0]     MAX_FRAME  = 32'd240;

    wire [16:0] ingress_last = 17'(ip_total_len) + INGRESS_EXTRA;
    wire [13:0] verdict_at   = ingress_last[16:3] + VERDICT_DELAY;

    wire [7:0]      cut_len = len > MAX_FRAME ? MAX_FRAME[7:0] : len[7:0];
    wire [7:0]      line    = cut_len + LINE_EXTRA;
    wire [FIRE_W:0] end_at  = (FIRE_W + 1)'(fire) + TX_START + (FIRE_W + 1)'(line[7:3]);
    wire [7:0]      padded  = cut_len + ROUND_UP;

    wire [31:0] due = 32'(verdict_at) + 32'(margin);
    // one past poison_at, so that no length needs a subtraction below 0
    wire [31:0] past_poison = 32'(fire) + 32'(padded[7:3]);

    always_ff @(posedge clk) begin
        late      <= due >= past_poison;
        verdict   <= verdict_at;
        order_end <= end_at;
    end

    wire unused_ok = &{1'b0, ingress_last[2:0], line[2:0], padded[2:0], 1'b0};

endmodule

`default_nettype wire
