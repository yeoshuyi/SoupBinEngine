// The rule check of the tick-to-trade block: whether a tapped message passes an entry's rule, as
// Rule.passes does in sw/hal/t2t.py, with the rule's type mask. rule_row is the rules table's row
// as t2t_tables stores it:
//   word 0      type mask (bits 4:0: A E C D P), side mask (bits 9:8: B S)
//   words 1, 2  price min and max, signed; ITCH's "no price" (0x80000000) is the lowest price
//   words 3, 4  quantity min, unsigned, low word first
//   words 5, 6  quantity max
//   word 7      not used
// price_valid and quantity_valid say whether the message's type has the field: a bound on a field
// it lacks passes. A type that is not tapped, or a side that is not B or S, never passes. type_ok
// apart from the rest tells a rule that does not take the message's type (no match, so no
// trigger) from a rule that fails. Not wired into t2t_top yet: the feed trigger will use it.
//
// Parameters : none
// Latency    : 1 cycle: pass and the *_ok outputs are those of the inputs of the cycle before
// Back-press.: none; a new check every cycle
// Resources  : two range_cmp; OOC at 161.13 MHz: WNS 4.28 ns, 106 LUTs, 6 FF

`default_nettype none

module t2t_rules (
    input  wire               clk,
    input  wire  [7:0][31:0]  rule_row,
    input  wire  [7:0]        msg_type,  // the message's type byte
    input  wire  [7:0]        side,      // its side byte
    input  wire  [31:0]       price,
    input  wire               price_valid,
    input  wire  [63:0]       quantity,
    input  wire               quantity_valid,
    output logic              pass,      // all of the below
    output logic              type_ok,
    output logic              side_ok,
    output logic              price_ok,
    output logic              quantity_ok
);

    wire [4:0] type_mask = rule_row[0][4:0];
    wire [1:0] side_mask = rule_row[0][9:8];

    logic type_taken, side_taken;
    always_comb begin
        case (msg_type)
            "A":     type_taken = type_mask[0];
            "E":     type_taken = type_mask[1];
            "C":     type_taken = type_mask[2];
            "D":     type_taken = type_mask[3];
            "P":     type_taken = type_mask[4];
            default: type_taken = 1'b0;
        endcase
        case (side)
            "B":     side_taken = side_mask[0];
            "S":     side_taken = side_mask[1];
            default: side_taken = 1'b0;
        endcase
    end

    logic price_in, quantity_in, has_price, has_quantity;

    range_cmp #(.WIDTH(32), .SIGNED(1'b1)) u_price (
        .clk, .x(price), .lo(rule_row[1]), .hi(rule_row[2]), .in_range(price_in)
    );

    range_cmp #(.WIDTH(64), .SIGNED(1'b0)) u_quantity (
        .clk, .x(quantity), .lo({rule_row[4], rule_row[3]}), .hi({rule_row[6], rule_row[5]}),
        .in_range(quantity_in)
    );

    always_ff @(posedge clk) begin
        type_ok      <= type_taken;
        side_ok      <= side_taken;
        has_price    <= price_valid;
        has_quantity <= quantity_valid;
    end

    assign price_ok    = !has_price || price_in;
    assign quantity_ok = !has_quantity || quantity_in;
    assign pass        = type_ok && side_ok && price_ok && quantity_ok;

    wire unused_ok = &{1'b0, rule_row[7], rule_row[0][31:10], rule_row[0][7:5], 1'b0};

endmodule

`default_nettype wire
