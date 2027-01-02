"""COBOL copybooks and the record fields they describe: the part that adapters share.

`parse_copybook()` turns a copybook's text into a `Copybook`: its fields with their
offset, length and type. `decode_field()` / `decode_record()` read values from a
record's bytes and `encode_record()` writes them. Nothing here opens a file or a
connection, and nothing is executed.

Supported: `PIC X`, `PIC 9` and `S9` with an implied decimal point (`V`), stored as
zoned decimal (`DISPLAY`, the sign overpunched on the last digit), binary (`COMP`,
`COMP-4`, `BINARY`) or packed decimal (`COMP-3`, `PACKED-DECIMAL`), plus groups and
a fixed `OCCURS`. Anything else that could change the layout (`REDEFINES`,
`OCCURS DEPENDING ON`, `SYNCHRONIZED`, ...) is refused with the line it is on: a
guess would shift every field after it.

Numbers never pass through a float: whole numbers are `int`, and a picture with
decimals gives a `Decimal`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

Kind = Literal["text", "zoned", "packed", "binary", "group"]

MAX_DIGITS = 31  # Enterprise COBOL with ARITH(EXTEND)
MAX_BINARY_DIGITS = 18
_POSITIVE_SIGNS = frozenset((0xA, 0xC, 0xE, 0xF))
_NEGATIVE_SIGNS = frozenset((0xB, 0xD))
# What the overpunched EBCDIC digits +0..+9 and -0..-9 become once a file is converted to ASCII.
_ASCII_POSITIVE = "{ABCDEFGHI"
_ASCII_NEGATIVE = "}JKLMNOPQR"
# -0..-9 as COBOL compilers on PCs and Unix (GnuCOBOL, Micro Focus) write them. Read, never written.
_ASCII_NATIVE_NEGATIVE = "pqrstuvwxy"

_USAGES: dict[str, Kind | None] = {
    "DISPLAY": None,  # text or zoned, depending on the picture
    "COMP": "binary",
    "COMPUTATIONAL": "binary",
    "COMP-4": "binary",
    "COMPUTATIONAL-4": "binary",
    "BINARY": "binary",
    "COMP-3": "packed",
    "COMPUTATIONAL-3": "packed",
    "PACKED-DECIMAL": "packed",
}
_CLAUSE_WORDS = {
    "REDEFINES", "PIC", "PICTURE", "USAGE", "OCCURS", "VALUE", "VALUES", "SIGN", "LEADING", "TRAILING", "SEPARATE",
    "SYNC", "SYNCHRONIZED", "JUST", "JUSTIFIED", "BLANK", "GLOBAL", "EXTERNAL", "RENAMES", "INDEX", "POINTER",
    "COMP-1", "COMP-2", "COMP-5", "COMPUTATIONAL-1", "COMPUTATIONAL-2", "COMPUTATIONAL-5", "DISPLAY-1", "NATIONAL",
    *_USAGES,
}
_LISTING_DIRECTIVES = {"EJECT", "SKIP1", "SKIP2", "SKIP3"}

_NAME = re.compile(r"[A-Z0-9][A-Z0-9_-]*", re.IGNORECASE)
_PIC_TEXT = re.compile(r"(?:X(?:\(\d{1,9}\))?)+")
_PIC_NUMBER = re.compile(r"(S?)((?:9(?:\(\d{1,9}\))?)*)(?:V((?:9(?:\(\d{1,9}\))?)*))?")
_PIC_SYMBOL = re.compile(r"[X9](?:\((\d+)\))?")
# A level number left of column 8 means the text isn't in the fixed (card) format.
_FREE_FORMAT_ENTRY = re.compile(r"\s{0,6}\d{1,2}\s+[A-Za-z]")
_TOKEN = re.compile(
    r"""(?P<space>\s+|[,;](?=\s|$))
      | (?P<literal>[A-Za-z]{0,2}(?:'(?:[^']|'')*'|"(?:[^"]|"")*"))
      | (?P<end>\.(?=\s|$))
      | (?P<word>[^\s'"]+?(?=[.,;]?(?:\s|$)|['"]))""",
    re.VERBOSE,
)


class CopybookError(ValueError):
    """The copybook can't be used: it is malformed, or uses something unsupported."""


class FieldValueError(ValueError):
    """Bytes that aren't a valid value of their field, or a value that doesn't fit it.

    The message never contains the value."""


@dataclass(frozen=True)
class CopybookField:
    """One field. With `occurs`, `length` is the length of a single occurrence. A `group`
    is a repeated group: `fields` describes one occurrence, with offsets from its start."""

    name: str
    kind: Kind
    offset: int
    length: int
    picture: str = ""
    digits: int = 0
    scale: int = 0
    signed: bool = False
    occurs: int | None = None
    fields: tuple[CopybookField, ...] = ()


@dataclass(frozen=True)
class Copybook:
    name: str
    length: int
    fields: tuple[CopybookField, ...]


# --- parsing ------------------------------------------------------------------


@dataclass
class _Item:
    level: int
    name: str | None  # None for FILLER
    line: int
    picture: str = ""
    usage: str | None = None
    occurs: int | None = None
    children: list[_Item] = field(default_factory=list)
    described: CopybookField | None = None  # an elementary item's type, offset 0


def _error(line: int, message: str) -> CopybookError:
    return CopybookError(f"Copybook line {line}: {message}")


def _code_lines(text: str) -> list[tuple[int, str]]:
    """The copybook's code with its line numbers: no comments, and for the fixed format
    no sequence area (columns 1-6) or identification area (columns 73-80)."""
    lines = [(n, line.expandtabs(8).rstrip()) for n, line in enumerate(text.splitlines(), start=1)]
    lines = [(n, line) for n, line in lines if line and not line.lstrip().startswith("*")]
    free = any(_FREE_FORMAT_ENTRY.match(line) for _, line in lines)
    code: list[tuple[int, str]] = []
    for n, line in lines:
        if not free:
            indicator = line[6:7]
            if indicator in ("*", "/", "D", "d"):  # comments, and debugging lines, which are off by default
                continue
            if indicator == "-":
                raise _error(n, "continuation lines aren't supported; put the entry on lines of its own.")
            if indicator.strip():
                raise _error(n, f"unexpected '{indicator}' in column 7.")
            if re.fullmatch(r"[\w-]{2}", line[71:73]):
                raise _error(n, "the text runs past column 72, where COBOL's fixed format cuts it off.")
            line = line[7:72]
        code.append((n, line))
    return code


def _entries(text: str) -> list[list[tuple[str, int]]]:
    """The copybook's entries, each a list of (token, line) without its final period."""
    entries: list[list[tuple[str, int]]] = []
    current: list[tuple[str, int]] = []
    for n, line in _code_lines(text):
        if line.strip().rstrip(".").upper() in _LISTING_DIRECTIVES:
            continue
        pos = 0
        while pos < len(line):
            if line.startswith("*>", pos):
                break
            match = _TOKEN.match(line, pos)
            if match is None:
                raise _error(n, "a quoted literal isn't closed on the same line.")
            pos = match.end()
            if match.lastgroup == "end":
                if current:
                    entries.append(current)
                current = []
            elif match.lastgroup != "space":
                current.append((match.group(), n))
    if current:
        raise _error(current[0][1], "the entry doesn't end with a period.")
    return entries


class _Tokens:
    def __init__(self, tokens: list[tuple[str, int]], start: int):
        self._tokens = tokens
        self._pos = start

    def peek(self) -> str:
        return self._tokens[self._pos][0].upper() if self._pos < len(self._tokens) else ""

    @property
    def line(self) -> int:
        return self._tokens[min(self._pos, len(self._tokens) - 1)][1]

    def take(self) -> str:
        word = self.peek()
        self._pos += 1
        return word

    def skip(self, *words: str) -> None:
        if self.peek() in words:
            self._pos += 1


def _parse_entry(tokens: list[tuple[str, int]]) -> _Item | None:
    """One data description entry, or None for a level 88 condition name, which has no storage."""
    first, line = tokens[0]
    if first.upper() == "COPY":
        raise _error(line, "COPY isn't expanded; paste the other copybook in its place.")
    if not re.fullmatch(r"\d{1,2}", first):
        raise _error(line, f"expected a level number, found '{first}'.")
    level = int(first)
    if level == 88:
        return None
    if level == 66:
        raise _error(line, "RENAMES (level 66) isn't supported.")
    if not 1 <= level <= 49:
        raise _error(line, f"level {level} isn't supported; a record uses levels 01 to 49.")

    name: str | None = None
    start = 1
    if len(tokens) > 1 and tokens[1][0].upper() not in _CLAUSE_WORDS:
        word = tokens[1][0]
        if not _NAME.fullmatch(word):
            raise _error(tokens[1][1], f"'{word}' isn't a data name. Replace COPY ... REPLACING placeholders first.")
        name = None if word.upper() == "FILLER" else word.upper()
        start = 2
    item = _Item(level=level, name=name, line=line)
    label = name or "FILLER"

    rest = _Tokens(tokens, start)
    while rest.peek():
        at = rest.line
        word = rest.take()
        if word in ("PIC", "PICTURE"):
            rest.skip("IS")
            item.picture = rest.take()
            if not item.picture:
                raise _error(at, f"{label} has PIC without a picture.")
        elif word == "USAGE" or word in _USAGES:
            if word == "USAGE":
                rest.skip("IS")
                word = rest.take()
            if word not in _USAGES:
                raise _error(at, f"USAGE {word} on {label} isn't supported (DISPLAY, COMP, COMP-4 and COMP-3 are).")
            item.usage = word
        elif word == "OCCURS":
            count = rest.take()
            rest.skip("TIMES")
            if rest.peek() in ("TO", "DEPENDING"):
                raise _error(at, f"OCCURS DEPENDING ON on {label} isn't supported.")
            if not re.fullmatch(r"\d{1,9}", count) or int(count) < 1:
                raise _error(at, f"OCCURS on {label} needs a whole number of 1 or more.")
            item.occurs = int(count)
            _skip_table_keys(rest)
            if rest.peek() == "DEPENDING":
                raise _error(at, f"OCCURS DEPENDING ON on {label} isn't supported.")
        elif word == "VALUE":  # an initial value; it doesn't change the layout
            rest.skip("IS")
            rest.skip("ALL")
            if not rest.take():
                raise _error(at, f"{label} has VALUE without a value.")
        else:
            raise _error(at, f"{word} on {label} isn't supported.")
    return item


def _skip_table_keys(rest: _Tokens) -> None:
    """`ASCENDING KEY IS a b` and `INDEXED BY i`: neither has storage in the record."""
    while rest.peek() in ("ASCENDING", "DESCENDING", "INDEXED"):
        rest.take()
        rest.skip("KEY")
        rest.skip("IS", "BY")
        while rest.peek() and rest.peek() not in _CLAUSE_WORDS | {"ASCENDING", "DESCENDING", "INDEXED", "DEPENDING"}:
            rest.take()


def _tree(items: list[_Item]) -> _Item:
    """Nest the entries by level number under one record."""
    records = [i for i in items if i.level == 1]
    if len(records) > 1:
        raise _error(
            records[1].line,
            f"a second record ({records[1].name or 'FILLER'}) starts here; keep one level 01 per copybook.",
        )
    if records and items[0] is not records[0]:
        raise _error(records[0].line, "level 01 must come first.")
    # Many copybooks start at level 05 and leave the 01 to the program that copies them.
    root = _Item(level=0, name=None, line=items[0].line)
    stack = [root]
    for item in items:
        while stack[-1].level >= item.level:
            stack.pop()
        parent = stack[-1]
        if parent.picture:
            raise _error(item.line, f"{parent.name or 'FILLER'} has a PIC, so it can't contain other fields.")
        if parent.children and parent.children[0].level != item.level:
            raise _error(item.line, f"level {item.level:02d} doesn't match the level of the fields before it.")
        parent.children.append(item)
        stack.append(item)
    return root


def _symbols(picture: str) -> int:
    """How many characters `9(5)99` stands for."""
    return sum(int(count) if count else 1 for count in _PIC_SYMBOL.findall(picture))


def _elementary(item: _Item, usage: str | None) -> CopybookField:
    label = item.name or "FILLER"
    stored = _USAGES[usage] if usage else None
    picture = item.picture
    if _PIC_TEXT.fullmatch(picture):
        if stored is not None:
            raise _error(item.line, f"{label} is PIC X, which can't be {usage}.")
        length = _symbols(picture)
        if length < 1:
            raise _error(item.line, f"PIC {picture} on {label} has no characters.")
        return CopybookField(name=label, kind="text", offset=0, length=length, picture=picture, occurs=item.occurs)

    match = _PIC_NUMBER.fullmatch(picture)
    if match is None:
        raise _error(item.line, f"PIC {picture} on {label} isn't supported (X, 9, S9 and V are).")
    scale = _symbols(match[3] or "")
    digits = _symbols(match[2]) + scale
    kind: Kind = stored or "zoned"
    most = MAX_BINARY_DIGITS if kind == "binary" else MAX_DIGITS
    if not 1 <= digits <= most:
        raise _error(item.line, f"PIC {picture} on {label} must have 1 to {most} digits.")
    if kind == "binary":
        length = 2 if digits <= 4 else 4 if digits <= 9 else 8
    elif kind == "packed":
        length = digits // 2 + 1
    else:
        length = digits
    return CopybookField(name=label, kind=kind, offset=0, length=length, picture=picture, digits=digits, scale=scale,
                         signed=bool(match[1]), occurs=item.occurs)


def _measure(item: _Item, inherited: str | None) -> int:
    """Type every elementary item (a group's USAGE applies to the fields in it) and
    return the length of one occurrence of `item`."""
    usage = item.usage or inherited
    if item.usage and inherited and _USAGES[item.usage] != _USAGES[inherited]:
        raise _error(item.line, f"{item.name or 'FILLER'} is {item.usage} inside a {inherited} group.")
    if item.picture:
        item.described = _elementary(item, usage)
        return item.described.length
    if not item.children:
        raise _error(item.line, f"{item.name or 'FILLER'} has no PIC and no fields.")
    return sum(_measure(child, usage) * (child.occurs or 1) for child in item.children)


def _flatten(group: _Item, prefix: str, offset: int) -> tuple[list[CopybookField], int]:
    """The named fields of `group`, and the offset after its last one."""
    fields: list[CopybookField] = []
    for child in group.children:
        name = f"{prefix}{child.name}" if child.name else ""
        if child.described is not None:
            if child.name:
                fields.append(replace(child.described, name=name, offset=offset))
            offset += child.described.length * (child.occurs or 1)
        elif child.occurs is None:
            # A FILLER group only hides its own name; COBOL still reaches the fields in it.
            inner, offset = _flatten(child, f"{name}." if child.name else prefix, offset)
            fields.extend(inner)
        else:
            inner, length = _flatten(child, "", 0)
            _refuse_duplicates(inner, child.line)
            if inner and not child.name:
                raise _error(child.line, "a repeated group needs a name; FILLER with OCCURS isn't supported.")
            if inner:
                fields.append(CopybookField(name=name, kind="group", offset=offset, length=length,
                                            occurs=child.occurs, fields=tuple(inner)))
            offset += length * child.occurs
    return fields, offset


def _refuse_duplicates(fields: Sequence[CopybookField], line: int) -> None:
    seen: set[str] = set()
    for f in fields:
        if f.name in seen:
            raise _error(line, f"the record has two fields named {f.name}; rename one.")
        seen.add(f.name)


def parse_copybook(text: str) -> Copybook:
    """Parse a copybook holding one record, in COBOL's fixed (columns 8-72) or free format.

    Names are upper-cased, as COBOL ignores their case. Groups become dotted names
    (`CUST-ADDR.CITY`, without the level 01 name) and FILLER fields are left out."""
    items = [item for entry in _entries(text) if (item := _parse_entry(entry)) is not None]
    if not items:
        raise CopybookError("The copybook has no fields.")
    root = _tree(items)
    record = root
    if items[0].level == 1:
        if items[0].occurs:
            raise _error(items[0].line, "OCCURS isn't allowed on level 01.")
        if not items[0].picture:
            record = items[0]
    length = _measure(root, None)
    fields, _ = _flatten(record, "", 0)
    if not fields:
        raise CopybookError("The copybook has no named fields, only FILLER.")
    _refuse_duplicates(fields, record.line)
    return Copybook(name=items[0].name if items[0].level == 1 and items[0].name else "", length=length,
                    fields=tuple(fields))


# --- codecs -------------------------------------------------------------------


def check_encoding(encoding: str) -> str:
    """Accept only single-byte EBCDIC or ASCII-based code pages: a field is a number of bytes."""
    try:
        zero, space = "0".encode(encoding), " ".encode(encoding)
        for char in "é¢あ中가":
            if len(char.encode(encoding, errors="ignore")) > 1:
                raise ValueError(f"'{encoding}' uses more than one byte for some characters, which isn't supported.")
    except (LookupError, UnicodeError) as exc:
        raise ValueError(f"unknown text encoding '{encoding}' (EBCDIC is for example cp037, cp500 or cp1140).") from exc
    if zero not in (b"\xf0", b"0") or len(space) != 1:
        raise ValueError(f"'{encoding}' is neither an EBCDIC nor an ASCII-based single-byte encoding.")
    return encoding


def _is_ebcdic(encoding: str) -> bool:
    return "0".encode(encoding) == b"\xf0"


def _number(f: CopybookField, digits: Sequence[int], negative: bool) -> int | Decimal:
    if negative and not f.signed:
        raise FieldValueError(f"{f.name} has a minus sign, but its PIC has no S")
    negative = negative and any(digits)  # no "-0.00"
    if f.scale:
        return Decimal((int(negative), tuple(digits), -f.scale))
    value = int("".join(map(str, digits)))
    return -value if negative else value


def _decode_packed(f: CopybookField, raw: bytes) -> int | Decimal:
    nibbles = [n for byte in raw for n in (byte >> 4, byte & 0xF)]
    sign = nibbles.pop()
    # An even number of digits leaves one spare nibble in front, which must be zero.
    spare = len(nibbles) - f.digits
    if sign < 0xA or any(n > 9 for n in nibbles) or any(nibbles[:spare]):
        raise FieldValueError(f"{f.name} isn't a valid packed decimal (COMP-3)")
    return _number(f, nibbles[spare:], sign in _NEGATIVE_SIGNS)


def _decode_zoned(f: CopybookField, raw: bytes, encoding: str) -> int | Decimal:
    invalid = FieldValueError(f"{f.name} isn't a valid zoned decimal")
    if _is_ebcdic(encoding):
        zone, last = raw[-1] >> 4, raw[-1] & 0xF
        if zone < 0xA or last > 9:
            raise invalid
        negative = zone in _NEGATIVE_SIGNS
        leading = [b - 0xF0 for b in raw[:-1]]
    else:
        char = chr(raw[-1])
        negative = char in _ASCII_NEGATIVE + _ASCII_NATIVE_NEGATIVE
        if negative:
            last = (_ASCII_NEGATIVE + _ASCII_NATIVE_NEGATIVE).index(char) % 10
        elif char in _ASCII_POSITIVE:
            last = _ASCII_POSITIVE.index(char)
        else:
            last = raw[-1] - 0x30
        leading = [b - 0x30 for b in raw[:-1]]
    digits = [*leading, last]
    if any(not 0 <= d <= 9 for d in digits):
        raise invalid
    return _number(f, digits, negative)


def _decode_binary(f: CopybookField, raw: bytes) -> int | Decimal:
    value = int.from_bytes(raw, "big", signed=f.signed)
    if not f.scale:
        return value
    return Decimal((int(value < 0), tuple(map(int, str(abs(value)))), -f.scale))


def _decode_one(f: CopybookField, raw: bytes, encoding: str, errors: list[str], path: str) -> Any:
    if f.kind == "group":
        return {inner.name: _decode_at(inner, raw, encoding, errors, path + ".") for inner in f.fields}
    try:
        if f.kind == "text":
            try:
                return raw.decode(encoding).rstrip(" \x00")
            except UnicodeDecodeError as exc:
                raise FieldValueError(f"{f.name} isn't valid {encoding} text") from exc
        if f.kind == "packed":
            return _decode_packed(f, raw)
        if f.kind == "binary":
            return _decode_binary(f, raw)
        return _decode_zoned(f, raw, encoding)
    except FieldValueError as exc:
        errors.append(path + str(exc)[len(f.name):])
        return None


def _decode_at(f: CopybookField, data: bytes, encoding: str, errors: list[str], prefix: str) -> Any:
    path = prefix + f.name
    if f.occurs is None:
        return _decode_one(f, data[f.offset:f.offset + f.length], encoding, errors, path)
    starts = range(f.offset, f.offset + f.length * f.occurs, f.length)
    return [_decode_one(f, data[s:s + f.length], encoding, errors, f"{path}[{i}]") for i, s in enumerate(starts)]


def decode_field(f: CopybookField, record: bytes, encoding: str, errors: list[str]) -> Any:
    """One field of a record: `str`, `int` or `Decimal`, a list with OCCURS, and dicts for
    a repeated group. A value that isn't valid becomes None and adds a line to `errors`."""
    return _decode_at(f, record, encoding, errors, "")


def decode_record(copybook: Copybook, record: bytes, encoding: str) -> tuple[dict[str, Any], list[str]]:
    """Every field of a record, and a line for each value that wasn't valid."""
    if len(record) != copybook.length:
        raise FieldValueError(f"the record is {len(record)} bytes, but the copybook describes {copybook.length}")
    errors: list[str] = []
    return {f.name: decode_field(f, record, encoding, errors) for f in copybook.fields}, errors


def _digits_for(f: CopybookField, value: Any) -> tuple[bool, list[int]]:
    """`value` as the sign and exactly `f.digits` digits; refuses what would be rounded or cut."""
    if isinstance(value, (bool, float)) or not isinstance(value, (int, str, Decimal)):
        raise FieldValueError(f"{f.name} needs an integer, a Decimal or a number as text, never a float")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise FieldValueError(f"{f.name} needs a number") from exc
    if not number.is_finite():
        raise FieldValueError(f"{f.name} needs a number")
    if not number:
        return False, [0] * f.digits
    sign, digits, exponent = number.as_tuple()
    if number.adjusted() >= f.digits - f.scale:
        raise FieldValueError(f"{f.name} has more digits than PIC {f.picture}")
    shift = int(exponent) + f.scale
    if shift < 0:
        if any(digits[shift:]):
            raise FieldValueError(f"{f.name} has more decimals than PIC {f.picture}")
        digits = digits[:shift]
    else:
        digits = digits + (0,) * shift
    if sign and not f.signed:
        raise FieldValueError(f"{f.name} can't be negative: its PIC has no S")
    return bool(sign), [0] * (f.digits - len(digits)) + list(digits)


def _encode_one(f: CopybookField, value: Any, encoding: str) -> bytes:
    if f.kind == "group":
        if not isinstance(value, Mapping):
            raise FieldValueError(f"{f.name} needs an object for each occurrence")
        return _encode_fields(f.fields, f.length, value, encoding)
    if f.kind == "text":
        if not isinstance(value, str):
            raise FieldValueError(f"{f.name} needs text")
        try:
            raw = value.encode(encoding)
        except UnicodeEncodeError as exc:
            raise FieldValueError(f"{f.name} has a character that {encoding} doesn't have") from exc
        if len(raw) > f.length:
            raise FieldValueError(f"{f.name} is longer than PIC {f.picture}")
        return raw + " ".encode(encoding) * (f.length - len(raw))

    negative, digits = _digits_for(f, value)
    if f.kind == "binary":
        number = int("".join(map(str, digits)))
        return (-number if negative else number).to_bytes(f.length, "big", signed=f.signed)
    sign = 0xD if negative else 0xC if f.signed else 0xF
    if f.kind == "packed":
        nibbles = [0] * (f.length * 2 - 1 - f.digits) + digits + [sign]
        return bytes(high << 4 | low for high, low in zip(nibbles[::2], nibbles[1::2]))
    if _is_ebcdic(encoding):
        return bytes([0xF0 + d for d in digits[:-1]] + [sign << 4 | digits[-1]])
    last = "0123456789" if not f.signed else _ASCII_NEGATIVE if negative else _ASCII_POSITIVE
    return ("".join(map(str, digits[:-1])) + last[digits[-1]]).encode("ascii")


def _encode_fields(fields: Sequence[CopybookField], length: int, values: Mapping[str, Any], encoding: str) -> bytes:
    unknown = values.keys() - {f.name for f in fields}
    if unknown:
        raise FieldValueError(f"the copybook has no field {', '.join(sorted(map(str, unknown)))}")
    record = bytearray(" ".encode(encoding) * length)  # FILLER stays blank
    for f in fields:
        if f.name not in values:
            raise FieldValueError(f"{f.name} is missing")
        value = values[f.name]
        if f.occurs is None:
            items = [value]
        elif isinstance(value, (list, tuple)) and len(value) == f.occurs:
            items = list(value)
        else:
            raise FieldValueError(f"{f.name} needs a list of {f.occurs}")
        raw = b"".join(_encode_one(f, item, encoding) for item in items)
        record[f.offset:f.offset + len(raw)] = raw
    return bytes(record)


def encode_record(copybook: Copybook, values: Mapping[str, Any], encoding: str) -> bytes:
    """The inverse of `decode_record()`. Every field is required, and a value that doesn't
    fit its picture exactly is refused instead of being rounded or cut."""
    return _encode_fields(copybook.fields, copybook.length, values, encoding)
