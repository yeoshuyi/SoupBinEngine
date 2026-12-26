// AXI4-Lite access to a RAM whose words are wider than 32 bits (a host ring's data or headers).
//
// Byte address a reaches 32-bit lane (a / 4) % LANES of word a / (4 x LANES); lane 0 is the word's
// low bits. Reads return that lane: the RAM read is issued at the AR handshake, so its registered
// data is ready when csr_axil samples it. A RAM with an output register (RD_LATENCY = 2) gets the
// read one cycle before the handshake, which waits for it. Writes collect lanes 0 .. LANES-2
// (byte strobes honoured) and write the whole word to the RAM when its top lane is written
// (taken whole), so the host writes the lanes of a word in order, top lane last. Addresses past
// the RAM answer SLVERR.
// Parameters : W (RAM word bits, a multiple of 32), WORDS (RAM words), AW (byte address bits),
//              RD_LATENCY (1 or 2: ram_rd_data is that many cycles after ram_rd_en)
// Latency    : as csr_axil, a read's AR handshake RD_LATENCY - 1 cycles after ARVALID; the RAM
//              write happens with the top lane's write
// Back-press.: as csr_axil
// Resources  : csr_axil, (LANES - 1) x 32 flip-flops

`default_nettype none

module axil_ring_port #(
    parameter int unsigned W      = 64,
    parameter int unsigned WORDS  = 1024,
    parameter int unsigned AW     = 17,
    parameter int unsigned RD_LATENCY = 1,
    localparam int unsigned LANES = W / 32,
    localparam int unsigned LW    = LANES > 1 ? $clog2(LANES) : 1,
    localparam int unsigned RW    = $clog2(WORDS)
) (
    input  wire              clk,
    input  wire              rst,

    input  wire  [AW-1:0]    s_axil_awaddr,
    input  wire              s_axil_awvalid,
    output logic             s_axil_awready,
    input  wire  [31:0]      s_axil_wdata,
    input  wire  [3:0]       s_axil_wstrb,
    input  wire              s_axil_wvalid,
    output logic             s_axil_wready,
    output logic [1:0]       s_axil_bresp,
    output logic             s_axil_bvalid,
    input  wire              s_axil_bready,
    input  wire  [AW-1:0]    s_axil_araddr,
    input  wire              s_axil_arvalid,
    output logic             s_axil_arready,
    output logic [31:0]      s_axil_rdata,
    output logic [1:0]       s_axil_rresp,
    output logic             s_axil_rvalid,
    input  wire              s_axil_rready,

    output logic             ram_wr_en,
    output logic [RW-1:0]    ram_wr_addr,
    output logic [W-1:0]     ram_wr_data,
    output logic             ram_rd_en,
    output logic [RW-1:0]    ram_rd_addr,
    input  wire  [W-1:0]     ram_rd_data
);

    localparam int unsigned LANE_LSB = 2;
    localparam int unsigned WORD_LSB = 2 + (LANES > 1 ? LW : 0);

    if (W % 32 != 0 || (LANES & (LANES - 1)) != 0) begin : g_bad
        $error("axil_ring_port: W must be 32 x a power of 2");
    end

    logic          reg_wr, reg_rd;
    logic [AW-1:0] reg_waddr, reg_raddr;
    logic [31:0]   reg_wdata, reg_rdata;
    logic [3:0]    reg_wstrb;

    if (RD_LATENCY < 1 || RD_LATENCY > 2) begin : g_bad_latency
        $error("axil_ring_port: RD_LATENCY must be 1 or 2");
    end

    logic ar_valid, ar_ready;  // the read address channel as csr_axil sees it

    function automatic logic in_ram(input logic [AW-1:0] a);
        return 32'(a >> WORD_LSB) < 32'(WORDS);
    endfunction

    csr_axil #(.AW(AW)) axil_i (
        .clk(clk), .rst(rst),
        .s_axil_awaddr(s_axil_awaddr), .s_axil_awvalid(s_axil_awvalid),
        .s_axil_awready(s_axil_awready), .s_axil_wdata(s_axil_wdata),
        .s_axil_wstrb(s_axil_wstrb), .s_axil_wvalid(s_axil_wvalid),
        .s_axil_wready(s_axil_wready), .s_axil_bresp(s_axil_bresp),
        .s_axil_bvalid(s_axil_bvalid), .s_axil_bready(s_axil_bready),
        .s_axil_araddr(s_axil_araddr), .s_axil_arvalid(ar_valid),
        .s_axil_arready(ar_ready), .s_axil_rdata(s_axil_rdata),
        .s_axil_rresp(s_axil_rresp), .s_axil_rvalid(s_axil_rvalid),
        .s_axil_rready(s_axil_rready),
        .reg_wr(reg_wr), .reg_waddr(reg_waddr), .reg_wdata(reg_wdata), .reg_wstrb(reg_wstrb),
        .reg_werr(!in_ram(reg_waddr)), .reg_rd(reg_rd), .reg_raddr(reg_raddr),
        .reg_rdata(reg_rdata), .reg_rerr(!in_ram(reg_raddr))
    );

    // ------------------------------------------------------------------ reads
    if (RD_LATENCY == 2) begin : g_rd_wait
        logic waited;  // the RAM has the address; the handshake follows now
        assign ram_rd_en      = s_axil_arvalid && ar_ready && !waited;
        assign ar_valid       = s_axil_arvalid && waited;
        assign s_axil_arready = ar_ready && waited;
        always_ff @(posedge clk) begin
            waited <= ram_rd_en;
            if (rst) waited <= 1'b0;
        end
    end else begin : g_rd_now
        assign ram_rd_en      = s_axil_arvalid && ar_ready;
        assign ar_valid       = s_axil_arvalid;
        assign s_axil_arready = ar_ready;
    end
    assign ram_rd_addr = RW'(s_axil_araddr >> WORD_LSB);
    if (LANES > 1) begin : g_rd_lanes
        assign reg_rdata = ram_rd_data[32 * reg_raddr[LANE_LSB +: LW] +: 32];
    end else begin : g_rd_one
        assign reg_rdata = ram_rd_data;
    end

    // ------------------------------------------------------------------ writes
    wire [31:0] wmask = {{8{reg_wstrb[3]}}, {8{reg_wstrb[2]}}, {8{reg_wstrb[1]}}, {8{reg_wstrb[0]}}};
    wire        write = reg_wr && in_ram(reg_waddr);

    assign ram_wr_addr = RW'(reg_waddr >> WORD_LSB);

    if (LANES > 1) begin : g_wr_lanes
        logic [LANES-2:0][31:0] held;
        wire  [LW-1:0]          lane = reg_waddr[LANE_LSB +: LW];

        assign ram_wr_en   = write && lane == LW'(LANES - 1);
        assign ram_wr_data = {reg_wdata, held};

        always_ff @(posedge clk) begin
            if (write && lane != LW'(LANES - 1)) begin
                held[lane] <= (held[lane] & ~wmask) | (reg_wdata & wmask);
            end
        end
    end else begin : g_wr_one
        assign ram_wr_en   = write;
        assign ram_wr_data = reg_wdata;
    end

    wire unused_ok = &{1'b0, reg_rd, s_axil_araddr[LANE_LSB-1:0], 1'b0};

endmodule

`default_nettype wire
