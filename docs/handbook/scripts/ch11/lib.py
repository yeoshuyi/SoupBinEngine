"""LaTeX table and header-row builders for the capture tables; writes no files."""

import struct

from cap import DATA

OUT = str(DATA) + "/"


Row = tuple[int, int, str, str]
"""A table row: offset, byte count, field name, value."""


class R(str):
    pass


def esc(s: object) -> str:
    if isinstance(s, R):
        return str(s)
    s = str(s)
    for a, b in (
        ("\\", r"\textbackslash{}"),
        ("&", r"\&"),
        ("%", r"\%"),
        ("#", r"\#"),
        ("_", r"\_"),
        ("{", r"\{"),
        ("}", r"\}"),
        ("$", r"\$"),
        ("^", r"\^{}"),
        ("~", r"\~{}"),
    ):
        s = s.replace(a, b)
    return s


def hexrows(b: bytes, per: int = 8) -> list[str]:
    """hex string chunks; runs of >=8 equal bytes shown as 'XX x N'."""
    if len(b) >= 8 and len(set(b)) == 1:
        return [f"{b[0]:02x} $\\times$ {len(b):d}"]
    if len(b) > 40:
        return [" ".join(f"{x:02x}" for x in b[i : i + per]) for i in range(0, 20, per)] + [
            f"\\ldots{{}} ({len(b):d} bytes)"
        ]
    return [" ".join(f"{x:02x}" for x in b[i : i + per]) for i in range(0, len(b), per)] or [""]


def table(
    frame: bytes, rows: list[Row], caption: str, label: str, cover: bool = True, start: int = 0
) -> str:
    """rows: (off, n, field, value). Writes a longtable body; checks the rows tile the frame."""
    pos = start
    for off, n, _, _ in rows:
        assert off == pos, (label, off, pos, _)
        pos += n
    if cover:
        assert pos == len(frame), (label, pos, len(frame))
    L = [
        r"\begingroup\footnotesize\setlength{\tabcolsep}{4pt}",
        r"\begin{longtable}{@{}r l l p{5.4cm}@{}}",
        rf"\caption{{{caption}}}\label{{{label}}}\\",
        r"\toprule Off & Bytes & Field & Value \\ \midrule \endfirsthead",
        r"\toprule Off & Bytes & Field & Value \\ \midrule \endhead",
        r"\bottomrule \endfoot",
    ]
    for off, n, name, val in rows:
        h = hexrows(frame[off : off + n])
        for k, x in enumerate(h):
            L.append(
                r"{} & \texttt{{{}}} & {} & {} \\".format(
                    off if k == 0 else "",
                    x,
                    esc(name) if k == 0 else "",
                    esc(val) if k == 0 else "",
                )
            )
    L.append(r"\end{longtable}\endgroup")
    return "\n".join(L)


def mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


MACS = {
    "b4:96:91:16:fd:a0": "exchange X520",
    "02:53:42:45:00:02": "card port 0",
    "ff:ff:ff:ff:ff:ff": "broadcast",
    "00:00:00:00:00:00": "unknown (zero)",
    "01:00:5e:01:01:01": "IPv4 multicast 239.1.1.1",
}


def macv(b: bytes) -> str:
    m = mac(b)
    return m + (" (" + MACS[m] + ")" if m in MACS else "")


def eth_rows(f: bytes) -> list[Row]:
    et = int.from_bytes(f[12:14], "big")
    return [
        (0, 6, "Destination MAC", macv(f[0:6])),
        (6, 6, "Source MAC", macv(f[6:12])),
        (12, 2, "EtherType", {0x800: "0x0800 (IPv4)", 0x806: "0x0806 (ARP)"}[et]),
    ]


def cks(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    t = sum(int.from_bytes(data[i : i + 2], "big") for i in range(0, len(data), 2))
    while t >> 16:
        t = (t & 0xFFFF) + (t >> 16)
    return t


def ip_rows(f: bytes, o: int = 14) -> list[Row]:
    h = f[o : o + 20]
    fl = int.from_bytes(h[6:8], "big")
    proto = h[9]
    ok = cks(h) == 0xFFFF
    c = int.from_bytes(h[10:12], "big")
    return [
        (o, 1, "Version, IHL", f"0x{h[0]:02x} (IPv4, 5 words)"),
        (o + 1, 1, "DSCP, ECN", f"0x{h[1]:02x}"),
        (o + 2, 2, "Total length", "{:d}".format(int.from_bytes(h[2:4], "big"))),
        (
            o + 4,
            2,
            "Identification",
            "0x{:04x} ({:d})".format(int.from_bytes(h[4:6], "big"), int.from_bytes(h[4:6], "big")),
        ),
        (o + 6, 2, "Flags, fragment", "0x{:04x}{}".format(fl, " (DF)" if fl & 0x4000 else "")),
        (o + 8, 1, "TTL", f"{h[8]:d}"),
        (o + 9, 1, "Protocol", "{:d} ({})".format(proto, {1: "ICMP", 6: "TCP", 17: "UDP"}[proto])),
        (
            o + 10,
            2,
            "Header checksum",
            "0x{:04x} ({})".format(c, "verifies" if ok else "does not verify"),
        ),
        (o + 12, 4, "Source IP", ".".join(map(str, h[12:16]))),
        (o + 16, 4, "Destination IP", ".".join(map(str, h[16:20]))),
    ]


FLN = [(0x20, "URG"), (0x10, "ACK"), (8, "PSH"), (4, "RST"), (2, "SYN"), (1, "FIN")]


def flagnames(x: int) -> str:
    return "+".join(n for b, n in FLN if x & b) or "none"


def tcp_rows(f: bytes, o: int = 34) -> tuple[list[Row], int]:
    t = f[o:]
    sp, dp, seq, ack = struct.unpack("!HHII", t[:12])
    off = t[12] >> 4
    fl = t[13]
    win = int.from_bytes(t[14:16], "big")
    c = int.from_bytes(t[16:18], "big")
    rows = [
        (o, 2, "Source port", str(sp)),
        (o + 2, 2, "Destination port", str(dp)),
        (o + 4, 4, "Sequence number", f"{seq:d} (0x{seq:08x})"),
        (o + 8, 4, "Acknowledgement", f"{ack:d} (0x{ack:08x})"),
        (o + 12, 1, "Data offset", f"{off:d} ({off * 4:d} bytes)"),
        (o + 13, 1, "Flags", f"0x{fl:02x} ({flagnames(fl)})"),
        (o + 14, 2, "Window", str(win)),
        (o + 16, 2, "Checksum", f"0x{c:04x}"),
        (o + 18, 2, "Urgent pointer", "0"),
    ]
    return rows, off * 4
