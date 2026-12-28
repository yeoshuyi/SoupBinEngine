// The risk controls of the tick-to-trade block as one unit: the KILL latch, the heartbeat
// watchdog, a token bucket per flow, the poison limiter, the outstanding counts, the credits per
// CAM entry, auto-disarm and the risk gate. Wiring only: each rule is in the module that has it,
// and behaves as in the card model (sw/hal/mock_t2t.py, docs/t2t.md).
//
// The host side takes the t2t registers' values and write strobes, and gives their read-back
// values. poison_clear is a pulse for a write of 1 to risk_status.poison_limited; poison_limited
// is the limiter's flag.
//
// The fire logic puts the matched entry on sel and reads allow and reason, or reads every entry's
// reason from reasons. It reports back:
//   fire, fire_flow     an order went: its flow's bucket takes a token
//   stop, stop_reason   a trigger or fire was stopped (a POISON_RATE stop raises poison_limited)
//   commit, commit_*    a committed order's last beat: its entry's credit, its flow's count
//   poison              a poisoned order's last beat
// count_up bit r is high while a disarm record of reason r is given, for the reason counters. A
// group of events lost in a full queue (rec_lost) gives neither records nor count_up pulses.
//
// Gate timing: allow and reason are the gates' answer on the state of the cycle before. A host
// write, commit, fire or disarm event in cycle k changes the registers at k + 1 (the read-backs)
// and allow at k + 2, so the fire logic must not fire in the cycle after a commit. A watchdog
// expiry and the settings held beside the registers (arm_all, limits, periods, cam_flow, owned,
// header_ok) are in the state of their own cycle, so they show in allow at k + 1.
// Parameters : N (CAM entries, a power of two up to 64), F (flows, 1..16)
// Latency    : allow and reason for `sel` combinational from registers (the state of the cycle
//              before); reasons straight from registers; read-backs 1 cycle after an event, allow
//              2 cycles after it (1 after a watchdog expiry); disarmed credits 0 1 cycle after the
//              event; the first disarm record 2 cycles after it
// Back-press.: none
// Resources  : 2.2k FFs and 6.4k LUTs at N 64, F 16

`default_nettype none

module t2t_risk #(
    parameter int unsigned N  = 64,
    parameter int unsigned F  = 16,
    localparam int unsigned NW = $clog2(N)
) (
    input  wire               clk,
    input  wire               rst,
    input  wire  [63:0]       now,  // the card's cycle count

    // registers (t2t_csr)
    input  wire               ctrl_arm_all,
    input  wire               credit_cmd_wr,
    input  wire  [7:0]        credit_cmd_entry,
    input  wire  [7:0]        credit_cmd_value,
    input  wire               credit_cmd_add,
    input  wire  [7:0]        credit_sel,
    output logic [7:0]        credit,
    input  wire               kill_wr,
    input  wire               kill_set,
    input  wire               kill_clear,
    input  wire  [15:0]       kill_key,
    output logic              kill_killed,
    input  wire               hb_wr,
    input  wire               hb_kick,
    input  wire               hb_timeout_wr,
    input  wire  [31:0]       hb_timeout,
    output logic              hb_expired,
    input  wire  [31:0]       bucket_period,
    input  wire  [7:0]        limits_bucket_burst,
    input  wire  [7:0]        limits_poison_burst,
    input  wire  [7:0]        limits_max_outstanding,
    input  wire  [1:0]        limits_disarm_ports,
    input  wire  [31:0]       poison_period,
    input  wire               poison_clear,
    output logic              poison_limited,
    input  wire               outstanding_cmd_wr,
    input  wire  [3:0]        outstanding_cmd_flow,
    input  wire  [7:0]        outstanding_cmd_done,
    output logic [15:0][7:0]  bucket_level,       // flows not built read a full bucket
    output logic [15:0][7:0]  outstanding_count,  // flows not built read 0

    // the live CAM bank, the flows and the ports
    input  wire  [N-1:0]      cam_valid,
    input  wire  [N-1:0][3:0] cam_flow,
    input  wire  [F-1:0]      header_ok,
    input  wire  [F-1:0]      flow_owned,
    input  wire  [1:0]        block_lock,
    input  wire               flow_end_valid,
    input  wire  [3:0]        flow_end_flow,
    input  wire  [63:0]       flow_end_ts,

    // the feed's disarms (disarm_events' inputs): a MoldUDP64 gap or duplicate, and an Order Book
    // State message with the entries holding its book
    input  wire               mold_valid,
    input  wire               mold_dup,
    input  wire  [63:0]       mold_seq,
    input  wire  [63:0]       mold_ts,
    input  wire               state_valid,
    input  wire  [N-1:0]      state_book,
    input  wire  [7:0]        state_type,
    input  wire  [31:0]       state_obid,
    input  wire  [63:0]       state_seq,
    input  wire  [63:0]       state_ts,

    // the fire logic
    input  wire  [5:0]        sel,
    output logic              allow,
    output logic [4:0]        reason,
    output logic [N-1:0][4:0] reasons,
    input  wire               fire,
    input  wire  [3:0]        fire_flow,
    input  wire               stop,
    input  wire  [4:0]        stop_reason,
    input  wire               commit,
    input  wire  [5:0]        commit_entry,
    input  wire  [3:0]        commit_flow,
    input  wire               poison,
    output logic [N-1:0][7:0] credits,

    // the disarm records and counter pulses
    output logic              rec_valid,
    output logic [7:0]        rec_reason,
    output logic [7:0]        rec_entry,
    output logic [3:0]        rec_flow,
    output logic [7:0]        rec_type,
    output logic [31:0]       rec_obid,
    output logic [63:0]       rec_seq,
    output logic [63:0]       rec_ts,
    output logic              rec_lost,
    output logic [31:0]       count_up
);

    localparam logic [4:0] POISON_RATE = 5'd17;

    if (N < 2 || N > 64 || (N & (N - 1)) != 0 || F < 1 || F > 16) begin : g_bad
        $error("t2t_risk: N must be a power of two from 2 to 64 and F 1..16");
    end

    logic              expire;
    logic [F-1:0][7:0] tokens, counts;
    logic [7:0]        poison_tokens;
    logic [N-1:0]      armed, clr_mask;
    logic              clr;

    kill_latch u_kill (
        .clk, .rst, .wr(kill_wr), .set(kill_set), .clear(kill_clear), .key(kill_key),
        .killed(kill_killed)
    );

    hb_watchdog u_watchdog (
        .clk, .rst, .kick(hb_wr && hb_kick), .restart(hb_timeout_wr), .timeout(hb_timeout),
        .expire, .expired(hb_expired)
    );

    for (genvar f = 0; f < F; f++) begin : g_flow
        token_bucket u_bucket (
            .clk, .rst, .period(bucket_period), .burst(limits_bucket_burst),
            .take(fire && fire_flow == 4'(f)), .tokens(tokens[f])
        );
    end

    poison_limiter u_poison (
        .clk, .rst, .period(poison_period), .burst(limits_poison_burst), .poison,
        .stop(stop && stop_reason == POISON_RATE), .clear(poison_clear),
        .tokens(poison_tokens), .limited(poison_limited)
    );

    outstanding #(.F(F)) u_outstanding (
        .clk, .rst, .commit, .commit_flow, .done_wr(outstanding_cmd_wr),
        .done_flow(outstanding_cmd_flow), .done(outstanding_cmd_done), .count(counts)
    );

    arm_credit #(.N(N)) u_credit (
        .clk, .rst, .host_wr(credit_cmd_wr), .host_entry(credit_cmd_entry),
        .host_value(credit_cmd_value), .host_add(credit_cmd_add), .commit,
        .commit_entry(8'(commit_entry)), .clr, .clr_mask, .credits, .armed
    );

    disarm_events #(.N(N)) u_disarm (
        .clk, .rst, .now, .armed, .cam_valid, .cam_flow, .wd_expire(expire), .lock(block_lock),
        .disarm_ports(limits_disarm_ports), .sess_valid(flow_end_valid),
        .sess_flow(flow_end_flow), .sess_ts(flow_end_ts), .mold_valid, .mold_dup, .mold_seq,
        .mold_ts, .state_valid, .state_book, .state_type, .state_obid, .state_seq, .state_ts,
        .clr, .clr_mask, .rec_valid, .rec_reason, .rec_entry, .rec_flow, .rec_type, .rec_obid,
        .rec_seq, .rec_ts, .lost(rec_lost)
    );

    risk_gate #(.N(N), .F(F)) u_gate (
        .clk, .rst, .killed(kill_killed), .expired(hb_expired), .arm_all(ctrl_arm_all),
        .credits, .cam_flow, .owned(flow_owned), .header_ok, .outstanding(counts),
        .max_outstanding(limits_max_outstanding), .bucket_on(bucket_period != 32'd0), .tokens,
        .poison_on(poison_period != 32'd0), .poison_tokens, .sel, .allow, .reason,
        .reasons
    );

    always_comb begin
        for (int f = 0; f < 16; f++) begin
            bucket_level[f]      = limits_bucket_burst;
            outstanding_count[f] = 8'd0;
        end
        for (int f = 0; f < F; f++) begin
            bucket_level[f]      = tokens[f];
            outstanding_count[f] = counts[f];
        end
    end

    assign credit   = credits[NW'(32'(credit_sel) % N)];
    assign count_up = 32'(rec_valid) << rec_reason[4:0];

endmodule

`default_nettype wire
