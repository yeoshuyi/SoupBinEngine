// The trigger block's banked tables behind the host's indirect port (tbl_addr, tbl_wdata,
// tbl_rdata, docs/t2t.md): the CAM, the rule rows, the order templates and the flow header rows,
// plus a read port to the event log.
//
// The cursor is the last tbl_addr written. tbl_wdata writes the shadow bank at the cursor, then
// steps the word if autoinc is set. tbl_rdata is fetched ahead: after every tbl_addr, tbl_wdata
// and swap (and after reset) the word at the cursor is read, so it is ready when the host reads.
// A log record written after that fetch shows only after the next tbl_addr. An access outside its
// table (no such table, row or word, or a write to the log) pulses range_error_set for the
// register block's sticky flag; a write is dropped, and tbl_rdata holds 0. tbl_rdata_rd says the
// host reads tbl_rdata in this cycle: only then does a read outside a table count.
// swap flips all four tables in one cycle, in the first cycle with swap_ok high once the command
// has reached every table, so no frame sees two images. busy is high while any of this runs; the
// port takes no command in that time, so busy must hold the host's next access back (axil_cdc's
// dst_hold).
//
// Layouts: a CAM row is two words, of which word 1 keeps only valid, flow and slot (the other bits
// read 0). A rule row is 8 words in t2t_rule_tbl. A template slot is 48 words split over
// two RAMs: word 2k goes to the even one and word 2k+1 to the odd one, both at {slot, k} (32
// places a slot, 24 used), so beat k of a slot is one read at {slot, k} with word 2k in the low
// half. The emitter reads the header and template from the bank live at go, selected by
// emit_shadow. A host read of the same template bank waits for a free cycle. A write to the
// shadow headers or templates waits while the emitter still uses that bank. The CSR holds
// tbl_wdata until the next write. rule_row is the live rule row of the CAM's
// hit_idx, in the same cycle as the hit, and rule_masks every live entry's type and side masks
// (t2t_rule_tbl). The log RAM is outside: log_rd_data must follow log_rd_en by one cycle.
//
// Parameters : N (CAM entries, up to 64), SLOTS (templates, up to 64), F (flows, up to 16),
//              LOG_RECORDS (log ring size); all powers of two but F
// Latency    : tpl_rd_data 1 cycle after its rd_en; rule_row 0 cycles after the hit. busy,
//              counted from the cycle of the command's strobe up to the last cycle it is high:
//                tbl_addr       3 to the CAM, rules, headers or log; 12 to templates; 2 outside
//                tbl_wdata      3 to the CAM, rules or headers; 21 to templates; 1 dropped;
//                               if the cursor then lies outside, 2 and 11
//                swap           13 with the cursor at the CAM, rules, headers or log; 22 at
//                               templates; 12 outside; plus the wait for swap_ok
//                after reset    2
//              plus any wait for a free template read port or a shadow bank still in use
// Back-press.: busy
// Resources  : obid_cam, t2t_hdr_regs, t2t_rule_tbl and two lut_banked (W 32): 2 x 64 SLOTS x
//              32 bits of block RAM

`default_nettype none

module t2t_tables #(
    parameter int unsigned N           = 64,
    parameter int unsigned SLOTS       = 64,
    parameter int unsigned F           = 16,
    parameter int unsigned LOG_RECORDS = 128,
    localparam int unsigned IW  = $clog2(N),
    localparam int unsigned FW  = F > 1 ? $clog2(F) : 1,
    localparam int unsigned LW  = $clog2(LOG_RECORDS),
    localparam int unsigned TAW = $clog2(32 * SLOTS)
) (
    input  wire                 clk,
    input  wire                 rst,

    // the register block
    input  wire  [7:0]          tbl_addr_word,
    input  wire  [9:0]          tbl_addr_row,
    input  wire  [2:0]          tbl_addr_table,
    input  wire                 tbl_addr_autoinc,
    input  wire                 tbl_addr_from_active,
    input  wire                 tbl_addr_wr,
    input  wire  [31:0]         tbl_wdata,
    input  wire                 tbl_wdata_wr,
    input  wire                 tbl_rdata_rd,
    output logic [31:0]         tbl_rdata,
    output logic [7:0]          tbl_cursor_word,
    output logic [9:0]          tbl_cursor_row,
    output logic [2:0]          tbl_cursor_table,
    output logic                tbl_cursor_autoinc,
    output logic                tbl_cursor_from_active,
    output logic                range_error_set,
    input  wire                 bank_swap,
    input  wire                 bank_wr,
    output logic                active,
    output logic                busy,

    input  wire                 swap_ok,    // between frames: a swap may happen in this cycle

    // the CAM's hot side (obid_cam)
    input  wire                 in_valid,
    input  wire                 in_first,
    input  wire                 in_last,
    input  wire  [3:0]          in_mask,
    input  wire  [31:0]         in_word,
    input  wire  [N-1:0]        take,
    output logic [N-1:0]        match,
    output logic                hit,
    output logic [IW-1:0]       hit_idx,
    output logic [3:0]          hit_flow,
    output logic [5:0]          hit_slot,
    output logic [N-1:0]        live_valid,
    output logic [N-1:0][3:0]   live_flow,
    output logic [N-1:0][5:0]   live_slot,

    // the live rules (t2t_rule_tbl)
    output logic [7:0][31:0]    rule_row,      // of hit_idx
    output logic [N-1:0][6:0]   rule_masks,    // {side mask, type mask} of every entry

    // the emitter follows its bank across swaps
    output logic                swap_now,
    input  wire                 emit_shadow,

    // templates
    input  wire                 tpl_rd_en,
    input  wire  [TAW-1:0]      tpl_rd_addr,   // {slot, beat}
    output logic [63:0]         tpl_rd_data,

    // header rows (t2t_hdr_regs)
    output logic [F-1:0][31:0]  hdr_len,
    output logic [F-1:0]        hdr_ok,
    input  wire  [FW-1:0]       hdr_sel,
    output logic [5:0][63:0]    hdr_head,

    // the event log
    output logic                log_rd_en,
    output logic [LW-1:0]       log_rd_row,
    output logic [3:0]          log_rd_word,
    input  wire  [31:0]         log_rd_data
);

    import lut_banked_pkg::*;

    typedef enum logic [2:0] {
        TBL_CAM = 3'd0,
        TBL_RULES = 3'd1,
        TBL_TEMPLATES = 3'd2,
        TBL_HEADERS = 3'd3,
        TBL_LOG = 3'd4
    } table_e;

    typedef enum logic [2:0] {
        S_IDLE,
        S_FETCH,      // start the read at the cursor
        S_READ,       // wait for its word
        S_WAIT_LUTS,  // a lut_banked write or swap is finishing
        S_SWAP        // wait for the tables to hold the swap, then for swap_ok
    } state_e;

    // cycles from the swap strobe until every lut_banked holds its command (cdc_cmd takes up to 4
    // cycles to deliver it, and one more makes it pending)
    localparam logic [2:0] SWAP_ARM = 3'd6;

    state_e     state;
    logic [2:0] arm_count;

    // ------------------------------------------------------------------ the cursor's table
    logic        row_ok, word_ok;
    logic [31:0] row;
    assign row = 32'(tbl_cursor_row);

    always_comb begin
        row_ok  = 1'b0;
        word_ok = 1'b0;
        case (tbl_cursor_table)
            TBL_CAM:       begin row_ok = row < N;           word_ok = tbl_cursor_word < 8'd2;  end
            TBL_RULES:     begin row_ok = row < N;           word_ok = tbl_cursor_word < 8'd8;  end
            TBL_TEMPLATES: begin row_ok = row < SLOTS;       word_ok = tbl_cursor_word < 8'd48; end
            TBL_HEADERS:   begin row_ok = row < F;           word_ok = tbl_cursor_word < 8'd13; end
            TBL_LOG:       begin row_ok = row < LOG_RECORDS; word_ok = tbl_cursor_word < 8'd16; end
            default: ;
        endcase
    end

    wire rd_ok = row_ok && word_ok;
    wire wr_ok = rd_ok && tbl_cursor_table != TBL_LOG;

    // ------------------------------------------------------------------ commands
    wire idle     = state == S_IDLE;
    wire swap_req = bank_wr && bank_swap;
    logic write_wait;
    wire protect_shadow = emit_shadow && (tbl_cursor_table == TBL_HEADERS ||
                                          tbl_cursor_table == TBL_TEMPLATES);
    wire write_req = idle && (tbl_wdata_wr || write_wait) && wr_ok;
    wire do_write = write_req && !protect_shadow;
    wire do_read  = state == S_FETCH && rd_ok;
    wire do_swap  = idle && swap_req;
    assign swap_now = state == S_SWAP && arm_count == SWAP_ARM && swap_ok;

    assign busy            = !idle || write_wait || tbl_addr_wr || tbl_wdata_wr || swap_req;
    assign range_error_set = (tbl_wdata_wr && !wr_ok) || (tbl_rdata_rd && !rd_ok);

    wire at_cam     = tbl_cursor_table == TBL_CAM;
    wire at_rules   = tbl_cursor_table == TBL_RULES;
    wire at_tpl     = tbl_cursor_table == TBL_TEMPLATES;
    wire at_headers = tbl_cursor_table == TBL_HEADERS;
    wire at_tpl_odd = at_tpl && tbl_cursor_word[0];

    logic        even_busy, odd_busy;
    wire         luts_busy = even_busy || odd_busy;
    logic [31:0] cam_rdata, rules_rdata, even_rdata, odd_rdata, hdr_rdata;

    logic [31:0] fetched;
    always_comb begin
        case (tbl_cursor_table)
            TBL_CAM:       fetched = cam_rdata;
            TBL_RULES:     fetched = rules_rdata;
            TBL_TEMPLATES: fetched = tbl_cursor_word[0] ? odd_rdata : even_rdata;
            TBL_HEADERS:   fetched = hdr_rdata;
            default:       fetched = log_rd_data;
        endcase
    end

    always_ff @(posedge clk) begin
        write_wait <= !rst && write_req && protect_shadow;
        case (state)
            S_IDLE: begin
                if (tbl_addr_wr) begin
                    tbl_cursor_word        <= tbl_addr_word;
                    tbl_cursor_row         <= tbl_addr_row;
                    tbl_cursor_table       <= tbl_addr_table;
                    tbl_cursor_autoinc     <= tbl_addr_autoinc;
                    tbl_cursor_from_active <= tbl_addr_from_active;
                    state                  <= S_FETCH;
                end
                if (do_write) begin
                    if (tbl_cursor_autoinc) tbl_cursor_word <= tbl_cursor_word + 8'd1;
                    state <= at_tpl ? S_WAIT_LUTS : S_FETCH;
                end
                if (do_swap) begin
                    arm_count <= 3'd1;
                    state     <= S_SWAP;
                end
            end
            S_FETCH: begin
                if (rd_ok) begin
                    state <= S_READ;
                end else begin
                    tbl_rdata <= '0;
                    state     <= S_IDLE;
                end
            end
            S_READ: begin
                if (!luts_busy) begin
                    tbl_rdata <= fetched;
                    state     <= S_IDLE;
                end
            end
            S_WAIT_LUTS: if (!luts_busy) state <= S_FETCH;
            default: begin  // S_SWAP
                if (arm_count != SWAP_ARM) arm_count <= arm_count + 3'd1;
                if (swap_now) state <= S_WAIT_LUTS;
            end
        endcase
        if (rst) begin
            state                  <= S_FETCH;
            tbl_cursor_word        <= '0;
            tbl_cursor_row         <= '0;
            tbl_cursor_table       <= '0;
            tbl_cursor_autoinc     <= 1'b0;
            tbl_cursor_from_active <= 1'b0;
        end
    end

    assign log_rd_en   = do_read && tbl_cursor_table == TBL_LOG;
    assign log_rd_row  = tbl_cursor_row[LW-1:0];
    assign log_rd_word = tbl_cursor_word[3:0];

    // ------------------------------------------------------------------ the tables
    obid_cam #(.N(N)) u_cam (
        .clk, .rst, .in_valid, .in_first, .in_last, .in_mask, .in_word, .take,
        .match, .hit, .hit_idx, .hit_flow, .hit_slot, .live_valid, .live_flow, .live_slot,
        .h_wr(do_write && at_cam), .h_row(tbl_cursor_row[IW-1:0]), .h_word(tbl_cursor_word[0]),
        .h_wdata(tbl_wdata), .h_rd(do_read && at_cam), .h_rd_live(tbl_cursor_from_active),
        .h_rdata(cam_rdata), .swap(swap_now), .live(active)
    );

    t2t_hdr_regs #(.F(F)) u_hdr (
        .clk, .rst,
        .h_wr(do_write && at_headers), .h_row(tbl_cursor_row[FW-1:0]),
        .h_word(tbl_cursor_word[3:0]), .h_wdata(tbl_wdata), .h_rd(do_read && at_headers),
        .h_rd_live(tbl_cursor_from_active), .h_rdata(hdr_rdata), .swap(swap_now), .live(),
        .len(hdr_len), .header_ok(hdr_ok), .head_shadow(emit_shadow),
        .sel(hdr_sel), .head(hdr_head)
    );

    wire [1:0] lut_op = do_swap ? OP_SWAP
                      : do_write ? OP_WRITE
                      : tbl_cursor_from_active ? OP_READ_LIVE : OP_READ_SHADOW;
    wire lut_go = do_write || do_read;

    t2t_rule_tbl #(.N(N)) u_rules (
        .clk, .rst,
        .h_wr(do_write && at_rules), .h_row(tbl_cursor_row[IW-1:0]),
        .h_word(tbl_cursor_word[2:0]), .h_wdata(tbl_wdata), .h_rd(do_read && at_rules),
        .h_rd_live(tbl_cursor_from_active), .h_rdata(rules_rdata), .swap(swap_now), .live(),
        .hit_idx, .rule_row, .masks(rule_masks)
    );

    wire [TAW-1:0] tpl_addr = {tbl_cursor_row[TAW-6:0], tbl_cursor_word[5:1]};

    lut_banked #(.W(32), .DEPTH(32 * SLOTS)) u_tpl_even (
        .clk, .rst, .rd_shadow(emit_shadow),
        .rd_en(tpl_rd_en), .rd_addr(tpl_rd_addr), .rd_data(tpl_rd_data[31:0]),
        .swap_ok(swap_now), .live(), .swapped(),
        .h_clk(clk), .h_rst(rst), .h_go(do_swap || (lut_go && at_tpl && !at_tpl_odd)),
        .h_op(lut_op), .h_addr(tpl_addr), .h_wdata(tbl_wdata), .h_busy(even_busy),
        .h_rdata(even_rdata), .h_live(), .h_lost()
    );

    lut_banked #(.W(32), .DEPTH(32 * SLOTS)) u_tpl_odd (
        .clk, .rst, .rd_shadow(emit_shadow),
        .rd_en(tpl_rd_en), .rd_addr(tpl_rd_addr), .rd_data(tpl_rd_data[63:32]),
        .swap_ok(swap_now), .live(), .swapped(),
        .h_clk(clk), .h_rst(rst), .h_go(do_swap || (lut_go && at_tpl_odd)),
        .h_op(lut_op), .h_addr(tpl_addr), .h_wdata(tbl_wdata), .h_busy(odd_busy),
        .h_rdata(odd_rdata), .h_live(), .h_lost()
    );

endmodule

`default_nettype wire
