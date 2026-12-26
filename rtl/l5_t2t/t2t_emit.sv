// Streams one order frame to the order port's hot input: the flow's header row, then the template
// slot, cut to the frame's length.
//
// Beats 0 to 5 are head (t2t_hdr_regs, frame bytes 0 to 47); beat 6 + k is template beat k of the
// slot, so frame byte 48 + n is template byte n. tkeep of the last beat follows from go_len, the
// frame's length without FCS, which must be 49 to 240 (48 header bytes and up to 192 of
// template); the frame's source checks that before go.
// go starts a frame only when none is running (busy was low the cycle before); a go during a
// frame, its last-beat cycle included, is dropped (the fire logic's BUSY gate keeps it from
// happening, and its go is registered, so it may gate on idle without a loop). go_flow, go_slot and go_len are latched with it, so sel and the
// header row stay the ones the fire chose. busy is high from the go cycle until the cycle the
// last beat is taken, and idle is its inverse, for the tables' swap_ok: no swap falls inside a
// frame, go's cycle included.
// The template is read from the live bank ahead of the stream, into a two-beat skid. The hot port
// has priority in t2t_tables (a host read of the live bank waits for a cycle without tpl_rd_en),
// so no read is refused or delayed, and tvalid stays high for the whole frame, as line_mux
// requires. tpl_rd_en does not depend on hot_tx_tready.
// The frame asks to be stamped (stamp and ctr high), starts without an early start (tstart low)
// and is never poisoned here (tuser low).
// Parameters : F (flows, up to 16), SLOTS (template slots, up to 64, a power of two)
// Latency    : beat 0 is valid 1 cycle after go; then one beat a cycle while hot_tx_tready is high
// Back-press.: hot_tx_tready; go has none (see busy)
// Resources  : about 160 flip-flops and 260 LUTs (a 64-bit 8 to 1 beat mux)

`default_nettype none

module t2t_emit #(
    parameter int unsigned F     = 16,
    parameter int unsigned SLOTS = 64,
    localparam int unsigned FW  = F > 1 ? $clog2(F) : 1,
    localparam int unsigned SW  = $clog2(SLOTS),
    localparam int unsigned TAW = $clog2(32 * SLOTS)
) (
    input  wire                 clk,
    input  wire                 rst,

    // from the fire logic
    input  wire                 go,
    input  wire  [FW-1:0]       go_flow,
    input  wire  [SW-1:0]       go_slot,
    input  wire  [7:0]          go_len,
    output logic                busy,
    output logic                idle,

    // the header row (t2t_hdr_regs)
    output logic [FW-1:0]       sel,
    input  wire  [5:0][63:0]    head,

    // the template read port (t2t_tables)
    output logic                tpl_rd_en,
    output logic [TAW-1:0]      tpl_rd_addr,  // {slot, beat}
    input  wire  [63:0]         tpl_rd_data,  // 1 cycle after tpl_rd_en

    // the order port's hot input (nic_port)
    output logic [63:0]         hot_tx_tdata,
    output logic [7:0]          hot_tx_tkeep,
    output logic                hot_tx_tvalid,
    input  wire                 hot_tx_tready,
    output logic                hot_tx_tlast,
    output logic                hot_tx_tuser,
    output logic                hot_tx_tstart,
    output logic [3:0]          hot_tx_flow,
    output logic                hot_tx_ctr,
    output logic                hot_tx_stamp
);

    localparam logic [4:0] HEADER_BEATS = 5'd6;

    logic          running;
    logic [FW-1:0] flow;
    logic [SW-1:0] slot;
    logic [7:0]    len;
    logic [4:0]    beat;
    logic [4:0]    rd_beat;   // the next template beat to read
    logic          rd_valid;  // tpl_rd_data holds a beat
    logic [1:0]    held;      // beats in the skid
    logic [63:0]   skid [2];

    wire       start     = go && !running;
    wire [7:0] last_byte = len - 8'd1;
    wire [4:0] last_beat = last_byte[7:3];
    wire       in_head   = beat < HEADER_BEATS;
    wire       take      = running && hot_tx_tready;
    wire       tpl_take  = take && !in_head;
    wire       unskid    = tpl_take && held != 2'd0;
    // a read beat goes to the skid unless the stream takes it straight from the RAM
    wire       push      = rd_valid && !(tpl_take && held == 2'd0);
    wire       push_at   = held[0] ^ unskid;  // held - unskid, which is 0 or 1 on a push

    assign tpl_rd_en   = running && 2'(rd_valid) + held < 2'd2
                         && rd_beat + HEADER_BEATS <= last_beat;
    assign tpl_rd_addr = {slot, rd_beat};

    always_ff @(posedge clk) begin
        rd_valid <= tpl_rd_en;
        if (tpl_rd_en) rd_beat <= rd_beat + 5'd1;
        if (unskid) skid[0] <= skid[1];
        if (push) skid[push_at] <= tpl_rd_data;
        held <= held + 2'(push) - 2'(unskid);
        if (take) begin
            beat <= beat + 5'd1;
            if (hot_tx_tlast) running <= 1'b0;
        end
        if (start) begin
            running <= 1'b1;
            flow    <= go_flow;
            slot    <= go_slot;
            len     <= go_len;
            beat    <= '0;
            rd_beat <= '0;
        end
        if (start || rst) held <= '0;
        if (rst) begin
            running  <= 1'b0;
            rd_valid <= 1'b0;
        end
    end

    assign busy = running || go;
    assign idle = !busy;
    assign sel  = flow;

    assign hot_tx_tdata  = in_head ? head[beat[2:0]] : held != 2'd0 ? skid[0] : tpl_rd_data;
    assign hot_tx_tlast  = beat == last_beat;
    assign hot_tx_tkeep  = hot_tx_tlast ? 8'hFF >> (3'd7 - last_byte[2:0]) : 8'hFF;
    assign hot_tx_tvalid = running;
    assign hot_tx_tuser  = 1'b0;
    assign hot_tx_tstart = 1'b0;
    assign hot_tx_flow   = 4'(flow);
    assign hot_tx_ctr    = 1'b1;
    assign hot_tx_stamp  = 1'b1;

endmodule

`default_nettype wire
