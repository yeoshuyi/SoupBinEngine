// Sits between an AXI4-Lite master and a slave that can be reset on its own (slv_rst) while the
// master is not, so that no access is left without an answer. The master has one access at a time,
// as axil_cdc's m_axil side does.
//
// While slv_rst is low the channels pass through. While it is high the slave sees no valid and the
// master's readies are low, so nothing goes into a slave that is resetting. An access the slave
// has taken and not answered by then is cut: it is answered here with SLVERR (rdata 0), once, and
// may or may not have taken effect. A write cut with only one of AW and W taken still takes the
// other from the master, without passing it on, before its B, so the master has no valid left
// open for its next access. A response the master has been shown is held unchanged until taken,
// across a reset too. The slave's responses are always taken at once; one that no access is
// waiting for is dropped.
// The slave must drop its own answer when slv_rst is raised (csr_axil does): one it shows after
// its reset, with no access in hand, is dropped here, but one could not be told from the next.
// Parameters : AW (address bits)
// Latency    : 0 cycles through, requests and responses. A cut access: B/R valid 1 cycle after the
//              first cycle of slv_rst, or for half a write 1 cycle after the later of that cycle
//              and the other half's handshake
// Back-press.: AW/W/AR ready follow the slave's, low during slv_rst and while a cut access waits
//              for its answer to be taken, but for the missing half of a cut write
// Resources  : 39 flip-flops; the response hold falls away if the master's readies are tied high

`default_nettype none

module axil_reset_answer #(
    parameter int unsigned AW = 20
) (
    input  wire           clk,
    input  wire           rst,      // with the master's reset
    input  wire           slv_rst,  // the slave's reset

    // from the master
    input  wire  [AW-1:0] s_axil_awaddr,
    input  wire           s_axil_awvalid,
    output logic          s_axil_awready,
    input  wire  [31:0]   s_axil_wdata,
    input  wire  [3:0]    s_axil_wstrb,
    input  wire           s_axil_wvalid,
    output logic          s_axil_wready,
    output logic [1:0]    s_axil_bresp,
    output logic          s_axil_bvalid,
    input  wire           s_axil_bready,
    input  wire  [AW-1:0] s_axil_araddr,
    input  wire           s_axil_arvalid,
    output logic          s_axil_arready,
    output logic [31:0]   s_axil_rdata,
    output logic [1:0]    s_axil_rresp,
    output logic          s_axil_rvalid,
    input  wire           s_axil_rready,

    // to the slave
    output logic [AW-1:0] m_axil_awaddr,
    output logic          m_axil_awvalid,
    input  wire           m_axil_awready,
    output logic [31:0]   m_axil_wdata,
    output logic [3:0]    m_axil_wstrb,
    output logic          m_axil_wvalid,
    input  wire           m_axil_wready,
    input  wire  [1:0]    m_axil_bresp,
    input  wire           m_axil_bvalid,
    output logic          m_axil_bready,
    output logic [AW-1:0] m_axil_araddr,
    output logic          m_axil_arvalid,
    input  wire           m_axil_arready,
    input  wire  [31:0]   m_axil_rdata,
    input  wire  [1:0]    m_axil_rresp,
    input  wire           m_axil_rvalid,
    output logic          m_axil_rready
);

    localparam logic [1:0] SLVERR = 2'b10;

    logic        aw_taken = 1'b0, w_taken = 1'b0, ar_taken = 1'b0;  // of the access in hand
    logic        cut = 1'b0;   // a reset took it from the slave: the answer is SLVERR
    logic        held = 1'b0;  // the slave's response was offered and not taken
    logic [1:0]  held_resp;
    logic [31:0] held_rdata;

    wire closed = slv_rst || cut;  // nothing goes to the slave
    wire whole_write = aw_taken && w_taken;
    wire answered = (s_axil_bvalid && s_axil_bready) || (s_axil_rvalid && s_axil_rready);

    assign m_axil_awaddr  = s_axil_awaddr;
    assign m_axil_awvalid = s_axil_awvalid && !closed;
    assign m_axil_wdata   = s_axil_wdata;
    assign m_axil_wstrb   = s_axil_wstrb;
    assign m_axil_wvalid  = s_axil_wvalid && !closed;
    assign m_axil_araddr  = s_axil_araddr;
    assign m_axil_arvalid = s_axil_arvalid && !closed;
    assign m_axil_bready  = 1'b1;
    assign m_axil_rready  = 1'b1;

    assign s_axil_awready = closed ? w_taken && !aw_taken : m_axil_awready;
    assign s_axil_wready  = closed ? aw_taken && !w_taken : m_axil_wready;
    assign s_axil_arready = !closed && m_axil_arready;

    assign s_axil_bvalid = whole_write && (cut || held || (!slv_rst && m_axil_bvalid));
    assign s_axil_bresp  = cut ? SLVERR : held ? held_resp : m_axil_bresp;
    assign s_axil_rvalid = ar_taken && (cut || held || (!slv_rst && m_axil_rvalid));
    assign s_axil_rresp  = cut ? SLVERR : held ? held_resp : m_axil_rresp;
    assign s_axil_rdata  = cut ? '0 : held ? held_rdata : m_axil_rdata;

    always_ff @(posedge clk) begin
        if (s_axil_awvalid && s_axil_awready) aw_taken <= 1'b1;
        if (s_axil_wvalid && s_axil_wready)   w_taken  <= 1'b1;
        if (s_axil_arvalid && s_axil_arready) ar_taken <= 1'b1;

        if (slv_rst && (aw_taken || w_taken || ar_taken) && !held) cut <= 1'b1;

        if ((s_axil_bvalid || s_axil_rvalid) && !held && !cut) begin
            held       <= 1'b1;
            held_resp  <= ar_taken ? m_axil_rresp : m_axil_bresp;
            held_rdata <= m_axil_rdata;
        end

        if (answered || rst) begin
            aw_taken <= 1'b0;
            w_taken  <= 1'b0;
            ar_taken <= 1'b0;
            cut      <= 1'b0;
            held     <= 1'b0;
        end
    end

endmodule

`default_nettype wire
