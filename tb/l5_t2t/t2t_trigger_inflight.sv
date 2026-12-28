// Test harness: t2t_trigger on the t2t_inflight that carries its orders, as t2t_top will wire the
// two, with the host fire's side of t2t_inflight driven by the test.

`default_nettype none

module t2t_trigger_inflight #(
    parameter int unsigned N = 64,
    parameter int unsigned F = 16,
    localparam int unsigned IW = $clog2(N)
) (
    input  wire               clk,
    input  wire               rst,
    input  wire  [63:0]       now,

    input  wire               cam_valid,
    input  wire  [5:0]        cam_kind,
    input  wire  [31:0]       cam_word,
    input  wire  [7:0]        msg_type,
    input  wire  [15:0]       msg_idx,
    input  wire               rec_valid,
    input  wire  [7:0]        rec_type,
    input  wire  [15:0]       rec_idx,
    input  wire  [7:0]        rec_side,
    input  wire  [63:0]       rec_quantity,
    input  wire  [31:0]       rec_price,
    input  wire               rec_has_quantity,
    input  wire               rec_has_price,
    input  wire               mold_valid,
    input  wire  [63:0]       pkt_seq,
    input  wire  [63:0]       pkt_ts,
    input  wire  [15:0]       ip_total_len,
    input  wire               fcs_valid,
    input  wire               fcs_bad,

    input  wire  [N-1:0]      match,
    input  wire  [IW-1:0]     hit_idx,
    input  wire  [3:0]        hit_flow,
    input  wire  [5:0]        hit_slot,
    input  wire  [N-1:0][3:0] live_flow,
    input  wire  [7:0][31:0]  rule_row,
    input  wire  [15:0][31:0] flow_len,

    input  wire  [N-1:0][4:0] reasons,
    input  wire  [N-1:0][7:0] credits,
    input  wire  [15:0]       flow_confirmed,
    input  wire  [7:0]        deadline_margin,

    output logic              decide,
    output logic              take,
    output logic              go,
    output logic [3:0]        go_flow,
    output logic [5:0]        entry,
    output logic [3:0]        flow,
    output logic [5:0]        slot,
    output logic [7:0]        len,
    output logic [63:0]       sof,
    output logic [5:0]        line,
    output logic              rules_fail,
    output logic              stop,
    output logic [4:0]        stop_reason,
    output logic              state_valid,
    output logic [31:0]       state_obid,
    output logic [63:0]       state_seq,
    output logic              trec_valid,
    output logic [4:0]        trec_reason,
    output logic [5:0]        trec_entry,
    output logic [3:0]        trec_flow,
    output logic [7:0]        trec_credit,
    output logic              trec_confirmed,
    output logic [7:0]        trec_type,
    output logic [31:0]       trec_obid,
    output logic [63:0]       trec_seq,
    output logic [63:0]       trec_sof,
    output logic [13:0]       trec_fire,
    output logic [14:0]       trec_order_end,
    output logic [13:0]       trec_verdict,
    output logic [31:0]       trec_price,
    output logic [63:0]       trec_quantity,
    output logic              ord_confirmed,
    output logic [7:0]        ord_type,
    output logic [31:0]       ord_obid,
    output logic [63:0]       ord_seq,
    output logic [13:0]       ord_fire,
    output logic [14:0]       ord_order_end,
    output logic [13:0]       ord_verdict,
    output logic [31:0]       ord_price,
    output logic [63:0]       ord_quantity,

    // t2t_inflight
    input  wire               fire_wr,
    output logic              host_fire,
    input  wire               host_take,
    input  wire  [5:0]        host_line,
    output logic              busy,
    input  wire               emit_last,
    output logic              tx_poison,
    input  wire               hot_tx_end,
    input  wire               hot_tx_poisoned,
    output logic              commit,
    output logic              poison,
    output logic [4:0]        end_reason,
    output logic [5:0]        end_entry,
    output logic [3:0]        end_flow,
    output logic [63:0]       end_sof,
    output logic [5:0]        end_order_end
);

    t2t_trigger #(.N(N), .F(F)) u_trigger (
        .clk, .rst, .now, .cam_valid, .cam_kind, .cam_word, .msg_type, .msg_idx, .rec_valid,
        .rec_type, .rec_idx, .rec_side, .rec_quantity, .rec_price, .rec_has_quantity,
        .rec_has_price, .mold_valid, .pkt_seq, .pkt_ts, .ip_total_len, .fcs_valid, .match,
        .hit_idx, .hit_flow, .hit_slot, .live_flow, .rule_row, .flow_len, .reasons, .credits,
        .flow_confirmed, .deadline_margin, .busy, .decide, .take, .go, .go_flow,
        .entry, .flow, .go_slot(slot), .go_len(len), .sof,
        .line, .rules_fail, .stop, .stop_reason, .state_valid, .state_obid, .state_seq,
        .trec_valid, .trec_reason, .trec_entry, .trec_flow, .trec_credit, .trec_confirmed,
        .trec_type, .trec_obid, .trec_seq, .trec_sof, .trec_fire, .trec_order_end,
        .trec_verdict, .trec_price, .trec_quantity, .ord_confirmed, .ord_type, .ord_obid,
        .ord_seq, .ord_fire, .ord_order_end, .ord_verdict, .ord_price, .ord_quantity
    );

    t2t_inflight u_inflight (
        .clk, .rst, .fire_wr, .host_fire, .host_take, .host_entry(6'd0), .host_flow(4'd0),
        .host_sof(now), .host_line, .trig_decide(decide), .trig_take(take), .trig_entry(entry),
        .trig_flow(flow), .trig_sof(sof), .trig_line(line), .busy, .rules_fail, .fcs_valid,
        .fcs_bad, .emit_last, .tx_poison, .hot_tx_end, .hot_tx_poisoned, .commit, .poison,
        .end_reason, .end_entry, .end_flow, .end_sof, .end_order_end, .end_feed()
    );

endmodule

`default_nettype wire
