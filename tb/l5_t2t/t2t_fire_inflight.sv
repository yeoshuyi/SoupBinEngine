// Test harness: t2t_fire on the t2t_inflight that carries its orders, as t2t_top wires the two,
// with no trigger.

`default_nettype none

module t2t_fire_inflight #(
    parameter int unsigned F     = 16,
    parameter int unsigned SLOTS = 64,
    localparam int unsigned FW = F > 1 ? $clog2(F) : 1,
    localparam int unsigned SW = $clog2(SLOTS)
) (
    input  wire           clk,
    input  wire           rst,
    input  wire  [63:0]   now,

    input  wire           fire_wr,
    input  wire  [5:0]    fire_entry,

    input  wire           allow,
    input  wire  [4:0]    reason,
    input  wire           cam_valid,
    input  wire  [3:0]    cam_flow,
    input  wire  [SW-1:0] cam_slot,
    input  wire  [31:0]   len,
    input  wire           header_ok,

    input  wire           emit_idle,
    output logic          go,
    output logic [FW-1:0] go_flow,
    output logic [SW-1:0] go_slot,
    output logic [7:0]    go_len,

    input  wire           hot_tx_end,
    input  wire           hot_tx_poisoned,

    output logic          bucket_take,
    output logic [3:0]    bucket_flow,

    output logic          stop,
    output logic [4:0]    stop_reason,
    output logic [5:0]    stop_entry,
    output logic [3:0]    stop_flow,
    output logic [5:0]    stop_order_end,

    output logic          commit,
    output logic          poison,
    output logic [4:0]    end_reason,
    output logic [5:0]    end_entry,
    output logic [3:0]    end_flow,
    output logic [63:0]   end_sof,
    output logic [5:0]    end_order_end,

    output logic          swap_hold
);

    logic host_fire, busy;

    t2t_fire #(.F(F), .SLOTS(SLOTS)) fire_i (
        .clk, .rst, .fire_wr(host_fire), .fire_entry, .allow, .reason, .cam_valid, .cam_flow,
        .cam_slot, .len, .header_ok, .busy, .emit_idle, .go, .go_flow, .go_slot, .go_len,
        .bucket_take, .bucket_flow, .stop, .stop_reason, .stop_entry, .stop_flow,
        .order_end(stop_order_end), .swap_hold
    );

    t2t_inflight inflight_i (
        .clk, .rst, .fire_wr, .host_fire, .host_take(bucket_take), .host_entry(fire_entry),
        .host_flow(cam_flow), .host_sof(now), .host_line(stop_order_end), .trig_decide(1'b0),
        .trig_take(1'b0), .trig_entry('0), .trig_flow('0), .trig_sof('0), .trig_line('0), .busy,
        .rules_fail(1'b0), .fcs_valid(1'b0), .fcs_bad(1'b0), .emit_last(1'b0), .tx_poison(),
        .hot_tx_end, .hot_tx_poisoned, .commit, .poison, .end_reason, .end_entry, .end_flow,
        .end_sof, .end_order_end, .end_feed()
    );

endmodule

`default_nettype wire
