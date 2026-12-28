// Watches the order port's receive stream for the end of a card-owned session: a TCP segment from
// the exchange with RST or FIN, or carrying a SoupBinTCP End of Session (`Z`). It disarms the
// flow's entries, so an order never goes out on a session that is over. The feed shares the port,
// so most frames are not TCP and pass by.
//
// A frame is a segment of flow i when it is IPv4 (EtherType 0x0800) and TCP, at least 54 bytes,
// and its destination address and port and source address and port are flow i's local and remote
// ones; the lowest owned flow that matches is the one. The fields are read at the offsets of an
// IPv4 header without options and with no VLAN tag, as the card model reads them; the exchange
// sends neither. The SoupBinTCP packets are walked from the segment's payload (after the TCP
// options: the data offset, taken as at least 5 words) to the end the IPv4 total length gives, or
// the frame's end if that comes first. Each packet is a 2-byte length and a type byte; a packet
// counts when its type byte is there. The walk handles up to four packet starts per beat, the most
// an 8-byte beat can hold, so it keeps up with the line. The input comes after the FCS strip
// (eth_rx_strip_fcs), so no FCS byte is walked as data. The FCS verdict is not waited for: a
// damaged frame that looks like a session end disarms too, which is the safe way to be wrong.
//
// The input is registered first. Each lane decodes its length and next offset in parallel.
// Only the bits marking packet starts propagate along the walk. A packet that ends past the
// window leaves a count of whole beats to skip.
// Parameters : N (flows, 1..16)
// Latency    : end_valid 3 cycles after the frame's last beat
// Back-press.: none (the receive stream has none)
// Resources  : 549 LUTs, 527 flip-flops (N = 4, default OOC flow)
// Timing     : +2.262 ns WNS at 161.13 MHz on the XCKU3P (N = 4, default OOC flow)

`default_nettype none

module flow_watch
    import flow_pkg::*;
#(
    parameter int unsigned N = 4,
    localparam int unsigned FW = N > 1 ? $clog2(N) : 1
) (
    input  wire                 clk,
    input  wire                 rst,

    input  wire  [63:0]         s_axis_tdata,
    input  wire  [7:0]          s_axis_tkeep,
    input  wire                 s_axis_tvalid,
    input  wire                 s_axis_tlast,
    input  wire  [63:0]         s_axis_ts,     // the frame's start cycle, with its first beat

    input  var flow_key_t [N-1:0] keys,
    input  wire  [N-1:0]        owned,         // enabled and owned by the card

    output logic                end_valid,
    output logic [FW-1:0]       end_flow,
    output logic [63:0]         end_ts
);

    localparam logic [7:0] END_OF_SESSION = 8'h5A;  // "Z"

    if (N < 1 || N > 16) begin : g_bad
        $error("flow_watch: N must be 1..16");
    end

    function automatic logic [7:0] lane(input logic [63:0] d, input int unsigned i);
        return d[8*i +: 8];
    endfunction

    // ------------------------------------------------------------------ the registered beat
    logic [63:0] d_data, d_ts;
    logic [3:0]  d_n;  // the beat's bytes, counted before the register: the walk needs it early
    logic        d_valid, d_last;
    logic [3:0]  in_n;
    always_comb begin
        in_n = 4'd0;
        for (int i = 0; i < 8; i++) begin
            in_n = in_n + 4'(s_axis_tkeep[i]);
        end
    end
    always_ff @(posedge clk) begin
        d_valid <= s_axis_tvalid;
        d_data  <= s_axis_tdata;
        d_n     <= in_n;
        d_last  <= s_axis_tlast;
        d_ts    <= s_axis_ts;
        if (rst) begin
            d_valid <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ header fields
    logic [12:0] k;  // beat number in the frame
    logic        in_frame;
    logic [15:0] ethertype, ip_len, src_port, dst_port;
    logic [7:0]  proto, flags;
    logic [31:0] src_ip, dst_ip;
    logic [63:0] sof;

    wire        first    = d_valid && !in_frame;
    wire [12:0] kc       = first ? 13'd0 : k;  // this beat's number
    wire [3:0]  doff_now = d_data[55:52];       // byte 46, in beat 5

    always_ff @(posedge clk) begin
        if (d_valid) begin
            in_frame <= !d_last;
            k        <= d_last ? 13'd0 : (kc == '1 ? kc : kc + 13'd1);
            if (first) begin
                sof <= d_ts;
            end
            case (kc)
                13'd1: ethertype <= {lane(d_data, 4), lane(d_data, 5)};
                13'd2: begin
                    ip_len <= {lane(d_data, 0), lane(d_data, 1)};
                    proto  <= lane(d_data, 7);
                end
                13'd3: begin
                    src_ip        <= {lane(d_data, 2), lane(d_data, 3),
                                      lane(d_data, 4), lane(d_data, 5)};
                    dst_ip[31:16] <= {lane(d_data, 6), lane(d_data, 7)};
                end
                13'd4: begin
                    dst_ip[15:0] <= {lane(d_data, 0), lane(d_data, 1)};
                    src_port     <= {lane(d_data, 2), lane(d_data, 3)};
                    dst_port     <= {lane(d_data, 4), lane(d_data, 5)};
                end
                13'd5: flags <= lane(d_data, 7);
                default: ;
            endcase
        end
        if (rst) begin
            in_frame <= 1'b0;
            k        <= '0;
        end
    end

    // The flow, from the fields of beats 1 to 4, in beat 5.
    logic          hit;
    logic [FW-1:0] hit_flow;
    always_ff @(posedge clk) begin
        if (d_valid && kc == 13'd5) begin
            hit      <= 1'b0;
            hit_flow <= '0;
            for (int i = N - 1; i >= 0; i--) begin
                if (owned[i] && keys[i] == {dst_ip, src_ip, dst_port, src_port}) begin
                    hit      <= 1'b1;
                    hit_flow <= FW'(i);
                end
            end
        end
    end

    // ------------------------------------------------------------------ the SoupBinTCP walk
    // Each valid beat k >= 1 walks the packet starts in beat k-1 (the window base .. base+7),
    // with the bytes of both beats in view: a start's length and type bytes reach at most two
    // bytes into beat k. The cycle after the last beat (flush) walks the last beat's starts alone.
    logic [63:0] prev;
    logic [3:0]  prev_n;     // bytes in prev
    logic        flush;      // the cycle after a last beat
    logic [12:0] k_last;
    logic        walk_on;    // the next start is set (from beat 5 on)
    // The next start, from the next window walked: off bytes into it when near, else beats
    // whole beats on and then off bytes (8 beats + off from that window's base).
    logic        near;
    logic [2:0]  off;
    logic [13:0] beats;
    logic        z_seen;

    wire        mid  = d_valid && !first && !flush;  // walking with beat k in view
    wire        walk = walk_on && (mid || flush);

    wire [3:0] n_cur = d_n;
    // The last byte there is and the IPv4 end, relative to base (capped where it cannot matter).
    // ip_len is in place from beat 3, long before the first window walked.
    wire [4:0]  rel_last = mid ? 5'd7 + 5'(n_cur) : 5'(prev_n) - 5'd1;
    // rel_end is registered a beat ahead: the window walked next is the beat now in d (base 8 kc).
    wire [17:0] ip_end    = 18'd14 + 18'(ip_len);
    wire [17:0] next_base = {2'b00, kc, 3'b000};
    logic [4:0] rel_end;
    always_ff @(posedge clk) begin
        if (d_valid) begin
            rel_end <= ip_end < next_base ? 5'd0
                     : ip_end - next_base > 18'd16 ? 5'd16 : 5'(ip_end - next_base);
        end
    end

    logic [7:0] win [16];
    always_comb begin
        for (int i = 0; i < 8; i++) begin
            win[i]     = lane(prev, i);
            win[i + 8] = mid ? lane(d_data, i) : 8'h00;
        end
    end

    // A start at idx is walked when it is in the window and its type byte (idx + 2) is there and
    // inside the IPv4 length: idx < cap, worked out beside the walk, not in it.
    wire [4:0] lim = rel_last + 5'd1 < rel_end ? rel_last + 5'd1 : rel_end;
    wire [4:0] cap = lim < 5'd2 ? 5'd0 : lim - 5'd2 > 5'd8 ? 5'd8 : lim - 5'd2;

    // Each length advances at least two bytes. A lane can therefore be reached from
    // at most three earlier starts in sequence, even with zero-length packets. The
    // starts only move forward, so the cap can be applied after finding them.
    logic [15:0] len [8];
    logic [16:0] skip [8];  // next start relative to the next window (low bits give its lane)
    logic [7:0]  starts;
    always_comb begin
        for (int i = 0; i < 8; i++) begin
            len[i] = {win[i], win[i+1]};
            skip[i] = 17'(len[i]) + 17'(i) - 17'd6;
            starts[i] = off == 3'(i);
            for (int j = 0; j + 2 <= i; j++) begin
                starts[i] |= starts[j] && len[j] == 16'(i - j - 2);
            end
        end
    end

    logic [2:0]  next_off;
    logic        far;
    logic [16:0] far_skip;
    logic        z_now;
    always_comb begin
        next_off = off;
        far      = 1'b0;
        far_skip = '0;
        z_now    = 1'b0;
        for (int i = 0; i < 8; i++) begin
            if (near && starts[i] && 5'(i) < cap) begin
                z_now |= win[i+2] == END_OF_SESSION;
                next_off = skip[i][2:0];
                // Only one visited packet can span eight or more bytes. Shorter
                // packets always leave the next start within one window.
                if (len[i] >= 16'd6) begin
                    far = 1'b1;
                    far_skip |= skip[i];
                end
            end
        end
    end

    wire eligible = hit && ethertype == 16'h0800 && proto == 8'd6
                 && (k_last > 13'd6 || k_last == 13'd6 && prev_n >= 4'd6);

    always_ff @(posedge clk) begin
        end_valid <= 1'b0;
        if (walk) begin
            if (!near) begin
                beats <= beats - 14'd1;
                near  <= beats == 14'd1;
            end else if (far) begin
                {beats, off} <= far_skip;
                near         <= far_skip[16:3] == 14'd0;
            end else begin
                off  <= next_off;
                near <= 1'b1;
            end
        end
        z_seen <= z_seen || walk && z_now;
        if (flush) begin
            end_valid <= eligible && (flags[2] || flags[0] || z_seen || z_now);  // eligible: walk_on
            end_flow  <= hit_flow;
            end_ts    <= sof;
        end
        flush <= d_valid && d_last;
        if (d_valid) begin
            prev   <= d_data;
            prev_n <= n_cur;
            if (d_last) begin
                k_last <= kc;
            end
            if (kc == 13'd5) begin  // the next window walked is beat 5 (base 40)
                walk_on      <= 1'b1;
                {beats, off} <= 17'd34 + 17'({doff_now < 4'd5 ? 4'd5 : doff_now, 2'b00}) - 17'd40;
                near         <= 1'b0;  // the first start is at 54 or later: past beat 5's window
            end
        end
        if (first) begin
            walk_on <= 1'b0;
            z_seen  <= 1'b0;
        end
        if (rst) begin
            end_valid <= 1'b0;
            flush     <= 1'b0;
            walk_on   <= 1'b0;
            z_seen    <= 1'b0;
        end
    end

    wire unused_ok = &{1'b0, flags[7:3], flags[1], 1'b0};

endmodule

`default_nettype wire
