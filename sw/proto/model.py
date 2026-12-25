"""Protocol field model: the byte layout of every message, and field encode/decode.

`Protocol`, `Message` and `Field` describe a wire protocol. `tools/protogen` builds them from
`proto/*.yaml` and writes each protocol out as a SystemVerilog package of offsets and as a Python
module in `sw/proto/fields/`. Offsets count from the start of the message; for a message with a
type byte, the type is at offset 0 and the first field at offset 1. Integers are big-endian.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

Value = int | str | None


class Kind(StrEnum):
    """How a field's bytes encode its value."""

    UINT = "uint"  # unsigned binary integer, big-endian
    INT = "int"  # two's complement binary integer, big-endian
    ALPHA = "alpha"  # ASCII text, left-justified, padded with spaces on the right
    NUMERIC = "numeric"  # ASCII decimal digits, right-justified, padded with spaces on the left


class Status(StrEnum):
    """Whether a protocol's layouts have been checked against its specification."""

    UNVERIFIED = "unverified"
    VERIFIED = "verified"


@dataclass(frozen=True)
class Field:
    """`size` bytes at `offset` of a message."""

    name: str
    offset: int
    size: int
    kind: Kind
    none: int | None = None  # integer kinds: the raw (unsigned) bit pattern that means "no value"
    description: str = ""

    @property
    def end(self) -> int:
        return self.offset + self.size

    def decode(self, data: bytes) -> Value:
        """This field's value in a message's bytes; None for the "no value" pattern."""
        raw = data[self.offset : self.end]
        if len(raw) != self.size:
            raise ValueError(f"{self.name}: message too short ({len(data)} bytes)")
        if self.kind in (Kind.UINT, Kind.INT):
            bits = int.from_bytes(raw, "big")
            if self.none is not None and bits == self.none:
                return None
            return int.from_bytes(raw, "big", signed=self.kind is Kind.INT)
        text = raw.decode("ascii")
        if self.kind is Kind.ALPHA:
            return text.rstrip(" ")
        digits = text.lstrip(" ")
        if not digits.isdigit():
            raise ValueError(f"{self.name}: {text!r} is not a right-justified decimal number")
        return int(digits)

    def encode(self, value: Value) -> bytes:
        """The field's bytes for `value` (None only for a field with a "no value" pattern)."""
        if value is None:
            if self.none is None:
                raise ValueError(f"{self.name}: has no 'no value' encoding")
            return self.none.to_bytes(self.size, "big")
        if self.kind in (Kind.UINT, Kind.INT):
            if not isinstance(value, int):
                raise TypeError(f"{self.name}: {value!r} is not an integer")
            try:
                return value.to_bytes(self.size, "big", signed=self.kind is Kind.INT)
            except OverflowError:
                message = f"{self.name}: {value} does not fit in {self.size} bytes"
                raise ValueError(message) from None
        if self.kind is Kind.ALPHA:
            if not isinstance(value, str):
                raise TypeError(f"{self.name}: {value!r} is not text")
            text = value
            padded = text.ljust(self.size)
        else:
            if not isinstance(value, int) or value < 0:
                raise TypeError(f"{self.name}: {value!r} is not a non-negative integer")
            text = str(value)
            padded = text.rjust(self.size)
        if len(padded) > self.size or not text.isascii():
            raise ValueError(f"{self.name}: {value!r} does not fit in {self.size} ASCII bytes")
        return padded.encode("ascii")


@dataclass(frozen=True)
class Message:
    """One message layout. `type` is its type byte at offset 0, or None for a record without one
    (a header). A `variable` message carries a payload after its fixed fields."""

    name: str
    type: str | None
    fields: tuple[Field, ...]
    variable: bool = False
    description: str = ""

    @property
    def length(self) -> int:
        """Bytes of the fixed part, including the type byte."""
        if self.fields:
            return self.fields[-1].end
        return 1 if self.type is not None else 0

    def field(self, name: str) -> Field:
        for f in self.fields:
            if f.name == name:
                return f
        raise KeyError(f"{self.name} has no field {name!r}")

    def decode(self, data: bytes) -> dict[str, Value]:
        """Every field of the message in `data` (which starts at the message's first byte)."""
        if self.type is not None and data[:1] != self.type.encode("ascii"):
            raise ValueError(f"{self.name}: type byte is {data[:1]!r}, not {self.type!r}")
        return {f.name: f.decode(data) for f in self.fields}

    def encode(self, values: Mapping[str, Value], payload: bytes = b"") -> bytes:
        """The message's bytes from a value per field, plus `payload` for a variable message."""
        unknown = set(values) - {f.name for f in self.fields}
        if unknown:
            raise KeyError(f"{self.name} has no field(s) {sorted(unknown)}")
        missing = [f.name for f in self.fields if f.name not in values]
        if missing:
            raise KeyError(f"{self.name}: no value for {missing}")
        if payload and not self.variable:
            raise ValueError(f"{self.name} has no payload")
        head = self.type.encode("ascii") if self.type is not None else b""
        return head + b"".join(f.encode(values[f.name]) for f in self.fields) + payload


@dataclass(frozen=True)
class Tap:
    """A field the hot path reads from every typed message that has one of `fields` (a message has
    at most one of them; all are `size` bytes). `quantity` can be `quantity` in one message and
    `executed_quantity` in another, for example."""

    name: str
    fields: tuple[str, ...]
    size: int

    def field(self, message: Message) -> Field | None:
        """The message's field for this tap, or None if it has none."""
        for f in message.fields:
            if f.name in self.fields:
                return f
        return None


@dataclass(frozen=True)
class Protocol:
    """A protocol's message layouts, and whether they are checked against its specification.
    `taps` are the fields the RTL reads from each typed message (see `Tap`)."""

    name: str
    status: Status
    source: str
    messages: tuple[Message, ...]
    description: str = ""
    taps: tuple[Tap, ...] = ()

    def message(self, name: str) -> Message:
        for m in self.messages:
            if m.name == name:
                return m
        raise KeyError(f"{self.name} has no message {name!r}")

    def by_type(self, type_byte: str) -> Message:
        for m in self.messages:
            if m.type == type_byte:
                return m
        raise KeyError(f"{self.name} has no message of type {type_byte!r}")
