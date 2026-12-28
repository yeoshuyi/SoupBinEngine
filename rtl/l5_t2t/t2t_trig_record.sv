// The log fields of the feed trigger's messages: the record of a stopped trigger, and those of the
// order that was sent, held until its commit or poison (t2t_trigger).
//
// Here go is the trigger's take, one cycle before emitter go.
// The decision's fields (dec_*) come with go or stop. The message's price and quantity are its
// last fields and can follow a speculative decision: have says dec_price and dec_quantity are the
// message's own in the decision's cycle. If not, they are taken with fill, the message's field
// record. A stop's record then waits for them, or for flush (the frame's verdict), for a message
// that was cut short has no record and is logged with 0. next says another message takes the
// trigger's attention, so no later fill is the order's.
//
// A stop with dec_late_credit is recorded with now_credit, the trec_entry entry's credit, as it is
// in the cycle after the stop, in place of dec_credit.
//
// trec_* is one stopped trigger, valid for the trec_valid cycle. ord_* is the sent order's,
// complete from the cycle after the later of go and fill, and unchanged until the next go.
// Parameters : FIRE_W (bits of a cycle counted from the frame's sof)
// Latency    : trec_valid 1 cycle after the later of stop and fill (or flush); ord_* 1 cycle after
//              go, its price and quantity 1 cycle after the later of go and fill
// Back-press.: none; a stop can come in the cycle after another if that one has its price and
//              quantity
// Resources  : about 650 flip-flops

`default_nettype none

module t2t_trig_record #(
    parameter int unsigned FIRE_W = 14
) (
    input  wire               clk,
    input  wire               rst,

    // the decision's cycle
    input  wire               go,
    input  wire               stop,
    input  wire               have,
    input  wire  [4:0]        dec_reason,
    input  wire  [5:0]        dec_entry,
    input  wire  [3:0]        dec_flow,
    input  wire  [7:0]        dec_credit,
    input  wire               dec_late_credit,
    input  wire  [7:0]        now_credit,
    input  wire               dec_confirmed,
    input  wire  [7:0]        dec_type,
    input  wire  [31:0]       dec_obid,
    input  wire  [63:0]       dec_seq,
    input  wire  [63:0]       dec_sof,
    input  wire  [FIRE_W-1:0] dec_fire,
    input  wire  [FIRE_W:0]   dec_order_end,
    input  wire  [13:0]       dec_verdict,
    input  wire  [31:0]       dec_price,
    input  wire  [63:0]       dec_quantity,

    // later
    input  wire               fill,
    input  wire               flush,
    input  wire               next,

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
    output logic [FIRE_W-1:0] trec_fire,
    output logic [FIRE_W:0]   trec_order_end,
    output logic [13:0]       trec_verdict,
    output logic [31:0]       trec_price,
    output logic [63:0]       trec_quantity,

    output logic              ord_confirmed,
    output logic [7:0]        ord_type,
    output logic [31:0]       ord_obid,
    output logic [63:0]       ord_seq,
    output logic [FIRE_W-1:0] ord_fire,
    output logic [FIRE_W:0]   ord_order_end,
    output logic [13:0]       ord_verdict,
    output logic [31:0]       ord_price,
    output logic [63:0]       ord_quantity
);

    logic       stop_waits, ord_waits;  // for the price and quantity
    logic       recredit;               // the cycle after a stop with dec_late_credit
    logic [7:0] credit_q;

    // trec_valid can be in the very cycle the late credit is read
    assign trec_credit = recredit ? now_credit : credit_q;

    wire stop_filled = stop_waits && (fill || flush);

    always_ff @(posedge clk) begin
        trec_valid <= (stop && have) || stop_filled;
        recredit   <= stop && dec_late_credit;
        if (recredit) credit_q <= now_credit;
        if (stop) begin
            stop_waits     <= !have;
            trec_reason    <= dec_reason;
            trec_entry     <= dec_entry;
            trec_flow      <= dec_flow;
            credit_q       <= dec_credit;
            trec_confirmed <= dec_confirmed;
            trec_type      <= dec_type;
            trec_obid      <= dec_obid;
            trec_seq       <= dec_seq;
            trec_sof       <= dec_sof;
            trec_fire      <= dec_fire;
            trec_order_end <= dec_order_end;
            trec_verdict   <= dec_verdict;
            trec_price     <= have ? dec_price : '0;
            trec_quantity  <= have ? dec_quantity : '0;
        end else if (stop_filled) begin
            stop_waits <= 1'b0;
            if (fill) begin
                trec_price    <= dec_price;
                trec_quantity <= dec_quantity;
            end
        end
        if (go) begin
            ord_waits     <= !have;
            ord_confirmed <= dec_confirmed;
            ord_type      <= dec_type;
            ord_obid      <= dec_obid;
            ord_seq       <= dec_seq;
            ord_fire      <= dec_fire;
            ord_order_end <= dec_order_end;
            ord_verdict   <= dec_verdict;
            ord_price     <= have ? dec_price : '0;
            ord_quantity  <= have ? dec_quantity : '0;
        end else if (ord_waits && fill) begin
            ord_waits    <= 1'b0;
            ord_price    <= dec_price;
            ord_quantity <= dec_quantity;
        end else if (next || flush) begin
            ord_waits <= 1'b0;
        end
        if (rst) begin
            trec_valid <= 1'b0;
            stop_waits <= 1'b0;
            ord_waits  <= 1'b0;
        end
    end

endmodule

`default_nettype wire
