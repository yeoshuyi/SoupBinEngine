// Test harness: flow_host on a flow_table of 4 flows; frame ports held quiet except a frame
// marker the test drives to hold a flip pending.

`default_nettype none

module flow_host_table
    import flow_pkg::*;
(
    input  wire          host_clk,
    input  wire          host_rst,
    input  wire          host_go,
    input  wire  [1:0]   host_op,
    input  wire  [3:0]   host_flow,
    input  wire  [3:0]   host_field,
    input  wire  [63:0]  host_value,
    output logic         host_busy,
    output logic         host_refused,
    output logic [63:0]  host_rd_value,
    output logic [31:0]  host_lost,
    input  wire          clk,
    input  wire          rst,
    input  wire          frm_begin,
    input  wire          frm_end,
    input  wire  [1:0]   frm_flow
);

    logic        wr, refused, own_req, own_fpga, lk_hit;
    logic [1:0]  wr_flow, own_flow, rd_flow, lk_flow;
    field_t      wr_field;
    logic [63:0] wr_value;
    logic [3:0]  own_pending;
    flow_t       rd, st;
    logic [127:0] st_ctr;

    flow_host #(.N(4)) host_i (
        .host_clk(host_clk), .host_rst(host_rst), .host_go(host_go), .host_op(host_op),
        .host_flow(host_flow), .host_field(host_field), .host_value(host_value),
        .host_busy(host_busy), .host_refused(host_refused), .host_rd_value(host_rd_value),
        .host_lost(host_lost), .clk(clk), .rst(rst),
        .tbl_wr(wr), .tbl_wr_flow(wr_flow), .tbl_wr_field(wr_field), .tbl_wr_value(wr_value),
        .tbl_refused(refused), .tbl_own_req(own_req), .tbl_own_flow(own_flow),
        .tbl_own_fpga(own_fpga), .tbl_own_pending(own_pending), .tbl_rd_flow(rd_flow), .tbl_rd(rd)
    );

    flow_table #(.N(4)) table_i (
        .clk(clk), .rst(rst),
        .host_wr(wr), .host_wr_flow(wr_flow), .host_wr_field(wr_field), .host_wr_value(wr_value),
        .host_refused(refused), .own_req(own_req), .own_flow(own_flow), .own_fpga(own_fpga),
        .own_pending(own_pending), .rd_flow(rd_flow), .rd(rd),
        .lk_key('0), .lk_hit(lk_hit), .lk_flow(lk_flow), .st_flow('0), .st(st), .st_ctr(st_ctr),
        .owned(), .keys(),
        .frm_begin(frm_begin), .frm_begin_flow(frm_flow), .frm_end(frm_end),
        .frm_end_flow(frm_flow), .frm_commit(1'b0), .frm_seq_adv('0), .frm_ctr_used(1'b0),
        .frm_rst(1'b0)
    );

    wire unused_ok = &{1'b0, lk_hit, lk_flow, st, st_ctr, 1'b0};

endmodule

`default_nettype wire
