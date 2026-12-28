// Test harness: t2t_emit on the header rows and templates of a t2t_tables, loaded through its
// table port. The CAM, rules and log sides are tied off.

`default_nettype none

module t2t_emit_tables #(
    parameter int unsigned F     = 16,
    parameter int unsigned SLOTS = 64,
    localparam int unsigned FW = F > 1 ? $clog2(F) : 1,
    localparam int unsigned SW = $clog2(SLOTS)
) (
    input  wire                 clk,
    input  wire                 rst,

    input  wire  [7:0]          tbl_addr_word,
    input  wire  [9:0]          tbl_addr_row,
    input  wire  [2:0]          tbl_addr_table,
    input  wire                 tbl_addr_from_active,
    input  wire                 tbl_addr_wr,
    input  wire  [31:0]         tbl_wdata,
    input  wire                 tbl_wdata_wr,
    output logic [31:0]         tbl_rdata,
    input  wire                 bank_wr,
    output logic                active,
    output logic                tbl_busy,
    output logic [F-1:0][31:0]  hdr_len,

    input  wire                 go,
    input  wire  [FW-1:0]       go_flow,
    input  wire  [SW-1:0]       go_slot,
    input  wire  [7:0]          go_len,
    output logic                busy,
    output logic                idle,
    input  wire                 poison,

    output logic [63:0]         hot_tx_tdata,
    output logic [7:0]          hot_tx_tkeep,
    output logic                hot_tx_tvalid,
    input  wire                 hot_tx_tready,
    output logic                hot_tx_tlast,
    output logic                hot_tx_tuser,
    output logic                hot_tx_tstart,
    input  wire                 hot_tx_started,
    output logic [3:0]          hot_tx_flow,
    output logic                hot_tx_ctr,
    output logic                hot_tx_stamp
);

    localparam int unsigned TAW = $clog2(32 * SLOTS);

    logic [FW-1:0]   sel;
    logic [5:0][63:0] head;
    logic            swap_now, emit_shadow;
    logic            tpl_rd_en;
    logic [TAW-1:0]  tpl_rd_addr;
    logic [63:0]     tpl_rd_data;

    t2t_tables #(.F(F), .SLOTS(SLOTS)) tables_i (
        .clk, .rst,
        .tbl_addr_word, .tbl_addr_row, .tbl_addr_table, .tbl_addr_autoinc(1'b1),
        .tbl_addr_from_active, .tbl_addr_wr, .tbl_wdata, .tbl_wdata_wr, .tbl_rdata_rd(1'b0),
        .tbl_rdata, .tbl_cursor_word(), .tbl_cursor_row(), .tbl_cursor_table(),
        .tbl_cursor_autoinc(), .tbl_cursor_from_active(), .range_error_set(),
        .bank_swap(1'b1), .bank_wr, .active, .busy(tbl_busy), .swap_ok(1'b1),
        .swap_now, .emit_shadow,
        .in_valid(1'b0), .in_first(1'b0), .in_last(1'b0), .in_mask('0), .in_word('0), .take('0),
        .match(), .hit(), .hit_idx(), .hit_flow(), .hit_slot(), .live_valid(), .live_flow(),
        .live_slot(),
        .rule_row(), .rule_masks(),
        .tpl_rd_en, .tpl_rd_addr, .tpl_rd_data,
        .hdr_len, .hdr_ok(), .hdr_sel(sel), .hdr_head(head),
        .log_rd_en(), .log_rd_row(), .log_rd_word(), .log_rd_data('0)
    );

    t2t_emit #(.F(F), .SLOTS(SLOTS)) emit_i (
        .clk, .rst, .go, .go_flow, .go_slot, .go_len, .busy, .idle, .poison,
        .swap_now, .emit_shadow, .sel, .head,
        .tpl_rd_en, .tpl_rd_addr, .tpl_rd_data,
        .hot_tx_tdata, .hot_tx_tkeep, .hot_tx_tvalid, .hot_tx_tready, .hot_tx_tlast,
        .hot_tx_tuser, .hot_tx_tstart, .hot_tx_started, .hot_tx_flow, .hot_tx_ctr, .hot_tx_stamp
    );

endmodule

`default_nettype wire
