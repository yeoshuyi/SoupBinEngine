"""Generate the field tables and byte diagrams of ch05 from the protocol layouts."""

import sys
from pathlib import Path
from typing import Any

root = Path(__file__).resolve().parents[3]  # the repository
sys.path.insert(0, str(root))
out = root / "docs/handbook/figures"

from sw.proto.fields import moldudp64, sgx_titan_itch, sgx_titan_ouch, soupbintcp  # noqa: E402

PROTOS = {
    "mold": moldudp64.PROTOCOL,
    "itch": sgx_titan_itch.PROTOCOL,
    "ouch": sgx_titan_ouch.PROTOCOL,
    "soup": soupbintcp.PROTOCOL,
}


def esc(s: str) -> str:
    for a, b in (
        ("\\", "\\textbackslash{}"),
        ("_", "\\_"),
        ("&", "\\&"),
        ("%", "\\%"),
        ("#", "\\#"),
    ):
        s = s.replace(a, b)
    return s


def units(m: Any) -> list[tuple[str, int, int, str]]:
    """(name, offset, size, kind) pieces of the message, type byte first."""
    items: list[tuple[str, int, int, str]] = []
    if m.type is not None:
        items.append(("type", 0, 1, "char"))
    for f in m.fields:
        items.append((f.name, f.offset, f.size, f.kind.value))
    return items


def table(key: str, m: Any, caption: str) -> str:
    rows = []
    if m.type is not None:
        rows.append(f"0 & 1 & char & type & \\texttt{{'{m.type}'}} \\\\")
    for f in m.fields:
        d = esc(f.description) if f.description else ""
        if f.none is not None:
            d = (d + " " if d else "") + f"No value: \\texttt{{0x{f.none:08X}}}."
        rows.append(
            f"{f.offset} & {f.size} & {f.kind.value} & \\texttt{{{esc(f.name)}}} & {d} \\\\"
        )
    label = f"tab:mkt-{key}-{m.name.replace('_', '-')}"
    body = "\n".join(rows)
    cols = ">{\\footnotesize}r>{\\footnotesize}r>{\\footnotesize}l>{\\footnotesize}l>{\\footnotesize}p{6.3cm}"
    head = "\\toprule Offset & Bytes & Kind & Field & Notes \\\\ \\midrule\n"
    if len(rows) > 13:
        return (
            f"\\begin{{longtable}}{{{cols}}}\n"
            f"\\caption{{{caption}}}\\label{{{label}}}\\\\\n"
            f"{head}\\endfirsthead\n{head}\\endhead\n\\bottomrule\n\\endfoot\n"
            f"{body}\n\\end{{longtable}}\n"
        )
    return (
        "\\begin{table}[H]\n\\centering\n"
        f"\\caption{{{caption}}}\\label{{{label}}}\n"
        f"\\begin{{tabular}}{{{cols}}}\n{head}{body}\n\\bottomrule\n\\end{{tabular}}\n\\end{{table}}\n"
    )


def label(name: str, width: int) -> str:
    if width <= 2:
        return "\\scriptsize\\shortstack{" + "\\\\".join(esc(w) for w in name.split("_")) + "}"
    return "\\footnotesize " + esc(name.replace("_", " "))


def diagram(m: Any, per_row: int = 8) -> str:
    cells = []  # (row, col, width, text)
    for name, off, size, _kind in units(m):
        pos, left = off, size
        first = True
        while left > 0:
            row, col = divmod(pos, per_row)
            w = min(left, per_row - col)
            text = (
                label(name, w)
                if first
                else "\\scriptsize\\textit{" + esc(name.replace("_", " ")) + "}"
                if w > 2
                else "\\scriptsize\\ldots"
            )
            cells.append((row, col, w, text))
            pos += w
            left -= w
            first = False
    rows = max(c[0] for c in cells) + 1
    lines = [
        f"\\begin{{bytefield}}[bitwidth=1.45cm,bitheight=0.9cm,endianness=big]{{{per_row + 1}}}",
        "\\bitbox[]{1}{} "
        + " ".join(f"\\bitbox[]{{1}}{{\\tiny {i}}}" for i in range(per_row))
        + "\\\\",
    ]
    for r in range(rows):
        parts = [f"\\bitbox[]{{1}}{{\\tiny {r * per_row}}}"]
        col = 0
        for _row, c, w, text in sorted(x for x in cells if x[0] == r):
            if c > col:
                parts.append(f"\\bitbox[]{{{c - col}}}{{}}")
            parts.append(f"\\bitbox{{{w}}}{{{text}}}")
            col = c + w
        if col < per_row:
            parts.append(f"\\bitbox[]{{{per_row - col}}}{{}}")
        lines.append(" ".join(parts) + ("\\\\" if r < rows - 1 else ""))
    lines.append("\\end{bytefield}")
    return "\n".join(lines) + "\n"


def write(name: str, text: str) -> None:
    (out / name).write_text(text)


for key, p in PROTOS.items():
    for m in p.messages:
        cap = f"{esc(p.name)}, message \\texttt{{{esc(m.name)}}}" + (
            f" (type \\texttt{{'{m.type}'}}, {m.length} bytes)"
            if m.type
            else f" ({m.length} bytes fixed)"
        )
        write(f"ch05-t-{key}-{m.name.replace('_', '-')}.tex", table(key, m, cap))
        if m.fields:
            write(f"ch05-f-{key}-{m.name.replace('_', '-')}.tex", diagram(m))
print(sorted(p.name for p in out.glob("ch05-*")))
