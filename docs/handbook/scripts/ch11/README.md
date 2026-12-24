# Chapter 11 generators

These scripts turn the packet capture of chapter 11 into LaTeX tables and plot data under
`data/`.

The capture is the one `make hw-port0-duplex` saves at `build/port0_duplex.pcap`, copied to
`data/port0_duplex_jtag.pcap`. Its frame numbers (0-based record index) appear in the scripts.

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
