// The host's commands to the flow table, from host_clk: one at a time, each with its answer.
//
// The host sets host_op, host_flow (< N), host_field and host_value, raises host_go for a cycle, and
// holds them until host_busy falls (cdc_cmd). Then host_refused and host_rd_value hold the answer:
// - OP_WRITE sets host_field (flow_pkg::field_t) of host_flow to host_value; host_refused if the
//   FPGA owns the flow and the field isn't F_ACK.
// - OP_OWN asks for host_flow's owner to become the FPGA (host_value[0] = 1) or the host. The flip
//   waits for the flow's frame in progress, if any: read F_ENABLE until own_pending clears.
// - OP_READ reads host_field of host_flow into host_rd_value, laid out as written, except F_ENABLE:
//   bit 0 enable, 1 fpga (the FPGA owns it), 2 own_pending, 3 wrapped (the counter wrapped).
// Parameters : N (flows, as flow_table)
// Latency    : host_busy for about 10 host_clk cycles per command
// Back-press.: host_busy
// Resources  : cdc_cmd of 74 + 65 bits, a 64-bit read multiplexer

`default_nettype none

module flow_host
    import flow_pkg::*;
#(
    parameter int unsigned N = 4,
    localparam int unsigned FW = N > 1 ? $clog2(N) : 1
) (
    input  wire              host_clk,
    input  wire              host_rst,
    input  wire              host_go,
    input  wire  [1:0]       host_op,
    input  wire  [3:0]       host_flow,
    input  wire  [3:0]       host_field,
    input  wire  [63:0]      host_value,
    output logic             host_busy,
    output logic             host_refused,
    output logic [63:0]      host_rd_value,
    output logic [31:0]      host_lost,

    input  wire              clk,
    input  wire              rst,
    output logic             tbl_wr,
    output logic [FW-1:0]    tbl_wr_flow,
    output field_t           tbl_wr_field,
    output logic [63:0]      tbl_wr_value,
    input  wire              tbl_refused,
    output logic             tbl_own_req,
    output logic [FW-1:0]    tbl_own_flow,
    output logic             tbl_own_fpga,
    input  wire  [N-1:0]     tbl_own_pending,
    output logic [FW-1:0]    tbl_rd_flow,
    input  var flow_t        tbl_rd
);

    localparam logic [1:0] OP_WRITE = 2'd0, OP_OWN = 2'd1, OP_READ = 2'd2;

    logic        valid, done, refused;
    logic [73:0] cmd;
    logic [63:0] rd_value;

    cdc_cmd #(.W(74), .RW(65)) cdc_i (
        .src_clk(host_clk), .src_rst(host_rst), .src_go(host_go),
        .src_cmd({host_op, host_flow, host_field, host_value}), .src_busy(host_busy),
        .src_result({host_refused, host_rd_value}), .src_lost(host_lost),
        .dst_clk(clk), .dst_rst(rst), .dst_valid(valid), .dst_cmd(cmd), .dst_done(done),
        .dst_result({refused, rd_value})
    );

    wire [1:0]  op    = cmd[73:72];
    wire [3:0]  flow  = cmd[71:68];
    wire [3:0]  field = cmd[67:64];
    wire [63:0] value = cmd[63:0];

    assign tbl_wr       = valid && op == OP_WRITE;
    assign tbl_wr_flow  = FW'(flow);
    assign tbl_wr_field = field_t'(field);
    assign tbl_wr_value = value;
    assign tbl_own_req  = valid && op == OP_OWN;
    assign tbl_own_flow = FW'(flow);
    assign tbl_own_fpga = value[0];
    assign tbl_rd_flow  = FW'(flow);

    // A write's refusal comes a cycle later (flow_table registers it); answer every command then.
    always_ff @(posedge clk) begin
        done <= valid;
        if (rst) done <= 1'b0;
    end
    assign refused = op == OP_WRITE && tbl_refused;

    always_comb begin
        rd_value = '0;
        if (op == OP_READ) begin
            case (field)
                F_LOCAL_IP:  rd_value = 64'(tbl_rd.key.local_ip);
                F_REMOTE_IP: rd_value = 64'(tbl_rd.key.remote_ip);
                F_PORTS:     rd_value = 64'({tbl_rd.key.local_port, tbl_rd.key.remote_port});
                F_SEQ:       rd_value = 64'(tbl_rd.seq);
                F_ACK:       rd_value = 64'(tbl_rd.ack);
                F_IP_ID:     rd_value = 64'(tbl_rd.ip_id);
                F_CTR:       rd_value = tbl_rd.ctr;
                F_CTR_CFG:   rd_value = 64'(tbl_rd.cfg);
                F_ENABLE:    rd_value = 64'({tbl_rd.wrapped, tbl_own_pending[FW'(flow)],
                                             tbl_rd.fpga, tbl_rd.enable});
                default:     rd_value = '0;
            endcase
        end
    end

    // A flow number has 4 bits on the host side, FW here.
    wire unused_ok = &{1'b0, flow, 1'b0};

endmodule

`default_nettype wire
