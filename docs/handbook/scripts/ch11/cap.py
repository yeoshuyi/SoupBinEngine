"""Load the saved port 0 capture and parse frames into dicts; writes no files."""

import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3]))
from sw.pktio import pcap  # noqa: E402 (needs the repo root on sys.path)

DATA = HERE.parents[1] / "data"
PCAP = DATA / "port0_duplex_jtag.pcap"
recs = list(pcap.read(PCAP))
T0 = recs[0].time_ns


def parse(f: bytes) -> dict[str, Any]:
    d: dict[str, Any] = {"len": len(f)}
    et = int.from_bytes(f[12:14], "big")
    d["et"] = et
    if et == 0x0806:
        d["kind"] = "ARP"
        d["op"] = int.from_bytes(f[20:22], "big")
        return d
    if et == 0x0800:
        ihl = (f[14] & 15) * 4
        p = f[23]
        d["ihl"] = ihl
        d["src"] = ".".join(map(str, f[26:30]))
        d["dst"] = ".".join(map(str, f[30:34]))
        l4 = 14 + ihl
        if p == 1:
            d["kind"] = "ICMP"
            d["icmp"] = f[l4]
        elif p == 17:
            d["kind"] = "UDP"
            d["sp"] = int.from_bytes(f[l4 : l4 + 2], "big")
            d["dp"] = int.from_bytes(f[l4 + 2 : l4 + 4], "big")
            d["pay"] = f[l4 + 8 :]
        elif p == 6:
            d["kind"] = "TCP"
            d["sp"] = int.from_bytes(f[l4 : l4 + 2], "big")
            d["dp"] = int.from_bytes(f[l4 + 2 : l4 + 4], "big")
            d["seq"] = int.from_bytes(f[l4 + 4 : l4 + 8], "big")
            d["ack"] = int.from_bytes(f[l4 + 8 : l4 + 12], "big")
            off = (f[l4 + 12] >> 4) * 4
            d["fl"] = f[l4 + 13]
            d["pay"] = f[l4 + off :]
            d["l4"] = l4
            d["off"] = off
        else:
            d["kind"] = f"IP{p:d}"
        return d
    d["kind"] = f"other{et:04x}"
    return d
