"""Emit chapters/appA.tex from csr/*.yaml (run with the repo venv python)."""

from pathlib import Path
from typing import Any

import yaml

root = Path(__file__).resolve().parents[3]  # the repository
out_path = root / "docs/handbook/chapters/appA.tex"

SPECIAL = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_\allowbreak{}",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    "<": r"\textless{}",
    ">": r"\textgreater{}",
}


def esc(s: str) -> str:
    return "".join(SPECIAL.get(c, c) for c in str(s)).strip()


def tt(s: str) -> str:
    return r"\texttt{" + esc(s) + "}"


def hexs(v: int, digits: int = 0) -> str:
    return r"\texttt{{0x{:0{}X}}}".format(v, digits)


def bits(f: dict[str, Any]) -> str:
    b = f["bits"]
    if isinstance(b, list):
        return f"{b[0]}:{b[1]}" if b[0] != b[1] else str(b[0])
    return str(b)


def width(f: dict[str, Any]) -> int:
    b = f["bits"]
    return b[0] - b[1] + 1 if isinstance(b, list) else 1


def reset(f: dict[str, Any]) -> str:
    v = f.get("reset", 0)
    w = width(f)
    if w == 1 or v < 10:
        return rf"\texttt{{{v:d}}}"
    return hexs(v, (w + 3) // 4)


def offset(r: dict[str, Any]) -> str:
    off = r["offset"]
    if r.get("count", 1) > 1:
        return (
            hexs(off, 3)
            + r"\newline $+\,$"
            + hexs(r["stride"])
            + r"$\,i$, $i<"
            + str(r["count"])
            + "$"
        )
    return hexs(off, 3)


def desc(d: object) -> str:
    return esc(" ".join(str(d).split())) if d else ""


HEAD = r"""\begin{longtable}{@{}p{2.3cm}p{3.3cm}p{1.1cm}p{0.8cm}p{1.7cm}p{5.2cm}@{}}
\toprule
Offset & Register / field & Bits & Acc & Reset & Description \\
\midrule
\endfirsthead
\toprule
Offset & Register / field & Bits & Acc & Reset & Description \\
\midrule
\endhead
\bottomrule
\endfoot
"""


def table(block: dict[str, Any]) -> str:
    lines = [r"{\footnotesize\setlength{\tabcolsep}{3pt}", HEAD]
    for r in block["registers"]:
        fields = r["fields"]
        single = len(fields) == 1 and fields[0]["name"] == "value"
        if single:
            f = fields[0]
            extra = " Build parameter." if f.get("param") else ""
            lines.append(
                r"\rowcolor{{gray!12}} {} & {} & {} & {} & {} & {} \\".format(
                    offset(r),
                    tt(r["name"]),
                    bits(f),
                    f["access"],
                    reset(f),
                    desc(r.get("description")) + extra,
                )
            )
        else:
            lines.append(
                r"\rowcolor{{gray!12}} {} & {} & & & & {} \\".format(
                    offset(r), tt(r["name"]), desc(r.get("description"))
                )
            )
            for f in fields:
                d = desc(f.get("description")) + (" Build parameter." if f.get("param") else "")
                lines.append(
                    r" & \quad {} & {} & {} & {} & {} \\".format(
                        tt(f["name"]), bits(f), f["access"], reset(f), d
                    )
                )
    lines.append(r"\end{longtable}")
    lines.append("}")
    return "\n".join(lines)


INTRO = r"""\chapter{Register maps}\label{app:regs}

This appendix lists every register of the three generated blocks.
The tables are produced from the YAML descriptions in \file{csr/} by a short script, so they match the generated RTL (\file{rtl/csr/*\_csr.sv}) and the host maps (\file{sw/hal/regmaps/*.py}).
All registers are 32 bits wide and are read and written at word-aligned byte offsets over AXI4-Lite.
A read or write of an offset with no register answers SLVERR, and a write to a read-only register is ignored.

\section{Address map of the NIC}\label{sec:regs-map}

\Cref{tab:regs-map} gives the host address map of \module{nic\_core}, which is a 32-bit AXI4-Lite space cut into 128 KB windows (\cref{ch:nic}).
Window 0 is shared by two halves of 64 KB, the register block and the DRP window of the SYSMONE4.
Windows 1 to 4 belong to port 0 and windows 5 to 8 to port 1.
Window 9 is the tick-to-trade block's, in the designs that have it (\cref{ch:t2t}), and window 10 reads port 0's retransmit ring, in designs with flows (\cref{sec:t2t-retx}).
A design without one of these answers DECERR in its window.
An address past the last window of a design answers DECERR.

\begin{table}[ht]
\centering
\caption{Host address map of the NIC (\file{rtl/nic/nic\_core.sv}, \file{docs/nic.md}).}\label{tab:regs-map}
\small
\begin{tabularx}{\textwidth}{@{}lllX@{}}
\toprule
Address & Window & Access & Contents \\
\midrule
\hex{00000} & 0, low half & rw & \module{nic\_csr}: the registers of \cref{sec:regs-nic}; the 1 KB block repeats up to \hex{10000} \\
\hex{10000} & 0, high half & rw & SYSMONE4 DRP: DRP register $n$ at $\hex{10000}+4n$, low 16 bits; repeats every 1 KB \\
\hex{20000} & 1, port 0 & r & receive ring data: slot $s$, word $k$ at $8(256s+k)$ \\
\hex{40000} & 2, port 0 & r & receive ring headers: slot $s$ at $16s$ \\
\hex{60000} & 3, port 0 & w & transmit ring data \\
\hex{80000} & 4, port 0 & w & transmit ring headers \\
\hex{A0000} & 5, port 1 & r & receive ring data \\
\hex{C0000} & 6, port 1 & r & receive ring headers \\
\hex{E0000} & 7, port 1 & w & transmit ring data \\
\hex{100000} & 8, port 1 & w & transmit ring headers \\
\hex{120000} & 9 & rw & tick-to-trade block (\module{t2t\_csr}, \cref{sec:regs-t2t}); the 512-byte block repeats through the window \\
\hex{140000} & 10 & r & port 0's retransmit ring (\cref{sec:t2t-retx}); the 32 KB ring repeats through the window, a write answers DECERR \\
\bottomrule
\end{tabularx}
\end{table}

Window $w$ starts at $w\times\hex{20000}$; port $p$'s ring windows are $w=1+4p$ (receive data), $2+4p$ (receive headers), $3+4p$ (transmit data) and $4+4p$ (transmit headers), as \texttt{sw.hal.nic.window} computes.
A ring has 64 slots of 2 KB.
A 64-bit data word or a 128-bit header is written 32 bits at a time, low lane first and top lane last, and the write lands with the top lane.

\section{Conventions}\label{sec:regs-conv}

The \emph{Acc} column uses the generator's access types.
\begin{description}[leftmargin=2.5em,style=nextline]
\item[\texttt{rw}] read and write; byte strobes are honoured.
\item[\texttt{ro}] read only; the value comes from hardware.
\item[\texttt{w1c}] reads the sticky value; writing a 1 clears that bit.
\item[\texttt{wo}] write only; reads return 0; each write pulses a one-cycle strobe.
\item[\texttt{const}] read only constant, either fixed or set by a build parameter.
\end{description}
\emph{Bits} are \texttt{msb:lsb} within the 32-bit word.
A register marked $+s\,i$, $i<n$ has $n$ copies, one per port or per table entry, $s$ bytes apart; copy $i$ is at the listed offset plus $s\cdot i$.
In the reset column, a plain number is decimal and a hex number is shown with its full width.
"""

SECTIONS = [
    (
        "nic",
        "sec:regs-nic",
        "NIC registers (\\texttt{csr/nic.yaml})",
        "The block decodes 10 address bits (1 KB) at the bottom of window 0. Register map version is read from \\reg{version}.",
    ),
    ("eth_ll", "sec:regs-ethll", "Bring-up design registers (\\texttt{csr/eth\\_ll.yaml})", ""),
    ("t2t", "sec:regs-t2t", "Tick-to-trade registers (\\texttt{csr/t2t.yaml})", ""),
]


def main() -> None:
    parts = [INTRO]
    for name, label, title, _note in SECTIONS:
        block = yaml.safe_load((root / "csr" / f"{name}.yaml").read_text())
        parts.append(f"\\section{{{title}}}\\label{{{label}}}\n")
        parts.append(esc(" ".join(block["description"].split())) + "\n")
        parts.append(
            "The block decodes {:d} address bits ({:d} bytes).\n".format(
                block["address_bits"], 2 ** block["address_bits"]
            )
        )
        parts.append(table(block) + "\n")
    out_path.write_text("\n".join(parts))


main()
