"""Load and check a register block description (`csr/<block>.yaml`).

Format (byte offsets; bits are [msb, lsb], or one bit number):

    block: eth_ll
    description: Bring-up design registers.
    address_bits: 8
    registers:
      - name: ctrl
        offset: 0x10
        description: Control.
        fields:
          - {name: gen_enable, bits: [1, 0], access: rw, reset: 0, description: ...}
      - name: rx_ok
        offset: 0x24
        count: 2          # copies, one per port
        stride: 0x10
        fields:
          - {name: value, bits: [31, 0], access: ro}

Access types are those of `sw.hal.csr.Access`. A `const` field may set `param: true` to become a
module parameter with `reset` as its default. A register may set `strobe: true` to give the RTL a
`<name>_wr` pulse on every write, as a register with wo fields always has: the logic behind an rw
register can then tell a write of the same value from no write.
"""

from __future__ import annotations

import keyword
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from sw.hal.csr import WORD_BITS, WORD_BYTES, Access, Block, Field, Register

_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_BLOCK_KEYS = {"block", "description", "address_bits", "registers"}
_REGISTER_KEYS = {"name", "offset", "count", "stride", "description", "fields", "strobe"}
_FIELD_KEYS = {"name", "bits", "access", "reset", "param", "description"}
# Arguments of `CsrBlock.update(register, index, **fields)`: a field with one of these names, or a
# Python keyword, could not be passed to it.
_RESERVED_FIELDS = frozenset({"self", "register", "index"})
MIN_ADDRESS_BITS = 4
MAX_ADDRESS_BITS = 16


class CsrError(ValueError):
    """The description is malformed; the message says where."""


def _check_keys(where: str, data: Mapping[str, Any], allowed: set[str], required: set[str]) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise CsrError(f"{where}: unknown key(s) {sorted(unknown)}")
    missing = required - set(data)
    if missing:
        raise CsrError(f"{where}: missing key(s) {sorted(missing)}")


def _name(where: str, value: Any) -> str:
    if not isinstance(value, str) or not _NAME.match(value):
        raise CsrError(f"{where}: name {value!r} must be lower case letters, digits and _")
    return value


def _int(where: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CsrError(f"{where}: {value!r} is not an integer")
    return value


def _bits(where: str, value: Any) -> tuple[int, int]:
    """(lsb, width) from [msb, lsb] or a single bit number."""
    if isinstance(value, int) and not isinstance(value, bool):
        msb = lsb = value
    elif isinstance(value, list) and len(value) == 2:
        msb, lsb = (_int(where, v) for v in value)
    else:
        raise CsrError(f"{where}: bits must be [msb, lsb] or one bit number, not {value!r}")
    if not 0 <= lsb <= msb < WORD_BITS:
        raise CsrError(f"{where}: bits [{msb}, {lsb}] are not within [{WORD_BITS - 1}, 0]")
    return lsb, msb - lsb + 1


def _field(where: str, data: Any) -> Field:
    if not isinstance(data, dict):
        raise CsrError(f"{where}: a field must be a mapping")
    _check_keys(where, data, _FIELD_KEYS, {"name", "bits", "access"})
    name = _name(where, data["name"])
    where = f"{where} ({name})"
    if name in _RESERVED_FIELDS or keyword.iskeyword(name):
        raise CsrError(f"{where}: field name {name!r} is reserved by the host register API")
    lsb, width = _bits(where, data["bits"])
    try:
        access = Access(data["access"])
    except ValueError:
        choices = ", ".join(a.value for a in Access)
        raise CsrError(f"{where}: access {data['access']!r} is not one of {choices}") from None
    reset = _int(where, data.get("reset", 0))
    if reset and access not in (Access.RW, Access.CONST):
        raise CsrError(f"{where}: only rw and const fields have a reset value")
    if not 0 <= reset < 1 << width:
        raise CsrError(f"{where}: reset {reset:#x} does not fit in {width} bits")
    param = data.get("param", False)
    if not isinstance(param, bool):
        raise CsrError(f"{where}: param must be true or false")
    if param and access is not Access.CONST:
        raise CsrError(f"{where}: only const fields can be parameters")
    return Field(name, lsb, width, access, reset, param, str(data.get("description", "")))


def _register(where: str, data: Any, address_bits: int) -> Register:
    if not isinstance(data, dict):
        raise CsrError(f"{where}: a register must be a mapping")
    _check_keys(where, data, _REGISTER_KEYS, {"name", "offset", "fields"})
    name = _name(where, data["name"])
    where = f"{where} ({name})"
    offset = _int(where, data["offset"])
    count = _int(where, data.get("count", 1))
    stride = _int(where, data.get("stride", WORD_BYTES if count > 1 else 0))
    if offset < 0:
        raise CsrError(f"{where}: offset {offset} is negative")
    if offset % WORD_BYTES or stride % WORD_BYTES:
        raise CsrError(f"{where}: offset and stride must be multiples of {WORD_BYTES}")
    if count < 1 or (count > 1 and stride < WORD_BYTES):
        raise CsrError(f"{where}: count must be >= 1, and stride >= {WORD_BYTES} for copies")
    if offset + (count - 1) * stride + WORD_BYTES > 1 << address_bits:
        raise CsrError(f"{where}: does not fit in {address_bits} address bits")
    raw_fields = data["fields"]
    if not isinstance(raw_fields, list) or not raw_fields:
        raise CsrError(f"{where}: fields must be a non-empty list")
    fields = tuple(_field(f"{where} field {i}", f) for i, f in enumerate(raw_fields))
    used = 0
    for f in fields:
        if used & f.mask:
            raise CsrError(f"{where}: field {f.name} overlaps another field")
        used |= f.mask
    names = [f.name for f in fields]
    if len(set(names)) != len(names):
        raise CsrError(f"{where}: duplicate field names")
    strobe = data.get("strobe", False)
    if not isinstance(strobe, bool):
        raise CsrError(f"{where}: strobe must be true or false")
    if strobe and not any(f.access in (Access.RW, Access.W1C, Access.WO) for f in fields):
        raise CsrError(f"{where}: strobe on a register software cannot write")
    description = str(data.get("description", ""))
    return Register(name, offset, fields, count, stride, description, strobe)


def parse(data: Any, source: str = "<yaml>") -> Block:
    """A checked `Block` from the parsed YAML of one block."""
    if not isinstance(data, dict):
        raise CsrError(f"{source}: the top level must be a mapping")
    _check_keys(source, data, _BLOCK_KEYS, {"block", "address_bits", "registers"})
    name = _name(source, data["block"])
    address_bits = _int(source, data["address_bits"])
    if not MIN_ADDRESS_BITS <= address_bits <= MAX_ADDRESS_BITS:
        raise CsrError(f"{source}: address_bits must be {MIN_ADDRESS_BITS}..{MAX_ADDRESS_BITS}")
    raw = data["registers"]
    if not isinstance(raw, list) or not raw:
        raise CsrError(f"{source}: registers must be a non-empty list")
    registers = tuple(
        _register(f"{source} register {i}", r, address_bits) for i, r in enumerate(raw)
    )
    seen: dict[int, str] = {}
    for r in registers:
        for i in range(r.count):
            address = r.address(i)
            if address in seen:
                raise CsrError(f"{source}: {r.name} and {seen[address]} share {address:#x}")
            seen[address] = r.name
    names = [r.name for r in registers]
    if len(set(names)) != len(names):
        raise CsrError(f"{source}: duplicate register names")
    return Block(name, address_bits, registers, str(data.get("description", "")))


def load(path: Path) -> Block:
    """A checked `Block` from `path`; the file name must be the block name."""
    block = parse(yaml.safe_load(path.read_text()), str(path))
    if path.stem != block.name:
        raise CsrError(f"{path}: block {block.name!r} must be in {block.name}.yaml")
    return block
