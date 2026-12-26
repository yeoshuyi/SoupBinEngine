// Test harness: flow_stamper on a flow_table of 4 flows, with the table's host side as ports.

`default_nettype none

module flow_stamper_table
    import flow_pkg::*;
(
    input  wire              clk,
    input  wire              rst,
    input  wire              host_wr,
    input  wire  [1:0]       host_wr_flow,
    input  wire  [3:0]       host_wr_field,
    input  wire  [63:0]      host_wr_value,
    input  wire              own_req,
    input  wire  [1:0]       own_flow,
    input  wire              own_fpga,
    output logic [3:0]       own_pending,
    input  wire  [1:0]       rd_flow,
    output flow_t            rd,

    input  wire  [63:0]      s_axis_tdata,
    input  wire  [7:0]       s_axis_tkeep,
    input  wire              s_axis_tvalid,
    output logic             s_axis_tready,
    input  wire              s_axis_tlast,
    input  wire              s_axis_tuser,
    input  wire              s_hot,
    input  wire              s_stamp,
    input  wire              s_ctr,
    input  wire  [1:0]       s_flow,
    input  wire              s_from0,
    output logic [63:0]      m_axis_tdata,
    output logic [7:0]       m_axis_tkeep,
    output logic             m_axis_tvalid,
    input  wire              m_axis_tready,
    output logic             m_axis_tlast,
    output logic             m_axis_tuser,
    input  wire              m_aborted,
    output logic             m_seq_valid,
    output logic [31:0]      m_seq
);

    logic [1:0]   st_flow, lk_flow, begin_flow, end_flow;
    flow_t        st;
    logic [127:0] st_ctr;
    logic         lk_hit, frm_begin, frm_end, commit, ctr_used, refused;
    logic [15:0]  seq_adv;

    flow_table #(.N(4)) table_i (
        .clk(clk), .rst(rst),
        .host_wr(host_wr), .host_wr_flow(host_wr_flow), .host_wr_field(field_t'(host_wr_field)),
        .host_wr_value(host_wr_value), .host_refused(refused),
        .own_req(own_req), .own_flow(own_flow), .own_fpga(own_fpga), .own_pending(own_pending),
        .rd_flow(rd_flow), .rd(rd),
        .lk_key('0), .lk_hit(lk_hit), .lk_flow(lk_flow),
        .st_flow(st_flow), .st(st), .st_ctr(st_ctr), .owned(), .keys(),
        .frm_begin(frm_begin), .frm_begin_flow(begin_flow), .frm_end(frm_end),
        .frm_end_flow(end_flow), .frm_commit(commit), .frm_seq_adv(seq_adv),
        .frm_ctr_used(ctr_used), .frm_rst(rst)
    );

    flow_stamper #(.N(4)) stamper_i (
        .clk(clk), .rst(rst),
        .s_axis_tdata(s_axis_tdata), .s_axis_tkeep(s_axis_tkeep), .s_axis_tvalid(s_axis_tvalid),
        .s_axis_tready(s_axis_tready), .s_axis_tlast(s_axis_tlast), .s_axis_tuser(s_axis_tuser),
        .s_axis_tstart(1'b0), .s_hot(s_hot), .s_stamp(s_stamp), .s_ctr(s_ctr), .s_flow(s_flow),
        .s_from0(s_from0),
        .m_axis_tdata(m_axis_tdata), .m_axis_tkeep(m_axis_tkeep), .m_axis_tvalid(m_axis_tvalid),
        .m_axis_tready(m_axis_tready), .m_axis_tlast(m_axis_tlast), .m_axis_tuser(m_axis_tuser),
        .m_axis_tstart(), .m_hot(), .m_aborted(m_aborted),
        .m_seq_valid(m_seq_valid), .m_seq(m_seq),
        .st_flow(st_flow), .st(st), .st_ctr(st_ctr),
        .frm_begin(frm_begin), .frm_begin_flow(begin_flow), .frm_end(frm_end),
        .frm_end_flow(end_flow), .frm_commit(commit), .frm_seq_adv(seq_adv),
        .frm_ctr_used(ctr_used)
    );

    wire unused_ok = &{1'b0, lk_hit, lk_flow, refused, 1'b0};

endmodule

`default_nettype wire
