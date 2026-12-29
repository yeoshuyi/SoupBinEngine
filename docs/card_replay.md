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
reach the console and are skipped by the journal. Remove the tap after the rings drain.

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
