// A port's traffic counters: frames, bytes and bad frames, each way.
//
// Receive counts the stream after the FCS is stripped (eth_rx_strip_fcs): bytes exclude the FCS,
// and rx_fcs_errors counts the frames that end with tuser (a bad FCS, or cut short). Transmit
// counts the stream into the MAC: tx_fcs_errors counts the frames sent with tuser on their last
// beat, which the MAC ends with a bad FCS (a poisoned frame) or an error block (a cut frame:
// tx_aborted, then beats that the MAC drops up to the frame's last, which tx_bytes skips). Every
// frame is in its direction's frame count, the bad ones included. The counters wrap. rst clears
// them; frame_rst (a reset of the MAC alone) only abandons a cut frame in progress.
// Parameters : none
// Latency    : a beat is counted 1 cycle after it passes
// Back-press.: none (taps only)
// Resources  : about 260 flip-flops

`default_nettype none

module port_stats (
    input  wire         clk,
    input  wire         rst,
    input  wire         frame_rst,

    input  wire  [7:0]  rx_tkeep,
    input  wire         rx_tvalid,
    input  wire         rx_tlast,
    input  wire         rx_tuser,

    input  wire  [7:0]  tx_tkeep,
    input  wire         tx_tvalid,
    input  wire         tx_tready,
    input  wire         tx_tlast,
    input  wire         tx_tuser,
    input  wire         tx_aborted,

    output logic [31:0] rx_frames,
    output logic [63:0] rx_bytes,
    output logic [31:0] rx_fcs_errors,
    output logic [31:0] tx_frames,
    output logic [63:0] tx_bytes,
    output logic [31:0] tx_fcs_errors
);

    function automatic logic [3:0] lanes(input logic [7:0] keep);
        logic [3:0] n = '0;
        for (int i = 0; i < 8; i++) n += 4'(keep[i]);
        return n;
    endfunction

    wire  tx_beat = tx_tvalid && tx_tready;
    logic tx_dropping;  // the MAC has cut the frame and drops its beats up to the last

    always_ff @(posedge clk) begin
        if (rx_tvalid) begin
            rx_bytes <= rx_bytes + 64'(lanes(rx_tkeep));
            if (rx_tlast) rx_frames <= rx_frames + 1'b1;
            if (rx_tlast && rx_tuser) rx_fcs_errors <= rx_fcs_errors + 1'b1;
        end
        if (tx_aborted) tx_dropping <= 1'b1;
        if (tx_beat) begin
            if (!tx_dropping && !tx_aborted) tx_bytes <= tx_bytes + 64'(lanes(tx_tkeep));
            if (tx_tlast) tx_dropping <= 1'b0;
            if (tx_tlast) tx_frames <= tx_frames + 1'b1;
            if (tx_tlast && tx_tuser) tx_fcs_errors <= tx_fcs_errors + 1'b1;
        end
        if (rst || frame_rst) tx_dropping <= 1'b0;
        if (rst) begin
            rx_frames     <= '0;
            rx_bytes      <= '0;
            rx_fcs_errors <= '0;
            tx_frames     <= '0;
            tx_bytes      <= '0;
            tx_fcs_errors <= '0;
        end
    end

endmodule

`default_nettype wire
