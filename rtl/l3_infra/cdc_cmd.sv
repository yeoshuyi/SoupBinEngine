// Carries one command at a time into another clock domain, and its result back.
//
// The source raises src_go for a cycle with src_cmd, and holds src_cmd until src_busy falls. The
// command arrives as a one-cycle dst_valid with dst_cmd (held until the next one); the destination
// answers with dst_done and dst_result, in that cycle or a later one. src_busy falls once the
// answer is back, with src_result holding it until the next command. A src_go while busy is ignored (src_lost counts them). The two resets come
// together (as from ring_reset_bridge).
// The request and answer are toggles, each through a two-flop synchroniser; the command and result
// buses are sampled only after their toggle has crossed, so they have held still for at least one
// cycle of the sampling clock by then (the buses need only a max-delay constraint, no
// synchronisers).
// Parameters : W (command bits), RW (result bits)
// Latency    : dst_valid 3 to 4 dst_clk cycles after src_go; src_busy falls 3 to 4 src_clk cycles
//              after dst_done
// Back-press.: src_busy
// Resources  : about W + RW + 40 flip-flops
// Constraints: none beyond the clocks being asynchronous. A bus is sampled two to three cycles of
//              the sampling clock after its toggle starts to cross, so its routing delay (a few
//              ns at most, unconstrained under asynchronous clock groups) must stay below two of
//              those cycles; the toggles need only the synchronisers' own placement

`default_nettype none

module cdc_cmd #(
    parameter int unsigned W  = 8,
    parameter int unsigned RW = 8
) (
    input  wire           src_clk,
    input  wire           src_rst,
    input  wire           src_go,
    input  wire  [W-1:0]  src_cmd,
    output logic          src_busy,
    output logic [RW-1:0] src_result,
    output logic [31:0]   src_lost,

    input  wire           dst_clk,
    input  wire           dst_rst,
    output logic          dst_valid,
    output logic [W-1:0]  dst_cmd,
    input  wire           dst_done,
    input  wire  [RW-1:0] dst_result
);

    // ------------------------------------------------------------------ source
    logic req_t;
    (* ASYNC_REG = "TRUE" *) logic ack_meta, ack_sync;
    logic ack_seen;
    logic [RW-1:0] result_hold;

    assign src_busy = req_t != ack_seen;

    always_ff @(posedge src_clk) begin
        ack_meta <= ack_t;
        ack_sync <= ack_meta;
        if (src_go && !src_busy) req_t <= !req_t;
        if (src_go && src_busy)  src_lost <= src_lost + 32'd1;
        if (ack_sync != ack_seen) begin
            ack_seen   <= ack_sync;
            src_result <= result_hold;
        end
        if (src_rst) begin
            req_t    <= 1'b0;
            ack_seen <= 1'b0;
            src_lost <= '0;
        end
    end

    // ------------------------------------------------------------------ destination
    (* ASYNC_REG = "TRUE" *) logic req_meta, req_sync;
    logic req_seen, ack_t;

    always_ff @(posedge dst_clk) begin
        req_meta  <= req_t;
        req_sync  <= req_meta;
        dst_valid <= 1'b0;
        if (req_sync != req_seen) begin
            req_seen  <= req_sync;
            dst_valid <= 1'b1;
            dst_cmd   <= src_cmd;
        end
        if (dst_done) begin
            result_hold <= dst_result;
            ack_t       <= req_seen;
        end
        if (dst_rst) begin
            req_seen  <= 1'b0;
            ack_t     <= 1'b0;
            dst_valid <= 1'b0;
        end
    end

endmodule

`default_nettype wire
