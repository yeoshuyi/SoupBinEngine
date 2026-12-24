// One entry of the Order Book ID CAM: do the ID's bytes, as they arrive, equal this entry's key?
//
// The ID is 4 bytes, big-endian on the wire, and may straddle two blocks. Each cycle with
// in_valid brings some of its bytes in in_word, each at its place in the 32-bit ID (the first byte
// on the wire in bits 31:24), with in_mask[i] set for the byte in bits 8i+7:8i. in_first marks
// the cycle with the ID's first byte and starts the compare over; in_last marks the one with its
// last. Each byte is compared in the cycle it arrives, so in the in_last cycle only that cycle's
// bytes are left to compare, and match is a register. An ID that did not bring all four bytes
// between in_first and in_last does not match.
// Parameters : none
// Latency    : match 1 cycle after the in_last cycle
// Back-press.: none
// Resources  : 4 byte compares (about 12 LUTs), 6 flip-flops

`default_nettype none

module cam_entry (
    input  wire         clk,
    input  wire         rst,
    input  wire         in_valid,
    input  wire         in_first,
    input  wire         in_last,
    input  wire  [3:0]  in_mask,
    input  wire  [31:0] in_word,
    input  wire  [31:0] key,
    input  wire         key_valid,
    output logic        match
);

    logic       ok;    // every byte so far equalled the key's
    logic [3:0] seen;  // the key's bytes that have arrived

    logic [3:0] differs;
    for (genvar i = 0; i < 4; i++) begin : g_byte
        assign differs[i] = in_word[8*i +: 8] != key[8*i +: 8];
    end

    wire       ok_next   = (in_first || ok) && !(|(differs & in_mask));
    wire [3:0] seen_next = (in_first ? 4'b0 : seen) | in_mask;

    always_ff @(posedge clk) begin
        match <= 1'b0;
        if (in_valid) begin
            ok    <= ok_next;
            seen  <= seen_next;
            match <= in_last && ok_next && &seen_next && key_valid;
        end
        if (rst) begin
            match <= 1'b0;
            seen  <= '0;  // an ID cut by a reset never completes without a new in_first
        end
    end

endmodule

`default_nettype wire
