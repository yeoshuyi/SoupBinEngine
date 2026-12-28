// Reads the hot-path fields of every SGX Titan ITCH message in a MoldUDP64 packet: its type, and
// the Order Book ID, side, quantity, price, timestamp, second and printable flag where its type has
// them. The offset sets are generated from proto/sgx_titan_itch.yaml (sgx_titan_itch_pkg::TAP_*).
//
// msg_framer finds the messages after the MoldUDP64 header and msg_head gives each one's type byte
// in its beat; a cycle later it picks the offset set. Messages take three byte_tap_msg in turn, so a
// message's fields are still read while the next ones start. A tap is re-armed three messages later: with
// messages of at least 4 bytes, that type byte is 18 or more bytes on, at least 2 beats, and
// after the beat with the last tapped byte, so the record it holds is out by then. Three cycles
// after a frame's last beat every record of the frame is out; a message still waiting then (a
// frame cut short, with a field past its end) is dropped, and the next frame starts on tap 0. The
// next frame's messages come after its MoldUDP64 header, well after that.
// Frames are separated by at least one cycle without a beat, as the 802.3 gap and preamble (20
// bytes, two blocks or more) leave at the MAC's output: the taps take a field in the type byte's
// beat from the block they keep, and a new frame's beat in between would replace it.
// m_valid gives up to two messages a cycle, in stream order, slot 0 first (slot 1 only with slot
// 0). m_present says which taps the message has (TAP_<NAME> bits); a tap it lacks reads 0.
// m_state marks an Order Book State message that holds its Order Book ID: it disarms the entries
// armed on that book. lost pulses for a message dropped by msg_head (a third in one beat), dropped
// for one cut short (or re-armed early by messages under 4 bytes, which only malformed input has;
// the records left stay in order), and error is
// msg_framer's (a record past the payload). A frame's verdict is checked downstream: in a frame
// cut short, a field past its end reads the last beat's unkept lanes, and the bad verdict rejects
// the frame.
// Parameters : none (the layouts come from the package)
// Latency    : 1 cycle after the beat holding the message's last tapped byte, and at least 3 after
//              the beat holding its type byte. The 3 keeps the records in order: the last tapped
//              byte of a message comes no later than the next message's type byte. An Add Order's
//              price ends 33 bytes in, at least 4 beats after its type byte, so only short
//              messages wait for the 3.
// Back-press.: none; s_axis_tvalid may have gaps
// Resources  : msg_framer, msg_head, three byte_tap_msg of TAP_N fields (12,782 LUTs, 1,586 FFs)

`default_nettype none

module sgx_titan_itch_taps
    import sgx_titan_itch_pkg::*;
(
    input  wire                        clk,
    input  wire                        rst,

    input  wire  [63:0]                s_axis_tdata,
    input  wire  [7:0]                 s_axis_tkeep,
    input  wire                        s_axis_tvalid,
    input  wire                        s_axis_tlast,

    input  wire                        pay_valid,
    input  wire  [15:0]                pay_off,
    input  wire  [15:0]                pay_len,

    output logic [1:0]                 m_valid,
    output logic [1:0][7:0]            m_type,
    output logic [1:0][TAP_N-1:0]      m_present,
    output logic [1:0][31:0]           m_order_book_id,
    output logic [1:0][7:0]            m_side,
    output logic [1:0][63:0]           m_quantity,
    output logic [1:0][31:0]           m_price,
    output logic [1:0][31:0]           m_timestamp_ns,
    output logic [1:0][31:0]           m_second,
    output logic [1:0][7:0]            m_printable,
    output logic [1:0]                 m_state,
    output logic [1:0]                 m_missed,
    output logic                       lost,
    output logic                       dropped,
    output logic                       error
);

    localparam int unsigned SW = $clog2(TAP_SETS);

    // The output ports' widths are the taps' sizes in the YAML.
    if (TAP_WIDTHS[TAP_ORDER_BOOK_ID] != 4 || TAP_WIDTHS[TAP_SIDE] != 1
        || TAP_WIDTHS[TAP_QUANTITY] != 8 || TAP_WIDTHS[TAP_PRICE] != 4
        || TAP_WIDTHS[TAP_TIMESTAMP_NS] != 4 || TAP_WIDTHS[TAP_SECOND] != 4
        || TAP_WIDTHS[TAP_PRINTABLE] != 1) begin : g_bad_widths
        $error("sgx_titan_itch_taps: a tap's size no longer matches its port");
    end

    // ------------------------------------------------------------------ messages and type bytes
    logic [3:0]       rec_valid;
    logic [3:0][15:0] rec_start, rec_len;

    msg_framer #(
        .HDR_SKIP(moldudp64_pkg::DOWNSTREAM_HEADER_LEN),
        .LEN_W(moldudp64_pkg::MESSAGE_BLOCK_MESSAGE_LENGTH_SIZE)
    ) u_framer (
        .clk, .rst, .s_axis_tdata, .s_axis_tkeep, .s_axis_tvalid, .s_axis_tlast,
        .pay_valid, .pay_off, .pay_len,
        .lane_msg(), .lane_off(), .lane_idx(),
        .rec_valid, .rec_start, .rec_len, .rec_idx(), .accepted(), .error
    );

    logic [15:0]      beat_at;
    logic [1:0]       head_valid;
    logic [1:0][15:0] head_pos, head_len;
    logic [1:0][7:0]  head_byte;

    msg_head u_head (
        .clk, .rst, .s_axis_tdata, .s_axis_tkeep, .s_axis_tvalid, .s_axis_tlast,
        .rec_valid, .rec_start, .rec_len,
        .beat_at, .head_valid, .head_pos, .head_len, .head_byte, .lost
    );

    function automatic logic [SW-1:0] set_of(input logic [7:0] type_byte);
        set_of = SW'(TAP_SETS - 1);
        for (int unsigned s = 0; s < TAP_SETS - 1; s++) begin
            if (type_byte == TAP_TYPES[s]) set_of = SW'(s);
        end
    endfunction

    // The heads, a cycle later: the framer's length decode and the taps' arm logic don't fit in
    // one cycle together. The taps keep the block before the one on the bus, so a field in the
    // type byte's beat is still taken, if no beat of a new frame came in between (see above).
    logic [1:0]       hq_valid;
    logic [1:0][15:0] hq_pos, hq_len;
    logic [1:0][7:0]  hq_byte;

    always_ff @(posedge clk) begin
        hq_valid <= head_valid;
        hq_pos   <= head_pos;
        hq_len   <= head_len;
        hq_byte  <= head_byte;
        if (rst) hq_valid <= '0;
    end

    // ------------------------------------------------------------------ three taps, in turn
    localparam int unsigned NT = 3;
    typedef logic [1:0] tap_t;

    function automatic tap_t step(input tap_t t, input int unsigned n);
        step = tap_t'((int'(t) + n) % NT);
    endfunction

    tap_t       turn;       // the tap the next message goes to
    tap_t       out_turn;   // the tap whose record comes next
    logic [2:0] ended;      // a frame's last beat, 1 to 3 cycles ago
    wire        flush = ended[2];

    logic [NT-1:0]                  t_valid, t_missed, t_drop;
    logic [NT-1:0][7:0]             t_type;
    logic [NT-1:0][TAP_N-1:0]       t_present;
    logic [NT-1:0][TAP_N-1:0][63:0] t_value;

    for (genvar t = 0; t < NT; t++) begin : g_tap
        // slot 0 goes to turn, slot 1 to the tap after it
        wire         from1 = tap_t'(t) == step(turn, 1);   // this tap takes slot 1's message
        wire         r     = from1 ? hq_valid[1] : hq_valid[0] && tap_t'(t) == turn;
        wire [15:0]  pos   = from1 ? hq_pos[1] : hq_pos[0];
        wire [15:0]  len   = from1 ? hq_len[1] : hq_len[0];
        wire [7:0]   ty    = from1 ? hq_byte[1] : hq_byte[0];

        byte_tap_msg #(
            .N(TAP_N), .SETS(TAP_SETS), .WIDTHS(TAP_WIDTHS), .OFFS(TAP_OFFS), .TAG_W(8)
        ) u_msg (
            .clk, .rst,
            .blk_valid(s_axis_tvalid), .blk(s_axis_tdata), .blk_idx($signed({1'b0, beat_at})),
            .ref_valid(r), .ref_pos($signed({1'b0, pos})), .ref_len(len), .sel(set_of(ty)),
            .ref_tag(ty), .flush,
            .m_valid(t_valid[t]), .m_tag(t_type[t]), .m_present(t_present[t]),
            .m_value(t_value[t]), .m_missed(t_missed[t]), .dropped(t_drop[t])
        );
    end

    assign dropped = |t_drop;

    // ------------------------------------------------------------------ records, in stream order
    // At most two records come in a cycle (only messages whose type bytes share a beat can tie),
    // and they come in stream order: from out_turn on, the taps in turn.
    tap_t [1:0] src;   // the tap for each slot
    always_comb begin
        int unsigned n;
        n       = 0;
        m_valid = '0;
        src     = '0;
        for (int unsigned d = 0; d < NT; d++) begin
            if (t_valid[step(out_turn, d)] && n < 2) begin
                m_valid[n] = 1'b1;
                src[n]     = step(out_turn, d);
                n++;
            end
        end
        for (int unsigned k = 0; k < 2; k++) begin
            logic [TAP_N-1:0][63:0] val;
            m_type[k]    = t_type[src[k]];
            m_present[k] = t_present[src[k]];
            m_missed[k]  = t_missed[src[k]];
            for (int unsigned i = 0; i < TAP_N; i++) begin
                val[i] = t_present[src[k]][i] ? t_value[src[k]][i] : '0;
            end
            m_order_book_id[k] = val[TAP_ORDER_BOOK_ID][31:0];
            m_side[k]          = val[TAP_SIDE][7:0];
            m_quantity[k]      = val[TAP_QUANTITY];
            m_price[k]         = val[TAP_PRICE][31:0];
            m_timestamp_ns[k]  = val[TAP_TIMESTAMP_NS][31:0];
            m_second[k]        = val[TAP_SECOND][31:0];
            m_printable[k]     = val[TAP_PRINTABLE][7:0];
            m_state[k]         = m_valid[k] && m_type[k] == ORDER_BOOK_STATE_TYPE
                                 && m_present[k][TAP_ORDER_BOOK_ID];
        end
    end

    always_ff @(posedge clk) begin
        ended <= {ended[1:0], s_axis_tvalid && s_axis_tlast};
        if (hq_valid[0]) turn <= step(turn, hq_valid[1] ? 2 : 1);
        // the next record is the one after the last given
        if (m_valid[1]) out_turn <= step(src[1], 1);
        else if (m_valid[0]) out_turn <= step(src[0], 1);
        if (flush || rst) begin
            turn     <= '0;
            out_turn <= '0;
        end
        if (rst) ended <= '0;
    end

endmodule

`default_nettype wire
