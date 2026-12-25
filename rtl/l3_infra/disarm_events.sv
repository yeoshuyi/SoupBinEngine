// Auto-disarm: the events that take the card out of the market clear the credits concerned at
// once, and each gives a log record, as the card model's do (docs/t2t.md, auto-disarm).
//
//   event                                   reason          entries cleared        record entry
//   the watchdog expiring (wd_expire)        WATCHDOG        all                    0xFF
//   block lock lost on a port in the mask    DISARM_LINK     all                    0xFF, flow = port
//   a flow's session ending (flow_watch)     DISARM_SESSION  armed, of that flow    the one, or 0xFE
//   a MoldUDP64 gap or duplicate (mold_*)    MOLD_GAP / _DUP all                    0xFF
//   Order Book State on an armed book        DISARM_STATE    armed, of that book    one record each
// An event that would clear no armed entry still gives its record, except a session end and a
// state message, as in the model. The mold pulses are one per message the model disarms on:
// whoever reads the feed makes them.
//
// Events of one cycle form a group, queued in a small FIFO of D groups; the head group gives its
// records one a cycle, in the model's order within a cycle (watchdog, port 0, port 1, session,
// mold, state entries from the lowest), so records come out in the order the model logs them.
// The credits clear in the event's cycle, whatever the queue holds. A group that finds the queue
// full loses its records (lost pulses); disarm events are rare, so D 2 is plenty.
// Parameters : N (entries, up to 64), D (groups queued)
// Latency    : clr in the event's cycle (combinational); the first record 2 cycles after it
//              (queued, then given)
// Back-press.: none (records are taken as they come; the log ring counts what it drops)
// Resources  : D x (6N + about 430) flip-flops; 1.9k FFs and 3.2k LUTs at N 64, D 2

`default_nettype none

module disarm_events #(
    parameter int unsigned N = 64,
    parameter int unsigned D = 2
) (
    input  wire                 clk,
    input  wire                 rst,
    input  wire  [63:0]         now,           // the card's cycle count

    input  wire  [N-1:0]        armed,
    input  wire  [N-1:0]        cam_valid,     // the live CAM bank
    input  wire  [N-1:0][3:0]   cam_flow,

    input  wire                 wd_expire,
    input  wire  [1:0]          lock,          // each port's block lock
    input  wire  [1:0]          disarm_ports,

    input  wire                 sess_valid,
    input  wire  [3:0]          sess_flow,
    input  wire  [63:0]         sess_ts,

    input  wire                 mold_valid,
    input  wire                 mold_dup,      // 1 a duplicate, 0 a gap
    input  wire  [63:0]         mold_seq,
    input  wire  [63:0]         mold_ts,

    input  wire                 state_valid,
    input  wire  [N-1:0]        state_book,    // entries holding the message's Order Book ID
    input  wire  [7:0]          state_type,
    input  wire  [31:0]         state_obid,
    input  wire  [63:0]         state_seq,
    input  wire  [63:0]         state_ts,

    output logic                clr,
    output logic [N-1:0]        clr_mask,

    output logic                rec_valid,
    output logic [7:0]          rec_reason,
    output logic [7:0]          rec_entry,
    output logic [3:0]          rec_flow,
    output logic [7:0]          rec_type,
    output logic [31:0]         rec_obid,
    output logic [63:0]         rec_seq,
    output logic [63:0]         rec_ts,
    output logic                lost
);

    localparam logic [7:0] MOLD_DUPLICATE = 8'd12, MOLD_GAP = 8'd13, WATCHDOG = 8'd14;
    localparam logic [7:0] DISARM_STATE = 8'd18, DISARM_LINK = 8'd19, DISARM_SESSION = 8'd20;
    localparam logic [7:0] ALL_ENTRIES = 8'hFF, SEVERAL_ENTRIES = 8'hFE;
    localparam int unsigned QW = D > 1 ? $clog2(D) : 1;

    if (N < 1 || N > 64) begin : g_bad
        $error("disarm_events: N must be 1..64");
    end

    typedef struct packed {
        logic         wd;
        logic [1:0]   link;
        logic [63:0]  at;          // the watchdog's and links' cycle
        logic         sess;
        logic [3:0]   sess_flow;
        logic [N-1:0] sess_entries;
        logic [63:0]  sess_ts;
        logic         mold;
        logic         mold_dup;
        logic [63:0]  mold_seq;
        logic [63:0]  mold_ts;
        logic [N-1:0] state;       // entries still to log
        logic [N-1:0][3:0] flows;  // their flows then
        logic [7:0]   state_type;
        logic [31:0]  state_obid;
        logic [63:0]  state_seq;
        logic [63:0]  state_ts;
    } group_t;

    // ------------------------------------------------------------------ this cycle's events
    logic [1:0] lock_q;
    always_ff @(posedge clk) begin
        lock_q <= lock;
        if (rst) begin
            lock_q <= 2'b00;  // a port locking after reset is no loss
        end
    end

    logic [N-1:0] live, of_flow;
    always_comb begin
        live = armed & cam_valid;
        for (int i = 0; i < N; i++) begin
            of_flow[i] = cam_flow[i] == sess_flow;
        end
    end

    // Within a cycle each event sees what the ones before it left armed, as in the model: after
    // the watchdog or a link loss nothing is, and a mold event clears all before a state one.
    group_t g;
    logic [N-1:0] after_all, after_sess;
    always_comb begin
        g              = '0;
        g.wd           = wd_expire;
        g.link         = lock_q & ~lock & disarm_ports;
        g.at           = now;
        after_all      = g.wd || g.link != 2'b00 ? '0 : live;
        g.sess_entries = after_all & of_flow;
        g.sess         = sess_valid && g.sess_entries != '0;
        g.sess_flow    = sess_flow;
        g.sess_ts      = sess_ts;
        g.mold         = mold_valid;
        g.mold_dup     = mold_dup;
        g.mold_seq     = mold_seq;
        g.mold_ts      = mold_ts;
        after_sess     = after_all & ~(g.sess ? g.sess_entries : '0);
        g.state        = state_valid && !mold_valid ? after_sess & state_book : '0;
        g.flows        = cam_flow;
        g.state_type   = state_type;
        g.state_obid   = state_obid;
        g.state_seq    = state_seq;
        g.state_ts     = state_ts;
    end
    wire any = g.wd || g.link != 2'b00 || g.sess || g.mold || g.state != '0;

    assign clr      = any;
    assign clr_mask = g.wd || g.link != 2'b00 || g.mold ? '1
                    : (g.sess ? g.sess_entries : '0) | g.state;

    // ------------------------------------------------------------------ the queue
    group_t       q [D];
    logic [QW:0]  count;
    logic [QW-1:0] rd, wr;
    group_t       h;

    assign h = q[rd];

    // The head's next record, and the head once it is given.
    logic   give, done;
    group_t h_next;
    logic [7:0] lowest;
    always_comb begin
        lowest = '0;
        for (int i = N - 1; i >= 0; i--) begin
            if (h.state[i]) lowest = 8'(i);
        end
    end

    function automatic logic [7:0] entry_of(input logic [N-1:0] m);
        logic [7:0] e = '0;
        for (int i = N - 1; i >= 0; i--) begin
            if (m[i]) e = 8'(i);
        end
        return $countones(m) > 1 ? SEVERAL_ENTRIES : e;
    endfunction

    always_comb begin
        give   = count != '0;
        h_next = h;
        if (h.wd) begin
            h_next.wd = 1'b0;
        end else if (h.link[0]) begin
            h_next.link[0] = 1'b0;
        end else if (h.link[1]) begin
            h_next.link[1] = 1'b0;
        end else if (h.sess) begin
            h_next.sess = 1'b0;
        end else if (h.mold) begin
            h_next.mold = 1'b0;
        end else begin
            h_next.state[lowest[5:0]] = 1'b0;
        end
        done = !h_next.wd && h_next.link == 2'b00 && !h_next.sess && !h_next.mold
            && h_next.state == '0;
    end

    wire pop    = give && done;
    wire accept = any && (count != (QW + 1)'(D) || pop);

    always_ff @(posedge clk) begin
        rec_valid <= 1'b0;
        if (give) begin
            rec_valid <= 1'b1;
            rec_entry <= ALL_ENTRIES;
            rec_flow  <= 4'd0;
            rec_type  <= 8'd0;
            rec_obid  <= 32'd0;
            rec_seq   <= 64'd0;
            rec_ts    <= h.at;
            if (h.wd) begin
                rec_reason <= WATCHDOG;
            end else if (h.link[0] || h.link[1]) begin
                rec_reason <= DISARM_LINK;
                rec_flow   <= h.link[0] ? 4'd0 : 4'd1;
            end else if (h.sess) begin
                rec_reason <= DISARM_SESSION;
                rec_entry  <= entry_of(h.sess_entries);
                rec_flow   <= h.sess_flow;
                rec_ts     <= h.sess_ts;
            end else if (h.mold) begin
                rec_reason <= h.mold_dup ? MOLD_DUPLICATE : MOLD_GAP;
                rec_seq    <= h.mold_seq;
                rec_ts     <= h.mold_ts;
            end else begin
                rec_reason <= DISARM_STATE;
                rec_entry  <= lowest;
                rec_flow   <= h.flows[lowest[5:0]];
                rec_type   <= h.state_type;
                rec_obid   <= h.state_obid;
                rec_seq    <= h.state_seq;
                rec_ts     <= h.state_ts;
            end
            q[rd] <= h_next;
        end
        lost <= any && !accept;
        if (accept) begin  // after the head's update: a full queue writes the slot it frees
            q[wr] <= g;
            wr    <= wr == QW'(D - 1) ? '0 : wr + 1'b1;
        end
        if (pop) begin
            rd <= rd == QW'(D - 1) ? '0 : rd + 1'b1;
        end
        count <= count + (QW + 1)'(accept) - (QW + 1)'(pop);
        if (rst) begin
            rec_valid <= 1'b0;
            lost      <= 1'b0;
            count     <= '0;
            rd        <= '0;
            wr        <= '0;
        end
    end

endmodule

`default_nettype wire
