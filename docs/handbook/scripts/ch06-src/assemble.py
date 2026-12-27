"""Assemble chapters/ch06.tex from ch06.tmpl and figures/ from figsrc/."""

import re
from pathlib import Path

root = Path(__file__).resolve().parents[4]  # the repository
hb = root / "docs/handbook"
here = Path(__file__).parent


def fix_us(text: str) -> str:
    def sub(m: re.Match[str]) -> str:
        arg = re.sub(r"(?<!\\)_", r"\\_", m.group(2))
        arg = arg.replace("\\_\\allowbreak{}", "\\_").replace("\\_", "\\_\\allowbreak{}")
        arg = arg.replace("/", "/\\allowbreak{}")
        return m.group(1) + "{" + arg + "}"

    return re.sub(r"(\\(?:module|sig|file|reg|cmd|texttt))\{([^{}]*)\}", sub, text)


def listing(line: str) -> str:
    _, path, ranges, lang, label, caption = line.strip().strip("@").split("|", 5)
    src = (root / path).read_text().splitlines()
    out = []
    for i, rg in enumerate(ranges.split(",")):
        a, b = map(int, rg.split("-"))
        if i:
            out.append("    // ...")
        out.extend(src[a - 1 : b])
    short = re.sub(
        r"\\(?:module|sig|reg|file|cmd)\{([^{}]*)\}",
        lambda m_: re.sub(r"(?<!\\)_", r"\\_", m_.group(1)),
        caption,
    )
    short = short.replace("\\texttt{", "{")
    return (
        "\\begin{{lstlisting}}[language={},caption={{[{}]{} (\\file{{{}}})}},label={}]\n".format(
            lang, short, caption, path.replace("_", r"\_"), label
        )
        + "\n".join(out)
        + "\n\\end{lstlisting}"
    )


def process(text: str) -> str:
    lines = []
    for ln in text.splitlines():
        if ln.startswith("@@LST|"):
            lines.append(fix_us(listing(ln)))
        elif ln.startswith("@@RAW|"):
            lines.append(ln.removeprefix("@@RAW|"))  # no break points added to its names
        else:
            lines.append(fix_us(ln))
    return "\n".join(lines) + "\n"


for f in (here / "figsrc").glob("*.tex"):
    (hb / "figures" / f.name).write_text(fix_us(f.read_text()))
(hb / "chapters/ch06.tex").write_text(process((here / "ch06.tmpl").read_text()))
