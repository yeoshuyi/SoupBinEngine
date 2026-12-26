// Test harness: nic_core behind the PCIe host path of top_nic_pcie, with the XDMA's two masters as
// plain ports: BAR 0 (s_axil_, AXI4-Lite) and DMA (s_axi_, AXI4, 256-bit) through axi_to_axil, taking
// turns in axil_arbiter. Wired as in top_nic_pcie; the hot-path ports are tied off.

`default_nettype none

module nic_pcie_path (
    input  wire                 clk,
    input  wire                 rst,
    input  wire  [1:0]          rx_clk,
    input  wire  [1:0]          rx_rst,
    input  wire  [1:0][63:0]    serdes_rx_data,
    output logic [1:0][63:0]    serdes_tx_data,
    output logic [1:0]          block_lock,

    input  wire                 host_clk,
    input  wire                 host_rst,

    input  wire  [31:0]         s_axil_awaddr,
    input  wire                 s_axil_awvalid,
    output logic                s_axil_awready,
    input  wire  [31:0]         s_axil_wdata,
    input  wire  [3:0]          s_axil_wstrb,
    input  wire                 s_axil_wvalid,
    output logic                s_axil_wready,
    output logic [1:0]          s_axil_bresp,
    output logic                s_axil_bvalid,
    input  wire                 s_axil_bready,
    input  wire  [31:0]         s_axil_araddr,
    input  wire                 s_axil_arvalid,
    output logic                s_axil_arready,
    output logic [31:0]         s_axil_rdata,
    output logic [1:0]          s_axil_rresp,
    output logic                s_axil_rvalid,
    input  wire                 s_axil_rready,

    input  wire  [3:0]          s_axi_awid,
    input  wire  [63:0]         s_axi_awaddr,
    input  wire  [7:0]          s_axi_awlen,
    input  wire  [2:0]          s_axi_awsize,
    input  wire  [1:0]          s_axi_awburst,
    input  wire                 s_axi_awvalid,
    output logic                s_axi_awready,
    input  wire  [255:0]        s_axi_wdata,
    input  wire  [31:0]         s_axi_wstrb,
    input  wire                 s_axi_wlast,
    input  wire                 s_axi_wvalid,
    output logic                s_axi_wready,
    output logic [3:0]          s_axi_bid,
    output logic [1:0]          s_axi_bresp,
    output logic                s_axi_bvalid,
    input  wire                 s_axi_bready,
    input  wire  [3:0]          s_axi_arid,
    input  wire  [63:0]         s_axi_araddr,
    input  wire  [7:0]          s_axi_arlen,
    input  wire  [2:0]          s_axi_arsize,
    input  wire  [1:0]          s_axi_arburst,
    input  wire                 s_axi_arvalid,
    output logic                s_axi_arready,
    output logic [3:0]          s_axi_rid,
    output logic [255:0]        s_axi_rdata,
    output logic [1:0]          s_axi_rresp,
    output logic                s_axi_rlast,
    output logic                s_axi_rvalid,
    input  wire                 s_axi_rready
);

    wire [63:0] h_awaddr, h_araddr, h_wdata, h_rdata;
    wire [7:0]  h_wstrb;
    wire [3:0]  h_bresp, h_rresp;
    wire [1:0]  h_awvalid, h_awready, h_wvalid, h_wready, h_bvalid, h_bready;
    wire [1:0]  h_arvalid, h_arready, h_rvalid, h_rready;

    assign h_awaddr[31:0] = s_axil_awaddr;
    assign h_awvalid[0]   = s_axil_awvalid;
    assign s_axil_awready = h_awready[0];
    assign h_wdata[31:0]  = s_axil_wdata;
    assign h_wstrb[3:0]   = s_axil_wstrb;
    assign h_wvalid[0]    = s_axil_wvalid;
    assign s_axil_wready  = h_wready[0];
    assign s_axil_bresp   = h_bresp[1:0];
    assign s_axil_bvalid  = h_bvalid[0];
    assign h_bready[0]    = s_axil_bready;
    assign h_araddr[31:0] = s_axil_araddr;
    assign h_arvalid[0]   = s_axil_arvalid;
    assign s_axil_arready = h_arready[0];
    assign s_axil_rdata   = h_rdata[31:0];
    assign s_axil_rresp   = h_rresp[1:0];
    assign s_axil_rvalid  = h_rvalid[0];
    assign h_rready[0]    = s_axil_rready;

    axi_to_axil #(.DATA_W(256), .ADDR_W(64), .ID_W(4), .AXIL_ADDR_W(32)) dma_i (
        .clk(host_clk), .rst(host_rst),
        .s_axi_awid(s_axi_awid), .s_axi_awaddr(s_axi_awaddr), .s_axi_awlen(s_axi_awlen),
        .s_axi_awsize(s_axi_awsize), .s_axi_awburst(s_axi_awburst), .s_axi_awvalid(s_axi_awvalid),
        .s_axi_awready(s_axi_awready), .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb),
        .s_axi_wlast(s_axi_wlast), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bid(s_axi_bid), .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid),
        .s_axi_bready(s_axi_bready), .s_axi_arid(s_axi_arid), .s_axi_araddr(s_axi_araddr),
        .s_axi_arlen(s_axi_arlen), .s_axi_arsize(s_axi_arsize), .s_axi_arburst(s_axi_arburst),
        .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready), .s_axi_rid(s_axi_rid),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rlast(s_axi_rlast),
        .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .m_axil_awaddr(h_awaddr[63:32]), .m_axil_awvalid(h_awvalid[1]),
        .m_axil_awready(h_awready[1]), .m_axil_wdata(h_wdata[63:32]), .m_axil_wstrb(h_wstrb[7:4]),
        .m_axil_wvalid(h_wvalid[1]), .m_axil_wready(h_wready[1]), .m_axil_bresp(h_bresp[3:2]),
        .m_axil_bvalid(h_bvalid[1]), .m_axil_bready(h_bready[1]), .m_axil_araddr(h_araddr[63:32]),
        .m_axil_arvalid(h_arvalid[1]), .m_axil_arready(h_arready[1]), .m_axil_rdata(h_rdata[63:32]),
        .m_axil_rresp(h_rresp[3:2]), .m_axil_rvalid(h_rvalid[1]), .m_axil_rready(h_rready[1])
    );

    wire [31:0] axil_awaddr, axil_wdata, axil_araddr, axil_rdata;
    wire [3:0]  axil_wstrb;
    wire [1:0]  axil_bresp, axil_rresp;
    wire        axil_awvalid, axil_awready, axil_wvalid, axil_wready, axil_bvalid, axil_bready;
    wire        axil_arvalid, axil_arready, axil_rvalid, axil_rready;

    axil_arbiter #(.MASTERS(2), .ADDR_W(32)) host_arb_i (
        .clk(host_clk), .rst(host_rst),
        .s_axil_awaddr(h_awaddr), .s_axil_awvalid(h_awvalid), .s_axil_awready(h_awready),
        .s_axil_wdata(h_wdata), .s_axil_wstrb(h_wstrb), .s_axil_wvalid(h_wvalid),
        .s_axil_wready(h_wready), .s_axil_bresp(h_bresp), .s_axil_bvalid(h_bvalid),
        .s_axil_bready(h_bready), .s_axil_araddr(h_araddr), .s_axil_arvalid(h_arvalid),
        .s_axil_arready(h_arready), .s_axil_rdata(h_rdata), .s_axil_rresp(h_rresp),
        .s_axil_rvalid(h_rvalid), .s_axil_rready(h_rready),
        .m_axil_awaddr(axil_awaddr), .m_axil_awvalid(axil_awvalid), .m_axil_awready(axil_awready),
        .m_axil_wdata(axil_wdata), .m_axil_wstrb(axil_wstrb), .m_axil_wvalid(axil_wvalid),
        .m_axil_wready(axil_wready), .m_axil_bresp(axil_bresp), .m_axil_bvalid(axil_bvalid),
        .m_axil_bready(axil_bready), .m_axil_araddr(axil_araddr), .m_axil_arvalid(axil_arvalid),
        .m_axil_arready(axil_arready), .m_axil_rdata(axil_rdata), .m_axil_rresp(axil_rresp),
        .m_axil_rvalid(axil_rvalid), .m_axil_rready(axil_rready)
    );

    nic_core #(.SYNC_STAGES(1)) nic_i (
        .clk(clk), .rst(rst), .rx_clk(rx_clk), .rx_rst(rx_rst),
        .serdes_rx_data(serdes_rx_data), .serdes_tx_data(serdes_tx_data), .block_lock(block_lock),
        .hot_rx_tdata(), .hot_rx_tkeep(), .hot_rx_tvalid(), .hot_rx_tlast(), .hot_rx_tuser(),
        .hot_rx_ts(), .hot_tx_tdata('0), .hot_tx_tkeep('0), .hot_tx_tvalid('0), .hot_tx_tready(),
        .hot_tx_tlast('0), .hot_tx_tuser('0), .hot_tx_tstart('0), .hot_tx_started(),
        .hot_tx_flow('0), .hot_tx_ctr('0),
        .hot_tx_seq_valid(), .hot_tx_seq(),
        .hot_tx_stamp('0), .hot_tx_end(), .hot_tx_poisoned(), .flow_owned(), .flow_end_valid(),
        .flow_end_flow(), .flow_end_ts(),
        .m_t2t_axil_awaddr(), .m_t2t_axil_awvalid(), .m_t2t_axil_awready(1'b0), .m_t2t_axil_wdata(),
        .m_t2t_axil_wstrb(), .m_t2t_axil_wvalid(), .m_t2t_axil_wready(1'b0), .m_t2t_axil_bresp('0),
        .m_t2t_axil_bvalid(1'b0), .m_t2t_axil_bready(), .m_t2t_axil_araddr(), .m_t2t_axil_arvalid(),
        .m_t2t_axil_arready(1'b0), .m_t2t_axil_rdata('0), .m_t2t_axil_rresp('0),
        .m_t2t_axil_rvalid(1'b0), .m_t2t_axil_rready(),
        .host_clk(host_clk), .host_rst(host_rst),
        .s_axil_awaddr(axil_awaddr), .s_axil_awvalid(axil_awvalid), .s_axil_awready(axil_awready),
        .s_axil_wdata(axil_wdata), .s_axil_wstrb(axil_wstrb), .s_axil_wvalid(axil_wvalid),
        .s_axil_wready(axil_wready), .s_axil_bresp(axil_bresp), .s_axil_bvalid(axil_bvalid),
        .s_axil_bready(axil_bready), .s_axil_araddr(axil_araddr), .s_axil_arvalid(axil_arvalid),
        .s_axil_arready(axil_arready), .s_axil_rdata(axil_rdata), .s_axil_rresp(axil_rresp),
        .s_axil_rvalid(axil_rvalid), .s_axil_rready(axil_rready),
        .gt_reset(), .sfp0_loopback(), .sfp1_loopback(), .tx_polarity(), .rx_polarity(),
        .qpll0_lock(1'b1), .tx_done(1'b1), .rx_done(1'b1), .power_good(2'b11), .mod_abs(2'b00),
        .los(2'b00), .tx_fault(2'b00),
        .drp_en(), .drp_we(), .drp_addr(), .drp_di(), .drp_do('0), .drp_rdy(1'b0)
    );

endmodule

`default_nettype wire
