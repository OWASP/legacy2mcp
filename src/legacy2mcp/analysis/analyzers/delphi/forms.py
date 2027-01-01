"""Read Delphi and Lazarus form files without instantiating components."""

from __future__ import annotations

import math
import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field


@dataclass
class Value:
    kind: str
    text: str = ""
    items: list[Value] = field(default_factory=list)
    parts: list[list[Property]] = field(default_factory=list)
    line: int = 0


@dataclass
class Property:
    name: str
    value: Value
    line: int


@dataclass
class Component:
    how: str
    name: str
    type: str
    line: int
    properties: list[Property] = field(default_factory=list)
    children: list[Component] = field(default_factory=list)

    def get(self, name: str) -> Value | None:
        key = name.casefold()
        for prop in reversed(self.properties):
            if prop.name.casefold() == key:
                return prop.value
        return None

    def walk(self) -> Iterator[Component]:
        stack = [self]
        while stack:
            component = stack.pop()
            yield component
            stack.extend(reversed(component.children))


@dataclass
class FormFile:
    root: Component | None
    binary: bool
    errors: list[tuple[int, str]] = field(default_factory=list)


class _InvalidForm(Exception):
    """Only fixed diagnostics are safe to report. Values can contain credentials."""


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


_MAX_DEPTH = 200
_HEADERS = {"object", "inherited", "inline"}
_TOKEN = re.compile(
    r"(?P<name>[^\W\d]\w*(?:\.[^\W\d]\w*)*)"
    r"|(?P<number>[+-]?(?:\$[0-9a-fA-F]+|(?:[0-9]+(?:\.[0-9]*)?"
    r"|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[sScCdD]?))"
    r"|(?P<code>#(?:\$[0-9a-fA-F]+|[0-9]+))"
    r"|(?P<symbol>[:=+(),\[\]<>{}])"
)
_SPACE = re.compile(r"\s*")
_QUOTE_OR_EOL = re.compile(r"['\n]")
_HEX = re.compile(r"[0-9a-fA-F\s]*\}")
_PADDING = re.compile(r"[\s\x00]*\Z")


def _character(token: str) -> str:
    hexa = token.startswith("#$")
    digits = token[2 if hexa else 1 :].lstrip("0") or "0"
    if len(digits) > 7:
        raise _InvalidForm("invalid character code")
    code = int(digits, 16 if hexa else 10)
    if code > 0x10FFFF:
        raise _InvalidForm("invalid character code")
    return chr(code)


class _TextReader:
    def __init__(self, source: str):
        self.source = source.replace("\r\n", "\n").replace("\r", "\n")
        self.pos = 0
        self.line = 1
        self.kind = self.token = ""

    def advance(self) -> None:
        start = _SPACE.match(self.source, self.pos).end()
        self.line += self.source.count("\n", self.pos, start)
        self.pos = start
        # Defer errors in lookahead until the preceding value has been saved.
        if start == len(self.source) or (
            self.source[start] == "\0" and _PADDING.match(self.source, start)
        ):
            self.kind = self.token = ""
        elif self.source[start] == "'":
            self.kind = "quote"
            self.token = "'"
        elif match := _TOKEN.match(self.source, start):
            self.kind = match.lastgroup
            self.token = match.group()
            self.pos = match.end()
        else:
            self.kind = "invalid"
            self.token = self.source[start]

    def accept(self, token: str) -> bool:
        if self.token.lower() != token:
            return False
        self.advance()
        return True

    def expect(self, token: str) -> None:
        if not self.accept(token):
            raise _InvalidForm(f"expected '{token}'")

    def take(self, kind: str) -> str:
        if self.kind != kind:
            raise _InvalidForm(f"expected {kind}")
        value = self.token
        self.advance()
        return value

    def component(self) -> Component:
        how, line = self.token.lower(), self.line
        if how not in _HEADERS:
            raise _InvalidForm("expected object, inherited or inline")
        self.advance()
        first = self.take("name")
        name, cls = (first, self.take("name")) if self.accept(":") else ("", first)
        if self.accept("["):
            index = self.take("number")
            if not re.fullmatch(r"[+-]?(?:[0-9]+|\$[0-9a-fA-F]+)", index):
                raise _InvalidForm("expected integer index")
            self.expect("]")
        return Component(how, name, cls, line)

    def quoted(self) -> str:
        start = cursor = self.pos + 1
        while True:
            stop = _QUOTE_OR_EOL.search(self.source, cursor)
            if stop is None or stop[0] != "'":
                raise _InvalidForm("unterminated string")
            cursor = stop.end()
            if not self.source.startswith("'", cursor):
                self.pos = cursor
                return self.source[start : cursor - 1].replace("''", "'")
            cursor += 1

    def string(self) -> str:
        pieces = []
        while True:
            kind, line = self.kind, self.line
            pieces.append(self.quoted() if kind == "quote" else _character(self.token))
            self.advance()
            if self.accept("+"):
                if self.kind not in {"quote", "code"}:
                    raise _InvalidForm("expected string after '+'")
            elif self.line != line or not (
                self.kind == "code" or (kind == "code" and self.kind == "quote")
            ):
                return "".join(pieces)

    def value(self) -> Value:
        line = self.line
        if self.kind in {"quote", "code"}:
            return Value("text", self.string(), line=line)
        if self.kind in {"name", "number"}:
            return Value(self.kind, self.take(self.kind), line=line)
        if self.token == "{":
            match = _HEX.match(self.source, self.pos)
            if not match:
                raise _InvalidForm("expected hexadecimal data and closing '}'")
            if sum(not c.isspace() for c in self.source[self.pos : match.end() - 1]) % 2:
                raise _InvalidForm("odd number of hexadecimal digits")
            self.line += self.source.count("\n", self.pos, match.end())
            self.pos = match.end()
            self.advance()
            return Value("data", line=line)
        if self.accept("["):
            result = Value("set", line=line)
            if not self.accept("]"):
                while True:
                    member_line = self.line
                    result.items.append(Value("name", self.take("name"), line=member_line))
                    if not self.accept(","):
                        break
                self.expect("]")
            return result
        if self.accept("("):
            return Value("list", line=line)
        if self.accept("<"):
            return Value("items", line=line)
        raise _InvalidForm("expected property value")

    def read(self, form: FormFile) -> None:
        self.advance()
        form.root = self.component()
        stack: list[Component | Value] = [form.root]
        while stack:
            if len(stack) > _MAX_DEPTH:
                raise _InvalidForm("nesting exceeds 200")
            parent = stack[-1]
            if isinstance(parent, Component):
                if self.accept("end"):
                    stack.pop()
                    continue
                if self.token.lower() in _HEADERS:
                    child = self.component()
                    parent.children.append(child)
                    stack.append(child)
                    continue
                props = parent.properties
            elif parent.kind == "list":
                if parent.items:
                    self.accept(",")
                if self.accept(")"):
                    stack.pop()
                    continue
                value = self.value()
                parent.items.append(value)
                if value.kind in {"list", "items"}:
                    stack.append(value)
                continue
            else:
                # The first item and every subsequent item after 'end' need a marker.
                if not parent.parts or self.accept("end"):
                    if self.accept(">"):
                        stack.pop()
                        continue
                    self.expect("item")
                    parent.parts.append([])
                    continue
                props = parent.parts[-1]
            line = self.line
            name = self.take("name")
            self.expect("=")
            value = self.value()
            if self.token == "=":
                raise _InvalidForm("missing property value")
            props.append(Property(name, value, line))
            if value.kind in {"list", "items"}:
                stack.append(value)
        if self.kind:
            raise _InvalidForm("trailing data after root component")


# Delphi TValueType ordinals. Integer tags also occur in child and item indices.
_INTEGERS = {2: "<b", 3: "<h", 4: "<i", 19: "<q"}
_REALS = {15: "<f", 17: "<d", 21: "<d"}
_NAMES = {0: "nil", 8: "False", 9: "True", 13: "nil"}
_RESOURCE = b"\xff\x0a\x00"


class _BinaryReader:
    line = 0

    def __init__(self, raw: bytes):
        self.data = memoryview(raw)
        self.pos = 0

    def take(self, size: int) -> memoryview:
        start = self.pos
        if size > len(self.data) - start:
            raise _InvalidForm("unexpected end of stream")
        self.pos += size
        return self.data[start : self.pos]

    def byte(self) -> int:
        return self.take(1)[0]

    def unpack(self, fmt: str) -> int | float:
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def length(self) -> int:
        return int.from_bytes(self.take(4), "little")

    def short(self) -> str:
        return _decode(bytes(self.take(self.byte())))

    def header(self, form: FormFile) -> None:
        if self.data[:3] == _RESOURCE:
            self.pos = 3
            while self.byte():
                pass
            if self.take(2) != b"\x30\x10":
                raise _InvalidForm("invalid resource flags")
            if self.length() != len(self.data) - self.pos:
                # Still salvage any complete components in a truncated resource.
                form.errors.append((0, "incorrect resource size"))
        if self.take(4) != b"TPF0":
            raise _InvalidForm("missing TPF0 signature")

    def component(self, first: int) -> Component:
        flags = 0
        if first >= 0xF0:
            flags = first & 15
            if flags & 2:
                tag = self.byte()
                if tag not in _INTEGERS:
                    raise _InvalidForm("expected child index")
                self.unpack(_INTEGERS[tag])
            first = self.byte()
        if not first:
            raise _InvalidForm("missing component class")
        how = "inherited" if flags & 1 else "inline" if flags & 4 else "object"
        cls = _decode(bytes(self.take(first)))
        return Component(how, self.short(), cls, 0)

    def extended(self) -> float:
        # x87 stores the leading bit explicitly, followed by a biased exponent and sign.
        significand, bits = struct.unpack("<QH", self.take(10))
        exponent = bits & 0x7FFF
        if exponent == 0x7FFF:
            result = math.inf if significand == 1 << 63 else math.nan
        else:
            try:
                result = math.ldexp(significand, max(1, exponent) - 16383 - 63)
            except OverflowError:
                result = math.inf
        return math.copysign(result, -1 if bits & 0x8000 else 1)

    def value(self, tag: int) -> Value:
        if tag in _INTEGERS:
            return Value("number", str(self.unpack(_INTEGERS[tag])))
        if tag in _REALS:
            return Value("number", str(self.unpack(_REALS[tag])))
        if tag in _NAMES:
            return Value("name", _NAMES[tag])
        if tag == 5:
            return Value("number", str(self.extended()))
        if tag == 16:
            units = int.from_bytes(self.take(8), "little", signed=True)
            whole, fraction = divmod(abs(units), 10000)
            sign = "-" if units < 0 else ""
            return Value("number", f"{sign}{whole}.{fraction:04d}")
        if tag in {6, 7}:
            return Value("text" if tag == 6 else "name", self.short())
        if tag == 10:
            self.take(self.length())
            return Value("data")
        if tag == 12:
            return Value("text", _decode(bytes(self.take(self.length()))))
        if tag in {18, 20}:
            size = self.length()
            if tag == 18:
                return Value("text", bytes(self.take(size * 2)).decode("utf-16-le"))
            return Value("text", bytes(self.take(size)).decode("utf-8"))
        if tag == 11:
            result = Value("set")
            while member := self.short():
                result.items.append(Value("name", member))
            return result
        if tag in {1, 14}:
            return Value("list" if tag == 1 else "items")
        raise _InvalidForm("unknown value type")

    def read(self, form: FormFile) -> None:
        self.header(form)
        form.root = self.component(self.byte())
        # Each component has two terminators, one for properties and one for children.
        stack: list[Component | Value | list[Property]] = [form.root, form.root.properties]
        depth = 1
        while stack:
            if depth > _MAX_DEPTH:
                raise _InvalidForm("nesting exceeds 200")
            parent = stack[-1]
            marker = self.byte()
            if marker == 0:
                stack.pop()
                if not isinstance(parent, list):
                    depth -= 1
                continue
            if isinstance(parent, Component):
                child = self.component(marker)
                parent.children.append(child)
                stack.extend((child, child.properties))
                depth += 1
                continue
            if isinstance(parent, list):
                name = _decode(bytes(self.take(marker)))
                value = self.value(self.byte())
                parent.append(Property(name, value, 0))
            elif parent.kind == "list":
                value = self.value(marker)
                parent.items.append(value)
            else:
                if marker in _INTEGERS:
                    self.unpack(_INTEGERS[marker])
                    marker = self.byte()
                if marker != 1:
                    raise _InvalidForm("expected collection item")
                parent.parts.append([])
                stack.append(parent.parts[-1])
                continue
            if value.kind in {"list", "items"}:
                stack.append(value)
                depth += 1
        if self.pos != len(self.data):
            raise _InvalidForm("trailing data after root component")


def read_form(raw: bytes) -> FormFile:
    """Read one form, retaining the tree up to the first malformed construct."""
    form = FormFile(None, raw.startswith((b"TPF0", _RESOURCE)))
    if not raw:
        form.errors.append((1, "empty file"))
        return form
    if form.binary:
        reader = _BinaryReader(raw)
    else:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            encoding = "utf-16-le" if raw[0] == 255 else "utf-16-be"
            source = raw[2:].decode(encoding, errors="replace")
        else:
            source = _decode(raw.removeprefix(b"\xef\xbb\xbf"))
        reader = _TextReader(source)
    try:
        reader.read(form)
    except _InvalidForm as exc:
        form.errors.append((reader.line, str(exc)))
    except UnicodeDecodeError:
        form.errors.append((0, "invalid encoded string"))
    return form
