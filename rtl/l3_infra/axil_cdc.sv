// AXI4-Lite bridge across two unrelated clocks: a master on src_clk reaches a slave on dst_clk.
//
// One transaction crosses at a time, so a read and a write are never in flight together and they
// reach the slave in the order they were taken; with both waiting, they alternate (a write first
// after reset). AW and W are accepted independently. The next transaction starts only after the
// response handshake, so s_axil_rdata and the responses come straight from the crossing's result
// register. Addresses, data, strobes and response codes pass through unchanged.
//
// dst_hold lets the slave say "busy, wait": no valid on m_axil rises in a cycle where it is high,
// and a transaction already issued completes normally. It reaches the m_axil valids
// combinationally, so it must not depend on them in the same cycle.
//
// Clock guard: dst_clk may stop (a transceiver clock), and no src-side access may wait for it. A
// divide-by-4 bit in dst_clk is synchronised into src_clk, and dst_clk counts as dead once that
// bit has not changed for DEAD_CYCLES src cycles (and from power-up until its first change). This
// holds for a dst_clk faster than src_clk / (DEAD_CYCLES / 2) and slower than 2 src_clk. src_rst
// does not touch the detector, which only measures.
//   - While dst_clk is dead, a transaction not yet sent is answered SLVERR (rdata 0) and never
//     reaches the slave.
//   - If dst_clk dies with a transaction across, that one is answered SLVERR too and the crossing
//     is abandoned. It stays in the toggle handshake, so it still reaches the slave if dst_clk
//     returns: a write answered SLVERR this way may or may not have taken effect, possibly later.
//   - Until the abandoned crossing's answer is back, everything is refused, with dst_clk running
//     again or not. The answer is dropped. No reset is needed to recover, as long as neither side
//     lost its state.
// While src_rst is high nothing is accepted: AW/W/AR ready are low.
// Parameters : AW (address bits), DEAD_CYCLES (src cycles without a change before dst_clk is dead)
// Latency    : request: m_axil valid 3 to 4 dst_clk edges after the edge that sends it, which is
//              one src_clk cycle after the later of the AW and W handshakes (or after AR) when the
//              bridge is idle. Response: B/R valid 4 to 5 src_clk edges after the edge that takes
//              the m_axil response. Refusal: B/R valid 2 src_clk edges after the edge that makes
//              that handshake; for a transaction sent as dst_clk stops, at most DEAD_CYCLES + 4
//              src_clk edges after the stop
// Back-press.: AW/W ready are low from their handshake until the write's response is valid, AR
//              ready likewise for reads; all three are low during src_rst
// Resources  : cdc_cmd of AW + 37 and 34 bits, about 3 AW + 100 more flip-flops
// Constraints: those of cdc_cmd (the clocks asynchronous); the two resets come together

`default_nettype none

module axil_cdc #(
    parameter int unsigned AW          = 20,
    parameter int unsigned DEAD_CYCLES = 64
) (
    input  wire           src_clk,
    input  wire           src_rst,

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

    input  wire           dst_clk,
    input  wire           dst_rst,
    input  wire           dst_hold,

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

    localparam int unsigned W  = 1 + AW + 32 + 4;  // write flag, address, data, strobes
    localparam int unsigned RW = 32 + 2;           // read data, response
    localparam int unsigned CW = $clog2(DEAD_CYCLES + 1);
    localparam logic [1:0]  SLVERR = 2'b10;

    // ------------------------------------------------------------------ dst_clk liveness
    // Two bits, not one toggle: each level lasts two dst cycles, so a dst_clk somewhat faster than
    // src_clk cannot flip it back between two samples and look stopped.
    logic [1:0]    beat = '0;
    logic          beat_sync, beat_seen = 1'b0, dst_alive;
    logic [CW-1:0] quiet = CW'(DEAD_CYCLES);  // src cycles since the last change, saturating

    always_ff @(posedge dst_clk) beat <= beat + 2'd1;

    bsp_sync_bit beat_sync_i (.clk(src_clk), .d(beat[1]), .q(beat_sync));

    assign dst_alive = quiet != CW'(DEAD_CYCLES);

    always_ff @(posedge src_clk) begin
        beat_seen <= beat_sync;
        if (beat_sync != beat_seen) quiet <= '0;
        else if (dst_alive)         quiet <= quiet + CW'(1);
    end

    // ------------------------------------------------------------------ source
    logic          aw_held, w_held, ar_held;
    logic [AW-1:0] waddr, raddr;
    logic [31:0]   wdata;
    logic [3:0]    wstrb;
    logic          active;     // a transaction is across and its crossing not yet back
    logic          abandoned;  // that transaction was refused: drop its answer
    logic          writing;    // the kind of the last one sent or refused
    logic          refused;    // the response on B or R is the bridge's own
    logic          pick_write, pending, idle, go, done, busy;
    logic          complete, abandon, refuse, respond, respond_write;
    logic [W-1:0]  cmd_q;
    logic [RW-1:0] result;
    logic [31:0]   lost;

    assign s_axil_awready = !aw_held && !src_rst;
    assign s_axil_wready  = !w_held && !src_rst;
    assign s_axil_arready = !ar_held && !src_rst;

    assign pick_write = aw_held && w_held && (!ar_held || !writing);
    assign pending  = (aw_held && w_held) || ar_held;
    assign idle     = !s_axil_bvalid && !s_axil_rvalid;
    assign go       = dst_alive && !active && idle && pending;
    assign done     = active && !busy;
    assign complete = done && !abandoned;
    assign abandon  = active && busy && !abandoned && !dst_alive;
    assign refuse   = idle && pending && (abandoned || (!active && !dst_alive));

    // At most one of the three answers in a cycle.
    assign respond       = complete || abandon || refuse;
    assign respond_write = refuse ? pick_write : writing;

    assign s_axil_rdata = refused ? '0 : result[RW-1:2];
    assign s_axil_rresp = refused ? SLVERR : result[1:0];
    assign s_axil_bresp = refused ? SLVERR : result[1:0];

    always_ff @(posedge src_clk) begin
        if (s_axil_awvalid && s_axil_awready) begin
            aw_held <= 1'b1;
            waddr   <= s_axil_awaddr;
        end
        if (s_axil_wvalid && s_axil_wready) begin
            w_held <= 1'b1;
            wdata  <= s_axil_wdata;
            wstrb  <= s_axil_wstrb;
        end
        if (s_axil_arvalid && s_axil_arready) begin
            ar_held <= 1'b1;
            raddr   <= s_axil_araddr;
        end
        if (go) begin
            active  <= 1'b1;
            writing <= pick_write;
            // The crossing samples this while busy. The held fields cannot serve: after a refusal
            // they take the next transaction while the abandoned one is still crossing. A read
            // carries no write fields.
            cmd_q   <= {pick_write, pick_write ? {waddr, wdata, wstrb} : {raddr, 36'd0}};
        end
        if (refuse) writing <= pick_write;
        if (abandon) abandoned <= 1'b1;
        if (done) begin
            active    <= 1'b0;
            abandoned <= 1'b0;
        end
        if (s_axil_bready) s_axil_bvalid <= 1'b0;
        if (s_axil_rready) s_axil_rvalid <= 1'b0;
        if (respond) begin
            refused <= !complete;
            if (respond_write) begin
                aw_held       <= 1'b0;
                w_held        <= 1'b0;
                s_axil_bvalid <= 1'b1;
            end else begin
                ar_held       <= 1'b0;
                s_axil_rvalid <= 1'b1;
            end
        end
        if (src_rst) begin
            aw_held       <= 1'b0;
            w_held        <= 1'b0;
            ar_held       <= 1'b0;
            active        <= 1'b0;
            abandoned     <= 1'b0;
            writing       <= 1'b0;
            s_axil_bvalid <= 1'b0;
            s_axil_rvalid <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ crossing
    logic          cmd_valid, cmd_write;
    logic [W-1:0]  cmd;

    cdc_cmd #(.W(W), .RW(RW)) cdc_i (
        .src_clk, .src_rst,
        .src_go(go),
        .src_cmd(cmd_q),
        .src_busy(busy), .src_result(result), .src_lost(lost),
        .dst_clk, .dst_rst,
        .dst_valid(cmd_valid), .dst_cmd(cmd),
        .dst_done(m_axil_bvalid || m_axil_rvalid),
        .dst_result({m_axil_rdata, cmd_write ? m_axil_bresp : m_axil_rresp})
    );

    // ------------------------------------------------------------------ destination
    logic waiting;                    // a command has arrived and dst_hold keeps it back
    logic start;                      // the cycle it is issued
    logic aw_open, w_open, ar_open;   // issued and not yet accepted

    assign cmd_write = cmd[W-1];
    assign {m_axil_awaddr, m_axil_wdata, m_axil_wstrb} = cmd[W-2:0];
    assign m_axil_araddr = m_axil_awaddr;

    assign start          = (cmd_valid || waiting) && !dst_hold;
    assign m_axil_awvalid = aw_open || (start && cmd_write);
    assign m_axil_wvalid  = w_open || (start && cmd_write);
    assign m_axil_arvalid = ar_open || (start && !cmd_write);
    // Only one transaction is ever outstanding, so its response can always be taken.
    assign m_axil_bready  = 1'b1;
    assign m_axil_rready  = 1'b1;

    always_ff @(posedge dst_clk) begin
        waiting <= (cmd_valid || waiting) && dst_hold;
        aw_open <= m_axil_awvalid && !m_axil_awready;
        w_open  <= m_axil_wvalid && !m_axil_wready;
        ar_open <= m_axil_arvalid && !m_axil_arready;
        if (dst_rst) begin
            waiting <= 1'b0;
            aw_open <= 1'b0;
            w_open  <= 1'b0;
            ar_open <= 1'b0;
        end
    end

    // go is only raised while the crossing is idle, so no command is ever dropped.
    wire unused_ok = &{1'b0, lost, 1'b0};

endmodule

`default_nettype wire
