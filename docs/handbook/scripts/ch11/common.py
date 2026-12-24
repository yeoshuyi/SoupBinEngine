"""Helpers shared by frames.py and feed.py: capture accessors, output and message-row builders; writes no files."""

import struct
from typing import Any

from cap import T0, parse, recs
from lib import OUT, Row, cks, eth_rows, ip_rows, tcp_rows


def w(name: str, txt: str) -> None:
    with open(OUT + "ch11-" + name + ".tex", "w") as fh:
        fh.write(txt + "\n")


def F(i: int) -> bytes:
    return recs[i].frame


def rel(i: int) -> float:
    return (recs[i].time_ns - T0) / 1e9


def val_alpha(raw: bytes) -> str:
    s = raw.decode("latin1")
    t = s.rstrip(" ")
    pad = len(s) - len(t)
    if not t:
        return f"{len(s):d} spaces"
    return '"{}"{}'.format(t, (f" + {pad:d} spaces") if pad else "")


def msg_rows(o: int, data: bytes, proto: Any, name: str) -> list[Row]:
    m = proto.message(name)
    rows = [(o, 1, "Message type", f'"{m.type}"')]
    for f in m.fields:
        raw = data[f.offset : f.end]
        if f.kind.value in ("alpha",):
            v = val_alpha(raw)
        else:
            v = f.decode(data)
            v = "none" if v is None else str(v)
            if f.kind.value == "numeric":
                v = v + " (right-justified, space padded)"
        rows.append((o + f.offset, f.size, f.name, v))
    return rows


def l4pay(i: int) -> int:
    f = F(i)
    d = parse(f)
    return int(d["l4"] + d["off"])


def frame_end(i: int) -> int:
    f = F(i)
    return 14 + int(struct.unpack("!H", f[16:18])[0])


def pad_row(i: int) -> list[Row]:
    f = F(i)
    e = frame_end(i)
    return [(e, len(f) - e, "Ethernet padding", "zero fill to 60 bytes")] if len(f) > e else []


def tcp_all(i: int, payload_rows: list[Row]) -> list[Row]:
    f = F(i)
    rows = eth_rows(f) + ip_rows(f)
    t, hl = tcp_rows(f)
    # TCP checksum verification
    ipl = struct.unpack("!H", f[16:18])[0]
    seg = f[34 : 14 + ipl]
    pseudo = f[26:34] + struct.pack("!BBH", 0, 6, len(seg))
    ok = cks(pseudo + seg) == 0xFFFF
    rows += t
    rows[-2] = (
        rows[-2][0],
        2,
        "Checksum",
        rows[-2][3] + (" (verifies)" if ok else " (offloaded, see text)"),
    )
    if hl > 20:
        rows.append((54, hl - 20, "Options", "MSS 1460" if f[54] == 2 else "?"))
    rows += payload_rows + pad_row(i)
    return rows


def soup_rows(o: int, data: bytes) -> list[Row]:
    n = int.from_bytes(data[:2], "big")
    t = chr(data[2])
    return [
        (o, 2, "Packet length", f"{n:d} (type byte plus payload)"),
        (o + 2, 1, "Packet type", f'"{t}"'),
    ]
