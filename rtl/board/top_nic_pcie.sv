// SPDX-License-Identifier: MIT
// Copyright (c) 2026 AS02MC04-BSP contributors
// Clock, reset, transceiver and LED plumbing as in top_nic; the PCIe endpoint (XDMA, Gen3 x8,
// AXI4 memory-mapped) as in AS02MC04-BSP examples/pcie_dma/rtl/as02mc04_pcie_dma.sv.
//
// The two-port NIC with PCIe as the host channel: nic_core as in top_nic, its host side in the
// XDMA's 250 MHz AXI clock. The host reaches the same address map two ways:
// - BAR 0 (the XDMA's AXI4-Lite master), for registers and small accesses;
// - DMA (the XDMA's AXI4 master, 256-bit bursts through axi_to_axil), for ring data.
// axil_arbiter takes turns between them. The hot-path ports are left unused until the order path
// is built.
// Parameters : SYNC_STAGES (receive clock crossing, 1 or 2), GT_BUFFER_BYPASS, FLOWS (port 0's
//              TCP flows, 0 for none; see nic_core)
// Latency    : n/a (board top)
// Back-press.: n/a (board top)
// Resources  : nic_core, the transceivers, SYSMONE4, the XDMA, axi_to_axil, axil_arbiter

`default_nettype none

module top_nic_pcie #(
    parameter int unsigned SYNC_STAGES      = 1,
    parameter bit          GT_BUFFER_BYPASS = 1'b1,
    parameter int unsigned FLOWS            = 0
) (
    input  wire        clk_100m_p,
    input  wire        clk_100m_n,
    input  wire        sfp_refclk_p,
    input  wire        sfp_refclk_n,

    input  wire  [1:0] sfp_rx_p,
    input  wire  [1:0] sfp_rx_n,
    output logic [1:0] sfp_tx_p,
    output logic [1:0] sfp_tx_n,

    input  wire  [1:0] sfp_mod_abs,
    input  wire  [1:0] sfp_los,
    input  wire  [1:0] sfp_tx_fault,

    input  wire        pcie_refclk_p,
    input  wire        pcie_refclk_n,
    input  wire        pcie_perst_n,
    output logic [7:0] pcie_tx_p,
    output logic [7:0] pcie_tx_n,
    input  wire  [7:0] pcie_rx_p,
    input  wire  [7:0] pcie_rx_n,

    output logic [1:0] sfp_led,
    output logic [3:0] led,
    output logic       led_hb
);

    // The transceiver wizard orders channels by location: index 0 = X0Y14 (SFP1), 1 = X0Y15 (SFP0),
    // so SFP port p uses transceiver index 1 - p.

    // ------------------------------------------------------------------ system clock and reset
    wire clk_100m_ibuf, clk;
    IBUFDS ibufds_sys (.I(clk_100m_p), .IB(clk_100m_n), .O(clk_100m_ibuf));
    BUFG   bufg_sys   (.I(clk_100m_ibuf), .O(clk));

    logic [15:0] por_sr = '1;
    always_ff @(posedge clk) begin
        por_sr <= {por_sr[14:0], 1'b0};
    end
    wire rst = por_sr[15];

    // ------------------------------------------------------------------ PCIe endpoint
    wire pcie_refclk_gt, pcie_refclk;
    IBUFDS_GTE4 #(.REFCLK_HROW_CK_SEL(2'b00)) ibufds_pcie (
        .I(pcie_refclk_p), .IB(pcie_refclk_n), .CEB(1'b0), .O(pcie_refclk_gt), .ODIV2(pcie_refclk)
    );
    wire perst_n;
    IBUF ibuf_perst (.I(pcie_perst_n), .O(perst_n));

    wire         host_clk, host_rst_n, link_up;
    wire [3:0]   dma_awid, dma_bid, dma_arid, dma_rid;
    wire [63:0]  dma_awaddr, dma_araddr;
    wire [7:0]   dma_awlen, dma_arlen;
    wire [2:0]   dma_awsize, dma_arsize;
    wire [1:0]   dma_awburst, dma_arburst, dma_bresp, dma_rresp;
    wire [255:0] dma_wdata, dma_rdata;
    wire [31:0]  dma_wstrb;
    wire         dma_awvalid, dma_awready, dma_wlast, dma_wvalid, dma_wready, dma_bvalid, dma_bready;
    wire         dma_arvalid, dma_arready, dma_rlast, dma_rvalid, dma_rready;

    // Two AXI4-Lite masters onto nic_core: 0 = BAR 0, 1 = DMA (through axi_to_axil).
    wire [63:0] h_awaddr, h_araddr, h_wdata, h_rdata;
    wire [7:0]  h_wstrb;
    wire [3:0]  h_bresp, h_rresp;
    wire [1:0]  h_awvalid, h_awready, h_wvalid, h_wready, h_bvalid, h_bready;
    wire [1:0]  h_arvalid, h_arready, h_rvalid, h_rready;

    xdma_0 xdma_i (
        .sys_clk(pcie_refclk), .sys_clk_gt(pcie_refclk_gt), .sys_rst_n(perst_n),
        .user_lnk_up(link_up),
        .pci_exp_txp(pcie_tx_p), .pci_exp_txn(pcie_tx_n), .pci_exp_rxp(pcie_rx_p),
        .pci_exp_rxn(pcie_rx_n),
        .axi_aclk(host_clk), .axi_aresetn(host_rst_n),
        .usr_irq_req(1'b0), .usr_irq_ack(), .msi_enable(), .msi_vector_width(),
        .m_axi_awid(dma_awid), .m_axi_awaddr(dma_awaddr), .m_axi_awlen(dma_awlen),
        .m_axi_awsize(dma_awsize), .m_axi_awburst(dma_awburst), .m_axi_awprot(),
        .m_axi_awvalid(dma_awvalid), .m_axi_awlock(), .m_axi_awcache(), .m_axi_awready(dma_awready),
        .m_axi_wdata(dma_wdata), .m_axi_wstrb(dma_wstrb), .m_axi_wlast(dma_wlast),
        .m_axi_wvalid(dma_wvalid), .m_axi_wready(dma_wready),
        .m_axi_bid(dma_bid), .m_axi_bresp(dma_bresp), .m_axi_bvalid(dma_bvalid),
        .m_axi_bready(dma_bready),
        .m_axi_arid(dma_arid), .m_axi_araddr(dma_araddr), .m_axi_arlen(dma_arlen),
        .m_axi_arsize(dma_arsize), .m_axi_arburst(dma_arburst), .m_axi_arprot(),
        .m_axi_arvalid(dma_arvalid), .m_axi_arlock(), .m_axi_arcache(), .m_axi_arready(dma_arready),
        .m_axi_rid(dma_rid), .m_axi_rdata(dma_rdata), .m_axi_rresp(dma_rresp),
        .m_axi_rlast(dma_rlast), .m_axi_rvalid(dma_rvalid), .m_axi_rready(dma_rready),
        .m_axil_awaddr(h_awaddr[31:0]), .m_axil_awprot(), .m_axil_awvalid(h_awvalid[0]),
        .m_axil_awready(h_awready[0]), .m_axil_wdata(h_wdata[31:0]), .m_axil_wstrb(h_wstrb[3:0]),
        .m_axil_wvalid(h_wvalid[0]), .m_axil_wready(h_wready[0]), .m_axil_bvalid(h_bvalid[0]),
        .m_axil_bresp(h_bresp[1:0]), .m_axil_bready(h_bready[0]), .m_axil_araddr(h_araddr[31:0]),
        .m_axil_arprot(), .m_axil_arvalid(h_arvalid[0]), .m_axil_arready(h_arready[0]),
        .m_axil_rdata(h_rdata[31:0]), .m_axil_rresp(h_rresp[1:0]), .m_axil_rvalid(h_rvalid[0]),
        .m_axil_rready(h_rready[0])
    );
    wire host_rst = !host_rst_n;

    axi_to_axil #(.DATA_W(256), .ADDR_W(64), .ID_W(4), .AXIL_ADDR_W(32)) dma_i (
        .clk(host_clk), .rst(host_rst),
        .s_axi_awid(dma_awid), .s_axi_awaddr(dma_awaddr), .s_axi_awlen(dma_awlen),
        .s_axi_awsize(dma_awsize), .s_axi_awburst(dma_awburst), .s_axi_awvalid(dma_awvalid),
        .s_axi_awready(dma_awready), .s_axi_wdata(dma_wdata), .s_axi_wstrb(dma_wstrb),
        .s_axi_wlast(dma_wlast), .s_axi_wvalid(dma_wvalid), .s_axi_wready(dma_wready),
        .s_axi_bid(dma_bid), .s_axi_bresp(dma_bresp), .s_axi_bvalid(dma_bvalid),
        .s_axi_bready(dma_bready), .s_axi_arid(dma_arid), .s_axi_araddr(dma_araddr),
        .s_axi_arlen(dma_arlen), .s_axi_arsize(dma_arsize), .s_axi_arburst(dma_arburst),
        .s_axi_arvalid(dma_arvalid), .s_axi_arready(dma_arready), .s_axi_rid(dma_rid),
        .s_axi_rdata(dma_rdata), .s_axi_rresp(dma_rresp), .s_axi_rlast(dma_rlast),
        .s_axi_rvalid(dma_rvalid), .s_axi_rready(dma_rready),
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

    // ------------------------------------------------------------------ transceivers
    wire sfp_refclk;
    IBUFDS_GTE4 ibufds_sfp_ref (.I(sfp_refclk_p), .IB(sfp_refclk_n), .CEB(1'b0), .O(sfp_refclk), .ODIV2());

    wire         tx_clk, qpll0_lock, tx_done;
    wire [1:0]   gt_rx_clk, rx_done, gt_power_good;
    wire [2:0]   align_error;
    wire [127:0] gt_tx_data, gt_rx_data;
    logic        gt_reset, gt_reset_s;
    logic [2:0]  sfp0_loopback, sfp1_loopback;
    logic [1:0]  tx_polarity, rx_polarity, gt_tx_polarity, gt_rx_polarity;

    for (genvar p = 0; p < 2; p++) begin : g_gt_ctrl
        assign gt_tx_polarity[1 - p] = tx_polarity[p];
        assign gt_rx_polarity[1 - p] = rx_polarity[p];
    end

    // The register is in the host clock; the transceiver reset runs on the free-running clock.
    bsp_sync_bit sync_gt_reset (.clk(clk), .d(gt_reset), .q(gt_reset_s));

    gt_sfp_pair #(.BUFFER_BYPASS(GT_BUFFER_BYPASS)) gt_i (
        .freerun_clk(clk), .reset_all(rst || gt_reset_s), .refclk(sfp_refclk),
        .rx_p({sfp_rx_p[0], sfp_rx_p[1]}), .rx_n({sfp_rx_n[0], sfp_rx_n[1]}),
        .tx_p({sfp_tx_p[0], sfp_tx_p[1]}), .tx_n({sfp_tx_n[0], sfp_tx_n[1]}),
        .loopback({sfp0_loopback, sfp1_loopback}), .tx_polarity(gt_tx_polarity),
        .rx_polarity(gt_rx_polarity),
        .tx_clk(tx_clk), .tx_data(gt_tx_data),
        .rx_clk(gt_rx_clk), .rx_data(gt_rx_data),
        .qpll0_lock(qpll0_lock), .tx_done(tx_done), .rx_done(rx_done), .align_error(align_error),
        .power_good(gt_power_good)
    );

    // ------------------------------------------------------------------ the NIC
    logic             tx_rst;
    logic [1:0]       rx_clk, rx_rst, block_lock;
    logic [1:0][63:0] serdes_rx_data, serdes_tx_data;

    bsp_sync_bit #(.INIT(1'b1)) sync_tx_rst (.clk(tx_clk), .d(!tx_done), .q(tx_rst));
    for (genvar p = 0; p < 2; p++) begin : g_port
        assign rx_clk[p]                 = gt_rx_clk[1 - p];
        assign serdes_rx_data[p]         = gt_rx_data[64*(1 - p) +: 64];
        assign gt_tx_data[64*(1 - p) +: 64] = serdes_tx_data[p];
        bsp_sync_bit #(.INIT(1'b1)) sync_rx_rst (.clk(rx_clk[p]), .d(!rx_done[1 - p]), .q(rx_rst[p]));
    end

    logic       qpll0_lock_s, tx_done_s;
    logic        drp_en, drp_we, drp_rdy;
    logic [7:0]  drp_addr;
    logic [15:0] drp_di, drp_do;
    logic [1:0] rx_done_s, power_good_s, mod_abs_s, los_s, tx_fault_s;

    nic_core #(.SYNC_STAGES(SYNC_STAGES), .FLOWS(FLOWS)) nic_i (
        .clk(tx_clk), .rst(tx_rst), .rx_clk(rx_clk), .rx_rst(rx_rst),
        .serdes_rx_data(serdes_rx_data), .serdes_tx_data(serdes_tx_data), .block_lock(block_lock),
        .hot_rx_tdata(), .hot_rx_tkeep(), .hot_rx_tvalid(), .hot_rx_tlast(), .hot_rx_tuser(),
        .hot_rx_ts(), .hot_tx_tdata('0), .hot_tx_tkeep('0), .hot_tx_tvalid('0), .hot_tx_tready(),
        .hot_tx_tlast('0), .hot_tx_tuser('0), .hot_tx_tstart('0), .hot_tx_started(),
        .hot_tx_flow('0), .hot_tx_ctr('0),
        .hot_tx_seq_valid(), .hot_tx_seq(),
        .hot_tx_stamp('0), .hot_tx_end(), .hot_tx_poisoned(), .flow_owned(), .flow_end_valid(),
        .flow_end_flow(), .flow_end_ts(),
        .trig_early_valid(), .trig_early_bytes(), .trig_early_prev(), .trig_early_blk(),
        .trig_early_shift(), .trig_early_last(), .trig_early_n(), .trig_rx_tdata(),
        .trig_rx_tkeep(), .trig_rx_tvalid(), .trig_rx_tlast(), .trig_fcs_valid(), .trig_fcs_bad(),
        .trig_sof(), .trig_class_valid(), .trig_class_hot(),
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
        .gt_reset(gt_reset), .sfp0_loopback(sfp0_loopback), .sfp1_loopback(sfp1_loopback),
        .tx_polarity(tx_polarity), .rx_polarity(rx_polarity),
        .qpll0_lock(qpll0_lock_s), .tx_done(tx_done_s), .rx_done(&rx_done_s),
        .power_good(power_good_s), .mod_abs(mod_abs_s), .los(los_s), .tx_fault(tx_fault_s),
        .drp_en(drp_en), .drp_we(drp_we), .drp_addr(drp_addr), .drp_di(drp_di), .drp_do(drp_do),
        .drp_rdy(drp_rdy)
    );

    // ------------------------------------------------------------------ SYSMON
    // Continuous sequence of calibration, temperature, VCCINT, VCCAUX and VCCBRAM (UG580), read
    // through nic_core's DRP window. INIT_42 divides DCLK (250 MHz) by 50: the ADC clock must stay
    // at or below 5.2 MHz.
    SYSMONE4 #(
        .INIT_41(16'h2000),
        .INIT_42(16'h3200),
        .INIT_46(16'h0000),
        .INIT_48(16'h4701),
        .SYSMON_VUSER0_BANK(0), .SYSMON_VUSER0_MONITOR("NONE"),
        .SYSMON_VUSER1_BANK(0), .SYSMON_VUSER1_MONITOR("NONE"),
        .SYSMON_VUSER2_BANK(0), .SYSMON_VUSER2_MONITOR("NONE"),
        .SYSMON_VUSER3_BANK(0), .SYSMON_VUSER3_MONITOR("NONE")
    ) sysmon_i (
        .DCLK(host_clk), .DEN(drp_en), .DWE(drp_we), .DADDR(drp_addr), .DI(drp_di), .DO(drp_do),
        .DRDY(drp_rdy), .RESET(host_rst), .CONVST(1'b0), .CONVSTCLK(1'b0),
        .VP(1'b0), .VN(1'b0), .VAUXP(16'h0000), .VAUXN(16'h0000),
        .I2C_SCLK(1'b0), .I2C_SDA(1'b0), .I2C_SCLK_TS(), .I2C_SDA_TS(),
        .SMBALERT_TS(), .ALM(), .OT(),
        .ADC_DATA(), .CHANNEL(), .MUXADDR(),
        .EOC(), .EOS(), .BUSY(),
        .JTAGBUSY(), .JTAGLOCKED(), .JTAGMODIFIED()
    );

    // ------------------------------------------------------------------ status and LEDs
    bsp_sync_bit sync_qpll (.clk(host_clk), .d(qpll0_lock), .q(qpll0_lock_s));
    bsp_sync_bit sync_txd  (.clk(host_clk), .d(tx_done),    .q(tx_done_s));
    for (genvar p = 0; p < 2; p++) begin : g_status
        bsp_sync_bit sync_rxd   (.clk(host_clk), .d(rx_done[1 - p]),       .q(rx_done_s[p]));
        bsp_sync_bit sync_pg    (.clk(host_clk), .d(gt_power_good[1 - p]), .q(power_good_s[p]));
        bsp_sync_bit sync_abs   (.clk(host_clk), .d(sfp_mod_abs[p]),       .q(mod_abs_s[p]));
        bsp_sync_bit sync_los   (.clk(host_clk), .d(sfp_los[p]),           .q(los_s[p]));
        bsp_sync_bit sync_fault (.clk(host_clk), .d(sfp_tx_fault[p]),      .q(tx_fault_s[p]));
    end

    logic [26:0] div = '0;
    always_ff @(posedge clk) begin
        div <= div + 1'b1;
    end
    assign led_hb  = div[26];
    assign sfp_led = block_lock;               // LEDs need no synchroniser
    assign led     = {3'b000, link_up};

    // Transmit buffer-bypass alignment errors are reported by the bring-up design; the NIC relies
    // on tx_done and rx_done, which include alignment.
    wire unused_ok = &{1'b0, align_error, 1'b0};

endmodule

`default_nettype wire
