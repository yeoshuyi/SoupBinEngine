// Places each message's Order Book ID, side, quantity and price on the MAC's early window, for
// the feed trigger: the ID goes to obid_cam in the block that holds its last byte, and the other
// fields come as one record a cycle after the block with the last of them.
//
// A message is taken up (armed) if its type is A, E, C, D, P or O and its length covers the
// fields of that type; anything else is no trigger. The packet's first message is armed from the
// early window itself, at its fixed place (length at frame byte 62, type at 64: IPv4 without
// options, UDP, MoldUDP64), because the aligned stream is too late for it. The others are armed
// from msg_head's heads, registered. A message is taken only if it is in the packet (msgs, the
// records msg_framer has accepted, and the header's count) and is not a duplicate (dup_msgs).
//
// Positions count from the first byte of the early view's block 0, so a lane-4 frame's bytes sit 4
// further on. A field (at most 8 bytes) is picked whole from the block holding its last byte and
// the one before. If the head comes after that block has passed, it is picked from the last two
// blocks, kept here, and is late by the same amount.
//
// One message is held at a time. The next head cannot come before the held one is done: it is
// registered after the block with its own type byte, which follows the held message's last byte.
// Parameters : REGISTER_HEAD registers the selected head here when driven directly by msg_head.
//              Otherwise the heads arrive already registered, with msgs.
// Latency    : from the cycle the early view shows the block with the field's last byte, for a
//              head that is registered by then:
//                cam_valid  0 cycles
//                rec_valid  1 cycle
//              A head registered later gives both at its own cycle instead (rec_valid 1 after):
//              on lane 0 only an O message's (1 late), on lane 4 an A/E/C/D message's (up to 1
//              late) and an O's (up to 2); never the first message's A/E/C/D/P. A first message
//              O of a lane-4 frame is 1 late, waiting for the header. Gaps between blocks don't
//              add to these figures.
// Order      : compares come one a cycle at most, in message order. With p and q the frame offsets
//              of two neighbouring messages' type bytes, a message's compare comes q//8 - p//8
//              cycles, at least 1, after the one before it. Without gaps it is exactly that
//              between two of A, E, C, D and O; more when the later one is a P (its ID is far
//              in) or the earlier one is a packet's first message compared early (an O, or any
//              on lane 4); fewer when the earlier one is a P, which compares late.
//              With gaps it is still at least 1. A short O's compare can so be one cycle before
//              the next message's; obid_cam's match pulses one cycle after each compare, so
//              the O's match can share a cycle with the next message's compare.
// Back-press.: none; early_valid may have gaps
// Resources  : about 450 flip-flops, five 3:1 x 8:1 window selects (OOC with itch_trig_rx)

`default_nettype none

module itch_trig_win
    import sgx_titan_itch_pkg::*;
#(
    parameter bit REGISTER_HEAD = 1'b0
) (
    input  wire              clk,
    input  wire              rst,

    input  wire              early_valid,
    input  wire  [63:0]      early_bytes,
    input  wire  [63:0]      early_prev,
    input  wire  [11:0]      early_blk,
    input  wire              early_shift,

    // msg_head's heads
    input  wire  [1:0]       head_valid,
    input  wire  [1:0][15:0] head_pos,   // the type byte's frame offset
    input  wire  [1:0][15:0] head_len,
    input  wire  [1:0][7:0]  head_byte,

    input  wire  [15:0]      msgs,       // records framed through the previous beat
    input  wire  [15:0]      count,      // the MoldUDP64 header's
    input  wire  [15:0]      dup_msgs,   // the first messages that are duplicates

    // the Order Book ID for obid_cam
    output logic             cam_valid,
    output logic [31:0]      cam_word,
    output logic [5:0]       cam_kind,   // one-hot: bits 4:0 A E C D P, bit 5 O

    // the message cam_valid is for
    output logic [7:0]       msg_type,
    output logic [15:0]      msg_idx,    // in the packet, from 0
    output logic [11:0]      msg_id_blk,
    output logic [11:0]      msg_last_blk,

    output logic             rec_valid,
    output logic [7:0]       rec_type,
    output logic [15:0]      rec_idx,
    output logic [7:0]       rec_side,
    output logic [63:0]      rec_quantity,
    output logic [31:0]      rec_price,
    output logic             rec_has_quantity,
    output logic             rec_has_price,
    output logic [11:0]      rec_id_blk,
    output logic [11:0]      rec_last_blk
);

    localparam int unsigned K_A = 0, K_E = 1, K_C = 2, K_D = 3, K_P = 4, K_O = 5;

    // The offset of each field's last byte in its message.
    localparam logic [6:0] ID_END    = 7'(ADD_ORDER_ORDER_BOOK_ID_OFF + 3);
    localparam logic [6:0] ID_END_P  = 7'(TRADE_ORDER_BOOK_ID_OFF + 3);
    localparam logic [6:0] ID_END_O  = 7'(ORDER_BOOK_STATE_ORDER_BOOK_ID_OFF + 3);
    localparam logic [6:0] SIDE_END  = 7'(ADD_ORDER_SIDE_OFF);
    localparam logic [6:0] QTY_END_A = 7'(ADD_ORDER_QUANTITY_OFF + 7);
    localparam logic [6:0] QTY_END   = 7'(ORDER_EXECUTED_EXECUTED_QUANTITY_OFF + 7);
    localparam logic [6:0] PRICE_END   = 7'(ADD_ORDER_PRICE_OFF + 3);
    localparam logic [6:0] PRICE_END_C = 7'(ORDER_EXECUTED_WITH_PRICE_TRADE_PRICE_OFF + 3);

    // The types that share an offset above must really share it.
    if (ORDER_EXECUTED_ORDER_BOOK_ID_OFF != ADD_ORDER_ORDER_BOOK_ID_OFF
        || ORDER_EXECUTED_WITH_PRICE_ORDER_BOOK_ID_OFF != ADD_ORDER_ORDER_BOOK_ID_OFF
        || ORDER_DELETE_ORDER_BOOK_ID_OFF != ADD_ORDER_ORDER_BOOK_ID_OFF
        || ORDER_EXECUTED_SIDE_OFF != ADD_ORDER_SIDE_OFF
        || ORDER_EXECUTED_WITH_PRICE_SIDE_OFF != ADD_ORDER_SIDE_OFF
        || ORDER_DELETE_SIDE_OFF != ADD_ORDER_SIDE_OFF || TRADE_SIDE_OFF != ADD_ORDER_SIDE_OFF
        || ORDER_EXECUTED_WITH_PRICE_EXECUTED_QUANTITY_OFF != ORDER_EXECUTED_EXECUTED_QUANTITY_OFF
        || TRADE_QUANTITY_OFF != ORDER_EXECUTED_EXECUTED_QUANTITY_OFF
        || TRADE_TRADE_PRICE_OFF != ADD_ORDER_PRICE_OFF) begin : g_bad
        $error("itch_trig_win: the ITCH layouts no longer match the offsets assumed");
    end

    function automatic logic [5:0] kind_of(input logic [7:0] t);
        return {t == ORDER_BOOK_STATE_TYPE, t == TRADE_TYPE, t == ORDER_DELETE_TYPE,
                t == ORDER_EXECUTED_WITH_PRICE_TYPE, t == ORDER_EXECUTED_TYPE,
                t == ADD_ORDER_TYPE};
    endfunction

    function automatic logic [6:0] id_end(input logic [5:0] k);
        return k[K_P] ? ID_END_P : k[K_O] ? ID_END_O : ID_END;
    endfunction

    function automatic logic [6:0] last_end(input logic [5:0] k);
        return k[K_C] ? PRICE_END_C : k[K_A] || k[K_P] ? PRICE_END : k[K_E] ? QTY_END : SIDE_END;
    endfunction

    // Whether a message of this kind and length is worth taking up.
    function automatic logic wanted(input logic [5:0] k, input logic [15:0] len);
        // Compare the fixed lengths in parallel with the type decode.
        return (k[K_O] && len > 16'(ID_END_O)) || (k[K_D] && len > 16'(SIDE_END))
            || (k[K_E] && len > 16'(QTY_END)) || (k[K_C] && len > 16'(PRICE_END_C))
            || ((k[K_A] || k[K_P]) && len > 16'(PRICE_END));
    endfunction

    function automatic logic [63:0] bswap(input logic [63:0] x);
        for (int i = 0; i < 8; i++) bswap[8*i +: 8] = x[8*(7-i) +: 8];
    endfunction

    // ------------------------------------------------------------------ the blocks kept
    logic [63:0] h1, h2;    // the last two blocks
    logic [11:0] lb;        // h1's block number
    logic        shift_q;

    always_ff @(posedge clk) begin
        if (early_valid) begin
            h1      <= early_bytes;
            h2      <= h1;
            lb      <= early_blk;
            shift_q <= early_shift;
        end
        if (rst) begin
            lb      <= '0;
            shift_q <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ the first message
    // Block 8 and the one before hold frame bytes 56 - 4 * shift on.
    wire [127:0] first_win = {early_bytes, early_prev};
    wire [3:0]   len_i     = early_shift ? 4'd10 : 4'd6;
    wire [15:0]  first_len = {first_win[8*len_i +: 8], first_win[8*(len_i + 4'd1) +: 8]};
    wire [7:0]   first_type = first_win[8*(len_i + 4'd2) +: 8];

    // ------------------------------------------------------------------ the message held
    typedef struct packed {
        logic [15:0] pos;
        logic [7:0]  typ;
        logic [5:0]  kind;
        logic        shift;
        logic [6:0]  id_at;  // ID's last byte relative to the aligned beat's start
    } msg_t;

    function automatic msg_t decode(input logic [15:0] pos, input logic [7:0] typ,
                                    input logic shift);
        msg_t m;
        m.pos   = pos;
        m.typ   = typ;
        m.kind  = kind_of(typ);
        m.shift = shift;
        m.id_at = 7'(pos[2:0]) + id_end(m.kind) + (shift ? 7'd4 : 7'd0);
        return m;
    endfunction

    wire first_ok = early_valid && early_blk == 12'd8 && wanted(kind_of(first_type), first_len);
    wire msg_t first = decode(16'd64, first_type, early_shift);

    // A wanted message is the last record framed in its beat: even the shortest spans more
    // than a beat. Skip the fixed first position without waiting for the new message count.
    msg_t head [2];
    logic [1:0] head_ok;
    for (genvar i = 0; i < 2; i++) begin : g_head
        assign head[i] = decode(head_pos[i], head_byte[i], shift_q);
        assign head_ok[i] = head_valid[i] && head_pos[i] != 16'd64
                         && wanted(head[i].kind, head_len[i]);
    end
    wire msg_t selected = head_valid[1] ? head[1] : head[0];

    msg_t cur;
    logic is_fresh;
    if (REGISTER_HEAD) begin : g_register
        // This is the boundary between the aligned beat and the CAM. Keep the selected
        // message in place until the next one so even a late ID uses a registered select.
        always_ff @(posedge clk) begin
            is_fresh <= first_ok || |head_ok;
            if (first_ok || |head_ok) cur <= first_ok ? first : selected;
            if (rst) is_fresh <= 1'b0;
        end
    end else begin : g_registered_input
        logic first_q;
        msg_t first_msg, held;
        always_ff @(posedge clk) begin
            first_q   <= first_ok;
            first_msg <= first;
            if (is_fresh) held <= cur;
            if (rst) first_q <= 1'b0;
        end
        assign is_fresh = first_q || |head_ok;
        assign cur = first_q ? first_msg : |head_ok ? selected : held;
    end

    // msgs advances with the head register. The early first message can precede it.
    logic [15:0] held_num;
    wire [15:0] num = is_fresh ? (cur.pos == 16'd64 ? 16'd1 : msgs) : held_num;
    logic want_id, want_rec;
    wire id_pending  = is_fresh || want_id;
    wire rec_pending = is_fresh ? !cur.kind[K_O] : want_rec;
    wire ok          = msgs != '0 && num <= count && num > dup_msgs;

    // ------------------------------------------------------------------ where each field is
    typedef struct packed {
        logic        due;    // its last block is in the early view now
        logic        here;   // the field can be picked this cycle
        logic [63:0] value;  // its bytes, the last one in bits 7:0
        logic [11:0] blk;    // the block with its last byte
    } field_t;

    function automatic logic [6:0] field_at(input logic [6:0] last);
        return 7'(cur.pos[2:0]) + last + (cur.shift ? 7'd4 : 7'd0);
    endfunction

    function automatic field_t pick(input logic [6:0] at);
        logic [11:0]  delta, rel, rel_h;
        logic         due, age1, age2;
        logic [127:0] win;
        delta = 12'(at[6:3]);
        rel   = early_blk - cur.pos[14:3];
        rel_h = lb - cur.pos[14:3];
        due   = early_valid && rel == delta;
        age1  = rel_h == delta;
        age2  = rel_h == delta + 12'd1;  // the field lies within h2
        // From registers alone, so the block's compare does not sit in front of the bytes.
        win   = age1 ? {h1, h2} : age2 ? {h2, 64'd0} : {early_bytes, early_prev};
        pick.due   = due;
        pick.here  = due || age1 || age2;
        pick.value = bswap(win[8*(4'(at[2:0]) + 4'd1) +: 64]);
        pick.blk   = cur.pos[14:3] + delta;
    endfunction

    field_t id, side, qty, price, last;

    always_comb begin
        id    = pick(cur.id_at);
        side  = pick(field_at(SIDE_END));
        qty   = pick(field_at(cur.kind[K_A] ? QTY_END_A : QTY_END));
        price = pick(field_at(cur.kind[K_C] ? PRICE_END_C : PRICE_END));
        last  = pick(field_at(last_end(cur.kind)));
    end

    wire has_qty   = !cur.kind[K_D];
    wire has_price = cur.kind[K_A] || cur.kind[K_C] || cur.kind[K_P];

    assign cam_valid    = id_pending && ok && id.here;
    assign cam_word     = id.value[31:0];
    assign cam_kind     = cur.kind;
    assign msg_type     = cur.typ;
    assign msg_idx      = num - 16'd1;
    assign msg_id_blk   = id.blk;
    assign msg_last_blk = last.blk;

    wire emit = rec_pending && ok && last.here;

    // ------------------------------------------------------------------ the record
    // Each field is taken when its block is there, so an early one is held until the last comes.
    logic [7:0]  side_q;
    logic [63:0] qty_q;
    logic [31:0] price_q;

    // Once when its block comes, or at the head if that block is past: a block that has aged
    // further would give it cut.
    wire take_side  = side.due || (is_fresh && side.here);
    wire take_qty   = qty.due || (is_fresh && qty.here);
    wire take_price = price.due || (is_fresh && price.here);

    wire [7:0]  side_now  = take_side ? side.value[7:0] : side_q;
    wire [63:0] qty_now   = take_qty ? qty.value : qty_q;
    wire [31:0] price_now = take_price ? price.value[31:0] : price_q;

    always_ff @(posedge clk) begin
        if (is_fresh) held_num <= num;
        want_id  <= id_pending && !cam_valid;
        want_rec <= rec_pending && !emit;
        if (rec_pending) begin
            side_q  <= side_now;
            qty_q   <= qty_now;
            price_q <= price_now;
        end

        rec_valid <= emit;
        if (emit) begin
            rec_type         <= cur.typ;
            rec_idx          <= msg_idx;
            rec_side         <= side_now;
            rec_quantity     <= has_qty ? qty_now : '0;
            rec_price        <= has_price ? price_now : '0;
            rec_has_quantity <= has_qty;
            rec_has_price    <= has_price;
            rec_id_blk       <= id.blk;
            rec_last_blk     <= last.blk;
        end

        // A new frame: what the last one left unfinished (cut short) is gone.
        if (early_valid && early_blk == '0) begin
            want_id  <= 1'b0;
            want_rec <= 1'b0;
        end
        if (rst) begin
            want_id   <= 1'b0;
            want_rec  <= 1'b0;
            rec_valid <= 1'b0;
        end
    end

    wire unused_ok = &{1'b0, side.value[63:8], side.blk, price.value[63:32],
                       price.blk, qty.blk, id.value[63:32], id.due, last.value, last.due, 1'b0};

endmodule

`default_nettype wire
