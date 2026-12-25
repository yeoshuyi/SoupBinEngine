"""SystemVerilog package of message offsets (`rtl/proto/<protocol>_pkg.sv`) from a `Protocol`.

For every message: `<MSG>_TYPE` (its type byte, if it has one), `<MSG>_LEN` (bytes of the fixed
part, type byte included) and, for every field, `<MSG>_<FIELD>_OFF` and `<MSG>_<FIELD>_SIZE` in
bytes from the start of the message. `VERIFIED` says whether the layouts have been checked against
the specification. Field taps and parsers take their offsets from here, never from literals.

With taps, the package also holds `byte_tap`'s parameters: one offset set per typed message in YAML
order (`TAP_TYPES[s]` is set s's type byte), then one set for any other type, which taps nothing.
`TAP_<NAME>` is a tap's field index, `TAP_WIDTHS` its size and `TAP_OFFS[s][i]` its offset in set s,
or 16'hffff where the message lacks it. Unused entries are 0, or 16'hffff in `TAP_OFFS`.
"""

from __future__ import annotations

import textwrap

from sw.proto.model import Message, Protocol, Status, Tap
from tools.protogen.model import ProtoError

INDENT = "    "

Constant = tuple[str, str, str]  # SystemVerilog type, name, value


def _comment(text: str, width: int) -> list[str]:
    return [f"// {line}" for line in textwrap.wrap(" ".join(text.split()), width)]


def message_constants(m: Message) -> list[Constant]:
    """The constants of one message, in package order."""
    prefix = m.name.upper()
    out: list[Constant] = []
    if m.type is not None:
        out.append(("logic [7:0]", f"{prefix}_TYPE", f"8'h{ord(m.type):02x}"))
    out.append(("int unsigned", f"{prefix}_LEN", str(m.length)))
    for f in m.fields:
        out.append(("int unsigned", f"{prefix}_{f.name.upper()}_OFF", str(f.offset)))
        out.append(("int unsigned", f"{prefix}_{f.name.upper()}_SIZE", str(f.size)))
    return out


TAP_SLOTS = 16  # byte_tap's packed tables hold 16 fields and 16 sets
ABSENT = "16'hffff"


def tap_offsets(protocol: Protocol) -> list[list[int | None]]:
    """The offset of every tap in every set (None where a message lacks it), the other-type set
    last."""
    sets = [m for m in protocol.messages if m.type is not None]
    rows: list[list[int | None]] = []
    for m in sets:
        row: list[int | None] = []
        for t in protocol.taps:
            f = t.field(m)
            row.append(None if f is None else f.offset)
        rows.append(row)
    rows.append([None] * len(protocol.taps))
    return rows


def _packed(values: list[str], fill: str, per_line: int, indent: str) -> list[str]:
    """A packed-array concatenation of `values` (entry 0 in the low bits), padded to 16 entries."""
    items = list(reversed(values + [fill] * (TAP_SLOTS - len(values))))
    chunks = [", ".join(items[i : i + per_line]) for i in range(0, len(items), per_line)]
    return [f"{indent}{c}," for c in chunks[:-1]] + [f"{indent}{chunks[-1]}"]


def _tap_lines(protocol: Protocol) -> list[str]:
    taps: tuple[Tap, ...] = protocol.taps
    types = [m.type for m in protocol.messages if m.type is not None]
    rows = tap_offsets(protocol)
    heading = (
        "byte_tap's parameters: an offset set per typed message (TAP_TYPES[s] is its type byte),"
        " then one for any other type, which taps nothing. TAP_OFFS[s][i] is tap i's offset in"
        f" set s, or {ABSENT} if the message lacks it."
    )
    lines = ["", *[f"{INDENT}{c}" for c in _comment(heading, 93)]]
    consts: list[Constant] = [
        ("int unsigned", "TAP_N", str(len(taps))),
        ("int unsigned", "TAP_SETS", str(len(rows))),
        *[("int unsigned", f"TAP_{t.name.upper()}", str(i)) for i, t in enumerate(taps)],
    ]
    names = [n for _, n, _ in consts] + ["TAP_TYPES", "TAP_WIDTHS", "TAP_OFFS"]
    clashes = sorted({n for n in names if names.count(n) > 1})
    if clashes:
        raise ProtoError(f"tap constant name(s) {clashes} clash in the generated package")
    width = max(len(name) for _, name, _ in consts)
    lines += [f"{INDENT}localparam int unsigned {n:<{width}} = {v};" for _, n, v in consts]
    inner = INDENT * 2
    lines.append(f"{INDENT}localparam logic [15:0][7:0] TAP_TYPES = {{")
    lines += _packed([f"8'h{ord(t):02x}" for t in types], "8'h00", 8, inner)
    lines.append(f"{INDENT}}};")
    lines.append(f"{INDENT}localparam logic [15:0][3:0] TAP_WIDTHS = {{")
    lines += _packed([f"4'd{t.size}" for t in taps], "4'd0", 8, inner)
    lines.append(f"{INDENT}}};")
    lines.append(f"{INDENT}localparam logic [15:0][15:0][15:0] TAP_OFFS = {{")
    sets = [[ABSENT if o is None else f"16'd{o}" for o in row] for row in rows]
    sets += [[]] * (TAP_SLOTS - len(sets))
    for s, row in reversed(list(enumerate(sets))):
        lines.append(f"{inner}// set {s}" + (f": {types[s]!r}" if s < len(types) else ""))
        body = _packed(row, ABSENT, 8, inner + INDENT)
        lines += [f"{inner}{{", *body, f"{inner}}}" + ("," if s else "")]
    lines.append(f"{INDENT}}};")
    return lines


def _group(heading: str, consts: list[Constant]) -> list[str]:
    kind_width = max(len(kind) for kind, _, _ in consts)
    name_width = max(len(name) for _, name, _ in consts)
    lines = ["", *[f"{INDENT}{c}" for c in _comment(heading, 93)]]
    for kind, name, value in consts:
        lines.append(f"{INDENT}localparam {kind:<{kind_width}} {name:<{name_width}} = {value};")
    return lines


def generate(protocol: Protocol, source: str) -> str:
    """The SystemVerilog source of `<protocol>_pkg`."""
    verified = protocol.status is Status.VERIFIED
    flag: Constant = ("bit", "VERIFIED", "1'b1" if verified else "1'b0")
    groups = [("1 once the layouts are checked against the specification.", [flag])]
    for m in protocol.messages:
        heading = m.name + (f" (type {m.type!r})" if m.type is not None else "")
        if m.variable:
            heading += ", fixed part; a payload follows"
        groups.append((f"{heading}: {m.description}", message_constants(m)))
    names = [name for _, consts in groups for _, name, _ in consts]
    clashes = sorted({n for n in names if names.count(n) > 1})
    if clashes:
        raise ProtoError(f"{source}: constant name(s) {clashes} clash in the generated package")
    if verified:
        status = f"Status: verified against {protocol.source}."
    else:
        status = f"Status: unverified; to be checked against {protocol.source}."
    lines = [
        f"// Generated by tools/protogen from {source};",
        "// do not edit (run `make gen`).",
        "//",
        *_comment(protocol.description, 97),
        *_comment(status, 97),
        "// Offsets are bytes from the start of a message (a typed message has its type byte",
        "// at 0); integers are big-endian.",
        "",
        f"package {protocol.name}_pkg;",
    ]
    for heading, consts in groups:
        lines += _group(heading, consts)
    if protocol.taps:
        lines += _tap_lines(protocol)
    lines += ["", "endpackage", ""]
    return "\n".join(lines)
