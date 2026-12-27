# Chapter 11 generators

The [handbook](../../../../README.md#docs) builds from the tables and plot data in
`docs/handbook/data/`. You only need the original capture to regenerate them.

## Capture

The [logged run](../../../evidence/port0_duplex_jtag.log) of `make hw-port0-duplex` saved
1,251 frames to `build/port0_duplex.pcap`. Git ignores pcap files. If you have that capture,
copy it to `docs/handbook/data/port0_duplex_jtag.pcap`. The scripts use zero-based record
numbers specific to that run. A new run can change the frame numbers and timestamps.

## Regenerate the tables

Run from the repository root with the repo's Python (the scripts import `sw.pktio` and
`sw.proto`). The three generators are independent; `cap.py`, `lib.py` and `common.py` are
shared modules:

```
PYTHONPATH=. .venv/bin/python docs/handbook/scripts/ch11/frames.py   # TCP session, ARP, ICMP tables
PYTHONPATH=. .venv/bin/python docs/handbook/scripts/ch11/feed.py     # feed tables, counts, timelines
PYTHONPATH=. .venv/bin/python docs/handbook/scripts/ch11/dumps.py    # hex dumps of two frames
```

| Script | Writes |
|---|---|
| `frames.py` | `ch11-{runs,arp1-4,icmp1-4,syn,synack,ack3,login,accepted,ord-host,ord-card,stampcmp,acc,canc,cancd,hbs,hbc,logout}.tex` |
| `feed.py` | `ch11-{feed0,feed1,feed3,dir,counts}.tex`, `ch11-tl.dat`, `ch11-tl2.dat` |
| `dumps.py` | `ch11-dump1143.tex`, `ch11-dump1173.tex` |
