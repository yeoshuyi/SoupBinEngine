"""Load and check a protocol description (`proto/<protocol>.yaml`).

Format (byte offsets from the start of the message; a typed message has its type byte at 0):

    protocol: sgx_titan_itch
    description: What the protocol carries.
    status: unverified        # or verified, once checked against `source`
    source: The specification (document, version) the layouts come from or are checked against.
    messages:
      - name: add_order
        type: A               # optional: the type byte at offset 0
        variable: false       # optional: true if a payload follows the fixed fields
        description: ...
        fields:
          - {name: order_book_id, offset: 13, size: 4, kind: uint, description: ...}
          - {name: price, offset: 30, size: 4, kind: int, none: 0x80000000}
    taps:                     # optional: the fields the RTL reads from each typed message
      - {name: price, fields: [price, trade_price]}

A tap names, for each typed message, the one field it reads there (or none). The fields of a tap
have one size, at most 8 bytes. There are at most 16 taps, and at most 15 typed messages when
there are taps (each typed message is an offset set, and one more set is for any other type).

Fields must cover the message with no gaps or overlaps, in order, so every byte of a layout is
accounted for (name unknown bytes `reserved_<n>`). Kinds are those of `sw.proto.model.Kind`;
`none` is the raw bit pattern that means "no value".
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from sw.proto.model import Field, Kind, Message, Protocol, Status, Tap

_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_PROTOCOL_KEYS = {"protocol", "description", "status", "source", "messages", "taps"}
_MESSAGE_KEYS = {"name", "type", "variable", "description", "fields"}
_FIELD_KEYS = {"name", "offset", "size", "kind", "none", "description"}
_TAP_KEYS = {"name", "fields"}
MAX_INT_BYTES = 8
MAX_TAPS = 16  # byte_tap: fields and offset sets


class ProtoError(ValueError):
    """The description is malformed; the message says where."""


def _check_keys(where: str, data: Mapping[str, Any], allowed: set[str], required: set[str]) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise ProtoError(f"{where}: unknown key(s) {sorted(unknown)}")
    missing = required - set(data)
    if missing:
        raise ProtoError(f"{where}: missing key(s) {sorted(missing)}")


def _name(where: str, value: Any) -> str:
    if not isinstance(value, str) or not _NAME.match(value):
        raise ProtoError(f"{where}: name {value!r} must be lower case letters, digits and _")
    return value


def _int(where: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtoError(f"{where}: {value!r} is not an integer")
    return value


def _field(where: str, data: Any) -> Field:
    if not isinstance(data, dict):
        raise ProtoError(f"{where}: a field must be a mapping")
    _check_keys(where, data, _FIELD_KEYS, {"name", "offset", "size", "kind"})
    name = _name(where, data["name"])
    where = f"{where} ({name})"
    offset = _int(where, data["offset"])
    size = _int(where, data["size"])
    if size < 1:
        raise ProtoError(f"{where}: size must be at least 1")
    try:
        kind = Kind(data["kind"])
    except ValueError:
        choices = ", ".join(k.value for k in Kind)
        raise ProtoError(f"{where}: kind {data['kind']!r} is not one of {choices}") from None
    if kind in (Kind.UINT, Kind.INT) and size > MAX_INT_BYTES:
        raise ProtoError(f"{where}: integers are at most {MAX_INT_BYTES} bytes")
    none = data.get("none")
    if none is not None:
        none = _int(where, none)
        if kind not in (Kind.UINT, Kind.INT):
            raise ProtoError(f"{where}: only integer fields have a 'none' pattern")
        if not 0 <= none < 1 << (8 * size):
            raise ProtoError(f"{where}: none {none:#x} does not fit in {size} bytes")
    return Field(name, offset, size, kind, none, str(data.get("description", "")))


def _message(where: str, data: Any) -> Message:
    if not isinstance(data, dict):
        raise ProtoError(f"{where}: a message must be a mapping")
    _check_keys(where, data, _MESSAGE_KEYS, {"name", "fields"})
    name = _name(where, data["name"])
    where = f"{where} ({name})"
    type_byte = data.get("type")
    if type_byte is not None and (
        not isinstance(type_byte, str) or len(type_byte) != 1 or not type_byte.isprintable()
    ):
        raise ProtoError(f"{where}: type must be one printable character, not {type_byte!r}")
    variable = data.get("variable", False)
    if not isinstance(variable, bool):
        raise ProtoError(f"{where}: variable must be true or false")
    raw = data["fields"]
    if not isinstance(raw, list):
        raise ProtoError(f"{where}: fields must be a list")
    fields = tuple(_field(f"{where} field {i}", f) for i, f in enumerate(raw))
    expected = 1 if type_byte is not None else 0
    for f in fields:
        if f.offset != expected:
            gap = "a gap before" if f.offset > expected else "an overlap at"
            raise ProtoError(f"{where}: {gap} {f.name} (offset {f.offset}, expected {expected})")
        expected = f.end
    names = [f.name for f in fields]
    if len(set(names)) != len(names):
        raise ProtoError(f"{where}: duplicate field names")
    if not fields and type_byte is None:
        raise ProtoError(f"{where}: a record without a type byte needs fields")
    return Message(name, type_byte, fields, variable, str(data.get("description", "")))


def _tap(where: str, data: Any, messages: tuple[Message, ...]) -> Tap:
    if not isinstance(data, dict):
        raise ProtoError(f"{where}: a tap must be a mapping")
    _check_keys(where, data, _TAP_KEYS, _TAP_KEYS)
    name = _name(where, data["name"])
    where = f"{where} ({name})"
    raw = data["fields"]
    if not isinstance(raw, list) or not raw:
        raise ProtoError(f"{where}: fields must be a non-empty list of field names")
    names = tuple(_name(where, f) for f in raw)
    typed = [m for m in messages if m.type is not None]
    sizes: set[int] = set()
    for field_name in names:
        found = [f for m in typed for f in m.fields if f.name == field_name]
        if not found:
            raise ProtoError(f"{where}: no typed message has a field {field_name!r}")
        sizes |= {f.size for f in found}
    for m in typed:
        if sum(f.name in names for f in m.fields) > 1:
            raise ProtoError(f"{where}: {m.name} has more than one of its fields")
    if len(sizes) != 1 or max(sizes) > MAX_INT_BYTES:
        raise ProtoError(f"{where}: its fields must share one size of at most {MAX_INT_BYTES}")
    return Tap(name, names, sizes.pop())


def _taps(source: str, raw: Any, messages: tuple[Message, ...]) -> tuple[Tap, ...]:
    if not isinstance(raw, list) or not raw:
        raise ProtoError(f"{source}: taps must be a non-empty list")
    taps = tuple(_tap(f"{source} tap {i}", t, messages) for i, t in enumerate(raw))
    if len({t.name for t in taps}) != len(taps):
        raise ProtoError(f"{source}: duplicate tap names")
    if len(taps) > MAX_TAPS:
        raise ProtoError(f"{source}: at most {MAX_TAPS} taps")
    if sum(m.type is not None for m in messages) >= MAX_TAPS:
        raise ProtoError(f"{source}: taps allow at most {MAX_TAPS - 1} typed messages")
    return taps


def parse(data: Any, source: str = "<yaml>") -> Protocol:
    """A checked `Protocol` from the parsed YAML of one protocol."""
    if not isinstance(data, dict):
        raise ProtoError(f"{source}: the top level must be a mapping")
    _check_keys(source, data, _PROTOCOL_KEYS, {"protocol", "status", "source", "messages"})
    name = _name(source, data["protocol"])
    try:
        status = Status(data["status"])
    except ValueError:
        choices = ", ".join(s.value for s in Status)
        raise ProtoError(f"{source}: status {data['status']!r} is not one of {choices}") from None
    spec = data["source"]
    if not isinstance(spec, str) or not spec.strip():
        raise ProtoError(f"{source}: source must name the specification")
    raw = data["messages"]
    if not isinstance(raw, list) or not raw:
        raise ProtoError(f"{source}: messages must be a non-empty list")
    messages = tuple(_message(f"{source} message {i}", m) for i, m in enumerate(raw))
    names = [m.name for m in messages]
    if len(set(names)) != len(names):
        raise ProtoError(f"{source}: duplicate message names")
    types = [m.type for m in messages if m.type is not None]
    if len(set(types)) != len(types):
        raise ProtoError(f"{source}: two messages share a type byte")
    description = str(data.get("description", ""))
    taps = _taps(source, data["taps"], messages) if "taps" in data else ()
    return Protocol(name, status, " ".join(spec.split()), messages, description, taps)


def load(path: Path) -> Protocol:
    """A checked `Protocol` from `path`; the file name must be the protocol name."""
    protocol = parse(yaml.safe_load(path.read_text()), str(path))
    if path.stem != protocol.name:
        raise ProtoError(f"{path}: protocol {protocol.name!r} must be in {protocol.name}.yaml")
    return protocol
