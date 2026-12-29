# Recording card decisions

The console can record the inputs the trigger saw alongside the decisions it made.
Use a running `Runtime` with the `card` or `model` executor and a fresh, private directory
outside the repository. The journal contains raw frames and trading state.

```python
import time
from pathlib import Path

from sw.apps.console.runtime import AddTap, RemoveTap
from tools.card_replay.journal import Journal

rt.submit(AddTap(Journal(Path("/var/tmp/card-run")))).wait()
try:
    time.sleep(20)
finally:
    rt.submit(RemoveTap()).wait()
```

Both commands run between steps on the owner thread and are local to Python. When driving
the runtime by hand, call `rt.step()` after submitting a command and before waiting for it.
Attach during a quiet interval, with no hot order or bank swap pending. If the MoldUDP64
position moves during readback, the tap retries up to three attempts in total to bound the
pause between watchdog kicks. Entries already queued in the receive and log rings still
reach the console and are skipped by the journal.

Remove the tap during a quiet interval with no order in flight. Both removal and runtime
close check the port-0 receive head, log head and `mold_next` before and after reading the
32 counters. If these move on all three attempts, recording fails without writing
`end.bin`. After a stable read the owner receives port 0 and drains the log once more.
This includes decisions queued since the last step. Only the prefixes up to the saved
ring heads enter the journal. Later arrivals still reach the console and fall outside
the comparison.

## Binary files

The readers in `tools.card_replay.journal` take a file path. Each stream starts with the
eight ASCII bytes shown below. Integers are little-endian, without padding.

| File | Header | Contents |
| --- | --- | --- |
| `snapshot.bin` | `CARDST01` | `read_snapshot` returns the initial registers, credits, banks and flows. |
| `writes.bin` | `WRITES01` | `read_writes` yields `<QII?II` rows in bus order. Each holds host monotonic ns, byte address, value, bracket flag and the two readings of `mold_next_lo`. |
| `frames.bin` | `FRAMES01` | `read_frames` yields port-0 `RxFrame`s in receive order. Each `<Q?H` header holds `ts_sof` in card cycles, the bad-FCS flag and the byte count, followed by the frame without FCS. |
| `end.bin` | `COUNTS01` | `read_counts` returns all 32 final counter words. Subtract the initial `t2t["count"]` values modulo 2³². |

`records.bin` uses the standard version 1 capture format. Read the drained decisions in
order with `sw.apps.t2tlog.log.records(path)`.

The snapshot stores readable NIC then trigger registers in register-map order, each array
in index order, followed by credits and both physical banks in bank, table, row and word
order. These are all 32-bit words. Each flow then has one 64-bit value per `Field`, including
the state bits in `ENABLE`. The register maps and captured geometry give the array lengths.
`Snapshot.active` selects the live bank and `Snapshot.mold_next` gives the full feed position.

The bus records the entire trigger window and NIC flow and match registers, including masks.
Writes that affect live decisions have feed positions immediately before and after the write.
For staging and bookkeeping writes, `before` and `after` decode to `None`. Ignore `log_tail`
when replaying. NIC ring traffic bypasses the journal.

## Offline replay

After removing the tap, run the comparison from the repository root. The command reads
only the journal and uses an in-memory NIC. The default tolerance is zero for model runs.

```sh
.venv/bin/python -m tools.card_replay /var/tmp/card-run
```

Use `--tolerance N` for an independently calibrated allowance of N card cycles on hardware.
Choose it before the run and retain the report with the recording. The comparator never
increases the allowance to fit a capture.

### Placing the inputs

Replay restores the physical banks, active bank, credits, risk settings, outstanding counts,
bucket levels, counters, feed position, match table and flow ownership from the snapshot.
The poison bucket starts full. Bucket and watchdog clocks start at the first available card
time. Attach with the pipeline idle, the buckets settled and regular kicks running.

Frames enter port 0 in receive order with their recorded FCS status. A feed message's
MoldUDP64 sequence joins its frame to the card log. Each joined frame contributes one
offset sample, `record.sof - ts_sof`. Decisions in one frame must agree on its start.
With at least two joined frames, `c` defaults to the median sample rounded to a whole
cycle. With zero or one joined frame it defaults to zero, since a single frame cannot
establish its own reference. Use `--offset C` to fix the signed offset in cycles from
an independent calibration, including for short recordings. A fitted median alone
cannot detect a constant shift across the entire recording.

Every sample must satisfy `abs(record.sof - ts_sof - c) <= T` before model replay.
Joined frames then use their checked `sof` to preserve the card's decision timing.
All other frames use `ts_sof + c`, including TCP segments that can cause DISARM_SESSION.
Host monotonic timestamps play no part in this calculation.

Writes keep bus order. Equal readings of `mold_next_lo` place the write after the frame
holding the preceding message and before the next feed message. The model advances through
the frame and any order completion before the next frame. Staging writes stay in bus order
and become visible through their live commands. Replay ignores recorded `log_tail` writes
and observes decisions directly, so a full simulated ring cannot hide a decision.

A changing bracket is a straddle. Replay tries the earliest boundary first, then each
successive message boundary through the closing reading, including boundaries inside a
packet. Each trial starts on a fresh copy. An in-packet trial fails if the trigger never
reaches the selected message boundary and executes the write. The first trial reproducing
the window's records wins. No match or more than eight candidate positions fails the
comparison.

An all-entry WATCHDOG record dates the last kick at `sof - hb_timeout`. That date must
fit its write interval. A host fire likewise uses its recorded `sof` within its interval.
Inside a packet the interval runs from the selected message's end beat through the next
message's end beat, both measured from the packet's start.

### Verdict and report

Records must match in log order, including reason, entry, flow, confirmation mode, message
type, book ID, sequence, price, quantity, post-decision credit and feed `sof`. Host traffic
on card-owned flows also advances `tcp_seq`, so check TCP delivery separately using unique
tokens and the exchange's accepted order count. All 32 counter deltas are checked modulo
2³², with a required card `LOG_DROP` delta of zero.

In addition to the offset check, `fire`, `order_end` and `verdict` allow up to T cycles in either
direction. A disagreement between a sent order and BUSY or DEADLINE requires the model's
distance from that gate to be within T. Replay retries the frame on a copy with the
measured fire and verdict delays. If the timing hooks cannot represent a measured shift
across the gate, replay takes the card outcome and resynchronizes the entry credit. BUSY
uses the previous order's measured end shift, DEADLINE the current end and verdict shifts.
Each exception gets a `replay boundary` line with sequence, gate, signed slack, both
outcomes and `retry` or `resync`.

For example, an exact comparison can print the following lines. Timing statistics are
signed card minus model in cycles before any retry, with nearest-rank percentiles.
The first line gives the raw offset and signed residual (sample minus `c`) distributions
in cycles. An offset failure also prints these distributions. Empty samples show as `n/a`.

```text
replay frames=98 c=0 samples=56 sof-ts_sof min/p50/p99/max=0/0/0/0 residual min/p50/p99/max=0/0/0/0 T=0 cycles
replay matched=57 mismatches=0 straddles=0 boundaries=0
replay fire card-model min/p50/p99/max=0/0/0/0
replay order_end card-model min/p50/p99/max=0/0/0/0
replay verdict card-model min/p50/p99/max=0/0/0/0
replay counters=32/32 LOG_DROP=0
replay PASS
```

The command returns 0 on success and 1 with `replay FAIL` and the first discrepancy or
journal error on failure. Invalid command syntax returns 2. Python callers can use
`tools.card_replay.replay.replay(directory, tolerance=0, offset=None)` with a `Path` and append the
returned report's `lines()` to their log. Comparison failures raise `Mismatch`.
