// The feed decode of top_feed without the MAC: the two ports' hot receive streams as plain
// AXI-Stream, FEED_PORT's into feed_rx. For long runs it replays the streams from a text file and
// writes the decode log, so no testbench code runs per cycle.
//
// After `start` rises it reads +beats=<file>, one line per cycle:
//   <port> <tlast> <tuser> <tkeep hex> <tdata hex>   a beat on that port (the other port idle)
//   . <n>                                            n idle cycles (n >= 1)
//   q                                                the end: done rises 16 cycles later
// and writes +log=<file>, one line per output, in the order of the cycles (an event before the
// records of its cycle, slot 0 before slot 1):
//   E <ev> <sess> <seq> <count> <skip> <gap_first> <gap_count>
//   M <type> <present> <order_book_id> <side> <quantity> <price> <timestamp_ns> <second>
//     <printable> <state> <missed>
//   F <lost> <dropped> <error>                       a cycle with any (error only with a beat)
// all in hex. The session table is written through the h_* ports.

`default_nettype none

module sim_wrap_feed
    import sgx_titan_itch_pkg::*;
#(
    parameter  int unsigned FEED_PORT = 0,
    parameter  int unsigned S         = 4,
    localparam int unsigned IW        = S > 1 ? $clog2(S) : 1
) (
    input  wire              clk,
    input  wire              rst,
    input  wire              start,
    output logic             done,

    input  wire              h_wr,
    input  wire  [IW-1:0]    h_idx,
    input  wire  [79:0]      h_name,
    input  wire  [63:0]      h_expected,
    input  wire              h_valid,
    input  wire              h_learn,
    input  wire  [IW-1:0]    h_rd_idx,
    output logic [63:0]      h_rd_expected,
    output logic             h_rd_valid,
    output logic             h_rd_learn
);

    logic [1:0][63:0] tdata;
    logic [1:0][7:0]  tkeep;
    logic [1:0]       tvalid, tlast, tuser;

    logic             ev_valid;
    mold_rx_pkg::ev_e ev;
    logic [IW-1:0]    ev_sess;
    logic [63:0]      ev_seq, ev_gap_first, ev_gap_count;
    logic [15:0]      ev_count, ev_skip;
    logic [1:0]       m_valid, m_state, m_missed;
    logic [1:0][7:0]  m_type, m_side, m_printable;
    logic [1:0][TAP_N-1:0] m_present;
    logic [1:0][31:0] m_order_book_id, m_price, m_timestamp_ns, m_second;
    logic [1:0][63:0] m_quantity;
    logic             lost, dropped, error;

    feed_rx #(.S(S)) u_feed (
        .clk, .rst,
        .s_axis_tdata(tdata[FEED_PORT]), .s_axis_tkeep(tkeep[FEED_PORT]),
        .s_axis_tvalid(tvalid[FEED_PORT]), .s_axis_tlast(tlast[FEED_PORT]),
        .s_axis_tuser(tuser[FEED_PORT]),
        .ev_valid, .ev, .ev_sess, .ev_seq, .ev_count, .ev_skip, .ev_gap_first, .ev_gap_count,
        .m_valid, .m_type, .m_present, .m_order_book_id, .m_side, .m_quantity, .m_price,
        .m_timestamp_ns, .m_second, .m_printable, .m_state, .m_missed, .lost, .dropped, .error,
        .h_wr, .h_idx, .h_name, .h_expected, .h_valid, .h_learn,
        .h_rd_idx, .h_rd_expected, .h_rd_valid, .h_rd_learn
    );

    // ------------------------------------------------------------------ replay
    integer      fin, fout, idle, tail, port, n;
    logic        running, last, user;
    logic [7:0]  keep;
    logic [63:0] data;
    string       kind, path;

    initial begin
        fin = 0;
        fout = 0;
        idle = 0;
        tail = 0;
        running = 1'b0;
        done = 1'b0;
        tvalid = '0;
        tlast = '0;
        tuser = '0;
        tdata = '0;
        tkeep = '0;
    end

    always @(posedge clk) begin
        // The outputs of the cycle that ends at this edge.
        if (running || tail > 0) begin
            if (ev_valid) begin
                $fwrite(fout, "E %h %h %h %h %h %h %h\n", ev, ev_sess, ev_seq, ev_count, ev_skip,
                        ev_gap_first, ev_gap_count);
            end
            for (int k = 0; k < 2; k++) begin
                if (m_valid[k]) begin
                    $fwrite(fout, "M %h %h %h %h %h %h %h %h %h %h %h\n", m_type[k], m_present[k],
                            m_order_book_id[k], m_side[k], m_quantity[k], m_price[k],
                            m_timestamp_ns[k], m_second[k], m_printable[k], m_state[k],
                            m_missed[k]);
                end
            end
            if (lost || dropped || (error && tvalid[FEED_PORT])) begin
                $fwrite(fout, "F %h %h %h\n", lost, dropped, error && tvalid[FEED_PORT]);
            end
        end

        // The inputs of the next cycle.
        tvalid <= '0;
        tlast  <= '0;
        tuser  <= '0;
        if (start && !running && fin == 0) begin
            if (!$value$plusargs("beats=%s", path)) $fatal(1, "sim_wrap_feed: no +beats=");
            fin = $fopen(path, "r");
            if (!$value$plusargs("log=%s", path)) $fatal(1, "sim_wrap_feed: no +log=");
            fout = $fopen(path, "w");
            if (fin == 0 || fout == 0) $fatal(1, "sim_wrap_feed: cannot open the files");
            running = 1'b1;
        end else if (running) begin
            if (idle > 0) begin
                idle = idle - 1;
            end else begin
                n = $fscanf(fin, "%s", kind);
                if (n != 1 || kind == "q") begin
                    running = 1'b0;
                    tail = 16;
                end else if (kind == ".") begin
                    n = $fscanf(fin, "%d", idle);
                    if (n != 1 || idle < 1) $fatal(1, "sim_wrap_feed: bad idle count");
                    idle = idle - 1;
                end else begin
                    n = $fscanf(fin, "%d %d %h %h", last, user, keep, data);
                    port = kind.atoi();
                    if (n != 4 || (kind != "0" && kind != "1")) begin
                        $fatal(1, "sim_wrap_feed: bad beat line");
                    end
                    tdata[port]  <= data;
                    tkeep[port]  <= keep;
                    tvalid[port] <= 1'b1;
                    tlast[port]  <= last;
                    tuser[port]  <= user;
                end
            end
        end else if (tail > 0) begin
            tail = tail - 1;
            if (tail == 0) begin
                $fclose(fin);
                $fclose(fout);
                done <= 1'b1;
            end
        end
    end

endmodule

`default_nettype wire
