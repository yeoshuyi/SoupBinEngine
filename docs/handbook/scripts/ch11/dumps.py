"""Write data/ch11-dump1143.tex and data/ch11-dump1173.tex, hex dumps of two frames."""

from cap import DATA, recs

OUT = str(DATA) + "/"


def dump(i: int, cap: str, label: str, fn: str) -> None:
    f = recs[i].frame
    L = [
        f"\\begin{{lstlisting}}[caption={{{cap}}},label={label},basicstyle=\\ttfamily\\scriptsize]"
    ]
    for o in range(0, len(f), 16):
        ch = f[o : o + 16]
        L.append(
            "{:04x}  {:<23} {:<23}  {}".format(
                o,
                " ".join(f"{x:02x}" for x in ch[:8]),
                " ".join(f"{x:02x}" for x in ch[8:]),
                "".join(chr(x) if 32 <= x < 127 else "." for x in ch),
            )
        )
    L.append("\\end{lstlisting}")
    with open(OUT + "ch11-" + fn + ".tex", "w") as fh:
        fh.write("\n".join(L) + "\n")


dump(
    1173,
    "The card-stamped Enter Order, frame 1173 (171 bytes: 14 of Ethernet header and 157 of IPv4 packet, before the FCS).",
    "lst:cap-dump1173",
    "dump1173",
)
dump(1143, "The login request, frame 1143 (103 bytes).", "lst:cap-dump1143", "dump1143")
