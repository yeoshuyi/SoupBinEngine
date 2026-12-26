// AXI4-Lite slave that stands in for an address window that is not built: every read answers
// DECERR with rdata 0, every write answers DECERR and goes nowhere, so a master gets an error
// instead of hanging.
//
// One transaction at a time. A write is taken once AW and W are both valid; with a read and a
// write waiting, they alternate (a write first after reset).
// Parameters : AW (address bits; the address is ignored)
// Latency    : ready in the cycle valid is seen when idle, B or R valid the cycle after
// Back-press.: AW/W/AR ready are low while a response is waiting for its ready
// Resources  : 3 flip-flops

`default_nettype none

module axil_null #(
    parameter int unsigned AW = 20
) (
    input  wire           clk,
    input  wire           rst,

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
    input  wire           s_axil_rready
);

    localparam logic [1:0] DECERR = 2'b11;

    logic idle, last_write, take_write, take_read;

    assign idle       = !s_axil_bvalid && !s_axil_rvalid;
    assign take_write = idle && s_axil_awvalid && s_axil_wvalid
                        && (!s_axil_arvalid || !last_write);
    assign take_read  = idle && s_axil_arvalid && !take_write;

    assign s_axil_awready = take_write;
    assign s_axil_wready  = take_write;
    assign s_axil_arready = take_read;
    assign s_axil_bresp   = DECERR;
    assign s_axil_rresp   = DECERR;
    assign s_axil_rdata   = '0;

    always_ff @(posedge clk) begin
        if (s_axil_bready) s_axil_bvalid <= 1'b0;
        if (s_axil_rready) s_axil_rvalid <= 1'b0;
        if (take_write) begin
            s_axil_bvalid <= 1'b1;
            last_write    <= 1'b1;
        end
        if (take_read) begin
            s_axil_rvalid <= 1'b1;
            last_write    <= 1'b0;
        end
        if (rst) begin
            s_axil_bvalid <= 1'b0;
            s_axil_rvalid <= 1'b0;
            last_write    <= 1'b0;
        end
    end

    wire unused_ok = &{1'b0, s_axil_awaddr, s_axil_wdata, s_axil_wstrb, s_axil_araddr, 1'b0};

endmodule

`default_nettype wire
