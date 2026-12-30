"""The ``.x`` definition language of ONC RPC, and XDR (RFC 4506, RFC 5531).

Reads the constructs ``rpcgen`` reads, resolves the types of one procedure at a
time, and maps them to JSON Schema, JSON values and XDR bytes. Every failure is
an ``XdrError``, which may name a type or field from the definition but never
quotes a value from a caller or a reply.
"""

from __future__ import annotations

import base64
import math
import re
import struct
from dataclasses import dataclass, field
from typing import Any

from legacy2mcp.schema.protobuf_to_jsonschema import _INT64, _UINT64

MAX_DEPTH = 32
MAX_TYPE_NODES = 5000
_UNBOUNDED = 2**32 - 1

# Range of each integer kind. All but the hypers are 4 bytes on the wire.
# C leaves the signedness of `char` to the platform, so it takes both ranges.
_INTEGERS = {
    "int": (-(2**31), 2**31 - 1),
    "uint": (0, 2**32 - 1),
    "short": (-(2**15), 2**15 - 1),
    "ushort": (0, 2**16 - 1),
    "char": (-128, 255),
    "uchar": (0, 255),
}
_HYPERS = {"hyper": (-(2**63), 2**63 - 1), "uhyper": (0, 2**64 - 1)}
# Type names rpcgen's C headers define, used unless the file defines them.
_BUILTINS = {
    "u_int": "uint",
    "u_long": "uint",
    "u_short": "ushort",
    "u_char": "uchar",
    "int32_t": "int",
    "uint32_t": "uint",
    "int64_t": "hyper",
    "uint64_t": "uhyper",
    "quad_t": "hyper",
    "u_quad_t": "uhyper",
    "bool_t": "bool",
}

_NUMBER = re.compile(r"-?(?:0[xX][0-9a-fA-F]+|[0-9]+)")
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*", re.ASCII)
_TOKEN = re.compile(r"(?P<space>\s+)|(?P<token>-?\w+|[{}()\[\]<>;,=:*])", re.ASCII)
_BASE64 = r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$(?!\n)"


class XdrError(ValueError):
    """A definition, argument or reply that can't be used."""


@dataclass(frozen=True)
class _Decl:
    """One declaration as written. ``type`` is a type name, or a built-in kind
    after a '.', which no name in the file can collide with."""

    name: str
    type: str
    shape: str = "plain"  # plain, fixed, var or optional
    size: str | None = None


@dataclass(frozen=True)
class Procedure:
    name: str
    number: str
    args: tuple[_Decl, ...]
    result: _Decl | None
    signature: str


@dataclass(frozen=True)
class XdrType:
    """A resolved type: int, hyper, float, double, bool, enum, string, opaque,
    array, optional, struct or union."""

    kind: str
    low: int = 0
    high: int = 0
    size: int = 0  # limit of a string, opaque or array
    fixed: bool = False
    item: XdrType | None = None  # of an array or optional
    members: dict[str, int] = field(default_factory=dict)  # of an enum
    fields: tuple[tuple[str, XdrType], ...] = ()  # of a struct; a union's discriminant
    # of a union: (case values, arm name, arm type); a void arm has neither
    arms: tuple[tuple[tuple[int, ...], str | None, XdrType | None], ...] = ()
    default: tuple[str | None, XdrType | None] | None = None


# --- parsing ---------------------------------------------------------------


def _tokenize(text: str) -> list[tuple[str, int]]:
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m[0].count("\n") or " ", text, flags=re.S)
    lines = text.split("\n")
    # Looked for first: a file that needs cpp should say so, whatever else is in it.
    for line, content in enumerate(lines, 1):
        if content.lstrip().startswith("#"):
            raise XdrError(
                f"line {line}: preprocessor lines aren't supported. Preprocess the file "
                "first with: cpp -P"
            )
    tokens: list[tuple[str, int]] = []
    for line, content in enumerate(lines, 1):
        if content.startswith("%"):  # copied into rpcgen's C output, not part of the types
            continue
        position = 0
        while position < len(content):
            match = _TOKEN.match(content, position)
            if match is None:
                raise XdrError(f"line {line}: unexpected character {content[position]!r}")
            if match["token"]:
                tokens.append((match["token"], line))
            position = match.end()
    return tokens


class Definition:
    """A parsed ``.x`` file. Names are resolved only when a procedure that uses
    them is, so a type that can't be served elsewhere in the file is harmless."""

    def __init__(self, text: str):
        self._tokens = _tokenize(text)
        self._position = 0
        self._types: dict[str, tuple[str, Any]] = {}
        # consts and enum members: (name or literal to add to, or None; offset)
        self._constants: dict[str, tuple[str | None, int]] = {}
        self._programs: dict[str, tuple[str, dict[str, tuple[str, list[Procedure]]]]] = {}
        while self._position < len(self._tokens):
            self._definition()

    def _peek(self) -> str:
        return self._tokens[self._position][0] if self._position < len(self._tokens) else ""

    def _fail(self, problem: str) -> XdrError:
        """An error at the token just read."""
        line = self._tokens[min(self._position, len(self._tokens)) - 1][1]
        return XdrError(f"line {line}: {problem}")

    def _next(self) -> str:
        if self._position >= len(self._tokens):
            raise self._fail("the file ends in the middle of a definition")
        self._position += 1
        return self._tokens[self._position - 1][0]

    def _accept(self, token: str) -> bool:
        if self._peek() != token:
            return False
        self._position += 1
        return True

    def _expect(self, token: str) -> None:
        found = self._next()
        if found != token:
            raise self._fail(f"expected '{token}', found '{found}'")

    def _name(self) -> str:
        token = self._next()
        if not _IDENTIFIER.fullmatch(token):
            raise self._fail(f"expected a name, found '{token}'")
        return token

    def _value(self) -> str:
        token = self._next()
        if not (_NUMBER.fullmatch(token) or _IDENTIFIER.fullmatch(token)):
            raise self._fail(f"expected a number or constant, found '{token}'")
        return token

    def _add(self, table: dict[str, Any], name: str, value: Any) -> None:
        if name in table:
            raise self._fail(f"'{name}' is defined twice")
        table[name] = value

    def _definition(self) -> None:
        keyword = self._next()
        if keyword == "const":
            name = self._name()
            self._expect("=")
            self._add(self._constants, name, (self._value(), 0))
        elif keyword == "enum":
            name = self._name()
            self._add(self._types, name, ("enum", self._enum_body()))
        elif keyword == "typedef":
            declaration = self._declaration()
            # C's `typedef struct foo foo;` adds nothing.
            if not (declaration.shape == "plain" and declaration.type == declaration.name):
                self._add(self._types, declaration.name, ("typedef", declaration))
        elif keyword == "struct":
            name = self._name()
            self._add(self._types, name, ("struct", self._struct_body()))
        elif keyword == "union":
            name = self._name()
            self._add(self._types, name, ("union", self._union_body()))
        elif keyword == "program":
            self._program()
            return  # reads its own ';'
        else:
            raise self._fail(f"expected a definition, found '{keyword}'")
        self._expect(";")

    def _enum_body(self) -> list[str]:
        self._expect("{")
        names: list[str] = []
        base: str | None = None
        offset = -1
        while True:
            name = self._name()
            if self._accept("="):
                base, offset = self._value(), 0
            else:
                offset += 1
            self._add(self._constants, name, (base, offset))
            names.append(name)
            if not self._accept(","):
                self._expect("}")
                return names

    def _struct_body(self) -> list[_Decl]:
        self._expect("{")
        fields: dict[str, _Decl] = {}
        while True:
            declaration = self._declaration()
            self._add(fields, declaration.name, declaration)
            self._expect(";")
            if self._accept("}"):
                return list(fields.values())

    def _union_body(self) -> tuple[_Decl, list[tuple[list[str], _Decl | None]], Any]:
        self._expect("switch")
        self._expect("(")
        discriminant = self._declaration()
        if discriminant.shape != "plain":
            raise self._fail("a union discriminant must be an integer, enum or bool")
        self._expect(")")
        self._expect("{")

        def arm() -> _Decl | None:
            declaration = None if self._accept("void") else self._declaration()
            if declaration is not None and declaration.name == discriminant.name:
                raise self._fail(f"arm '{declaration.name}' has the discriminant's name")
            self._expect(";")
            return declaration

        arms: list[tuple[list[str], _Decl | None]] = []
        default: tuple[_Decl | None] | None = None
        while self._accept("case"):
            labels = [self._value()]
            self._expect(":")
            while self._accept("case"):
                labels.append(self._value())
                self._expect(":")
            arms.append((labels, arm()))
        if not arms:
            raise self._fail("a union needs at least one case")
        if self._accept("default"):
            self._expect(":")
            default = (arm(),)
        self._expect("}")
        return discriminant, arms, default

    def _type_name(self) -> str:
        token = self._next()
        if token == "unsigned":
            sized = {"int": "uint", "long": "uint", "short": "ushort", "char": "uchar",
                     "hyper": "uhyper"}  # fmt: skip
            if self._peek() in sized:
                return "." + sized[self._next()]
            return ".uint"
        if token in ("int", "long"):
            return ".int"
        if token in ("short", "char", "hyper", "float", "double", "bool"):
            return "." + token
        if token == "quadruple":
            raise self._fail("quadruple isn't supported")
        if token in ("struct", "enum", "union"):
            if self._peek() in ("{", "switch"):
                raise self._fail(f"an inline {token} isn't supported; define it by name")
            return self._name()
        if token == "void" or not _IDENTIFIER.fullmatch(token):
            raise self._fail(f"expected a type, found '{token}'")
        return token

    def _declaration(self) -> _Decl:
        if self._peek() in ("string", "opaque"):
            kind = self._next()
            name = self._name()
            if self._accept("<"):
                return _Decl(name, "." + kind, "var", self._bound(">"))
            if kind == "opaque" and self._accept("["):
                size = self._value()
                self._expect("]")
                return _Decl(name, ".opaque", "fixed", size)
            raise self._fail(f"{kind} '{name}' needs <> or, for opaque, a size in []")
        type_name = self._type_name()
        if self._accept("*"):
            return _Decl(self._name(), type_name, "optional")
        name = self._name()
        if self._accept("["):
            size = self._value()
            self._expect("]")
            return _Decl(name, type_name, "fixed", size)
        if self._accept("<"):
            return _Decl(name, type_name, "var", self._bound(">"))
        return _Decl(name, type_name)

    def _bound(self, closing: str) -> str | None:
        if self._accept(closing):
            return None
        size = self._value()
        self._expect(closing)
        return size

    def _procedure_type(self) -> _Decl | None:
        if self._accept("void"):
            return None
        if self._accept("string"):  # rpcgen allows it unbounded here only
            return _Decl("", ".string", "var")
        return _Decl("", self._type_name())

    def _program(self) -> None:
        program = self._name()
        self._expect("{")
        versions: dict[str, tuple[str, list[Procedure]]] = {}
        while True:
            self._expect("version")
            version = self._name()
            self._expect("{")
            procedures: dict[str, Procedure] = {}
            while not self._accept("}"):
                procedure = self._procedure()
                self._add(procedures, procedure.name, procedure)
            self._expect("=")
            self._add(versions, version, (self._value(), list(procedures.values())))
            self._expect(";")
            if self._accept("}"):
                break
        self._expect("=")
        self._add(self._programs, program, (self._value(), versions))
        self._expect(";")

    def _procedure(self) -> Procedure:
        start = self._position
        result = self._procedure_type()
        name = self._name()
        self._expect("(")
        args: list[_Decl] = []
        first = self._procedure_type()
        if first is not None:
            args.append(first)
            while self._accept(","):
                argument = self._procedure_type()
                if argument is None:
                    raise self._fail("void can't be one of several arguments")
                args.append(argument)
        self._expect(")")
        self._expect("=")
        number = self._value()
        words = " ".join(token for token, _ in self._tokens[start : self._position])
        signature = words.replace(" (", "(").replace("( ", "(").replace(" )", ")").replace(" ,", ",")
        self._expect(";")
        return Procedure(name, number, tuple(args), result, signature)

    # --- resolving --------------------------------------------------------

    def number(self, token: str, depth: int = 0) -> int:
        """The value of a literal or a constant."""
        if _NUMBER.fullmatch(token):
            digits = token.lstrip("-")
            octal = len(digits) > 1 and digits[0] == "0" and digits[1] not in "xX"
            try:
                return int(token, 8 if octal else 0)
            except ValueError:
                raise XdrError(f"'{token[:40]}' is not a number") from None
        if token in self._constants and depth <= MAX_DEPTH:
            base, offset = self._constants[token]
            return offset if base is None else self.number(base, depth + 1) + offset
        if token in ("TRUE", "FALSE"):
            return int(token == "TRUE")
        raise XdrError(f"unknown constant '{token}'")

    def unsigned(self, token: str, what: str) -> int:
        value = self.number(token)
        if not 0 <= value <= _UNBOUNDED:
            raise XdrError(f"{what} is out of range")
        return value

    def program(self, program: str, version: str) -> tuple[int, int, dict[str, Procedure]]:
        """The program and version numbers, and the version's procedures by name."""
        if program not in self._programs:
            raise XdrError(f"program '{program}' is not in the definition")
        number, versions = self._programs[program]
        if version not in versions:
            raise XdrError(f"version '{version}' is not in program '{program}'")
        version_number, procedures = versions[version]
        return (
            self.unsigned(number, f"the number of program '{program}'"),
            self.unsigned(version_number, f"the number of version '{version}'"),
            {p.name: p for p in procedures},
        )

    def resolve(self, procedure: Procedure) -> tuple[XdrType, XdrType | None]:
        """The procedure's input, always a struct (see below), and its result
        (None for void). The input of one struct argument is that struct; any
        other arguments are its fields `arg`, or `arg1`, `arg2`, ... Either way
        the bytes are those of the arguments back to back."""
        resolver = _Resolver(self)
        args = [resolver.declaration(d, 0) for d in procedure.args]
        result = None if procedure.result is None else resolver.declaration(procedure.result, 0)
        if len(args) == 1 and args[0].kind == "struct":
            return args[0], result
        names = ["arg"] if len(args) == 1 else [f"arg{i}" for i in range(1, len(args) + 1)]
        return XdrType("struct", fields=tuple(zip(names, args))), result


class _Resolver:
    """Turns declarations into XdrTypes, within the depth and size limits."""

    def __init__(self, definition: Definition):
        self._definition = definition
        self._open: list[str] = []  # names being resolved, outermost first
        self._nodes = 0

    def declaration(self, decl: _Decl, depth: int) -> XdrType:
        self._nodes += 1
        if depth > MAX_DEPTH or self._nodes > MAX_TYPE_NODES:
            where = self._open[0] if self._open else decl.type.lstrip(".")
            limit = (
                f"is nested deeper than {MAX_DEPTH} levels"
                if depth > MAX_DEPTH
                else f"expands to more than {MAX_TYPE_NODES} type nodes"
            )
            raise XdrError(f"type '{where}' {limit}")
        if decl.type in (".string", ".opaque"):
            return XdrType(decl.type[1:], size=self._size(decl), fixed=decl.shape == "fixed")
        if decl.shape == "plain":
            return self._named(decl.type, depth)
        if decl.shape == "optional":
            return XdrType("optional", item=self._named(decl.type, depth + 1))
        return XdrType(
            "array",
            size=self._size(decl),
            fixed=decl.shape == "fixed",
            item=self._named(decl.type, depth + 1),
        )

    def _size(self, decl: _Decl) -> int:
        if decl.size is None:
            return _UNBOUNDED
        size = self._definition.unsigned(decl.size, f"the size of '{decl.name}'")
        if size == 0 and decl.shape == "fixed":
            raise XdrError(f"'{decl.name}' has a fixed size of 0")
        return size

    def _named(self, name: str, depth: int) -> XdrType:
        if name not in self._definition._types:
            kind = name[1:] if name.startswith(".") else _BUILTINS.get(name)
            if kind is None:
                raise XdrError(f"unknown type '{name}'")
            if kind in _INTEGERS:
                return XdrType("int", *_INTEGERS[kind])
            if kind in _HYPERS:
                return XdrType("hyper", *_HYPERS[kind])
            return XdrType(kind)
        if name in self._open:
            raise XdrError(f"type '{name}' is recursive, which isn't supported")
        self._open.append(name)
        category, body = self._definition._types[name]
        if category == "typedef":
            resolved = self.declaration(body, depth + 1)
        elif category == "struct":
            resolved = XdrType(
                "struct",
                fields=tuple((d.name, self.declaration(d, depth + 1)) for d in body),
            )
        elif category == "enum":
            resolved = XdrType("enum", members={m: self._enum_value(m) for m in body})
        else:
            resolved = self._union(name, body, depth)
        self._open.pop()
        return resolved

    def _enum_value(self, member: str) -> int:
        value = self._definition.number(member)
        if not -(2**31) <= value < 2**31:
            raise XdrError(f"enum member '{member}' is out of range")
        return value

    def _union(self, name: str, body: Any, depth: int) -> XdrType:
        discriminant, arms, default = body
        tag = self.declaration(discriminant, depth + 1)
        if tag.kind not in ("int", "enum", "bool"):
            raise XdrError(f"union '{name}': the discriminant must be an integer, enum or bool")
        seen: set[int] = set()

        def value(label: str) -> int:
            number = self._definition.number(label)
            valid = (
                number in (0, 1)
                if tag.kind == "bool"
                else number in tag.members.values()
                if tag.kind == "enum"
                else tag.low <= number <= tag.high
            )
            if not valid:
                raise XdrError(f"union '{name}': case '{label}' is not a discriminant value")
            if number in seen:
                raise XdrError(f"union '{name}': case '{label}' is listed twice")
            seen.add(number)
            return number

        def arm(decl: _Decl | None) -> tuple[str | None, XdrType | None]:
            return (None, None) if decl is None else (decl.name, self.declaration(decl, depth + 1))

        return XdrType(
            "union",
            fields=((discriminant.name, tag),),
            arms=tuple((tuple(value(x) for x in labels), *arm(d)) for labels, d in arms),
            default=None if default is None else arm(default[0]),
        )


# --- JSON Schema -----------------------------------------------------------


def _closed(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def json_schema(xdr: XdrType) -> dict[str, Any]:
    kind = xdr.kind
    if kind == "int":
        return {"type": "integer", "minimum": xdr.low, "maximum": xdr.high}
    if kind == "hyper":
        return dict(_INT64 if xdr.low < 0 else _UINT64)
    if kind == "bool":
        return {"type": "boolean"}
    if kind in ("float", "double"):
        return {"type": "number"}
    if kind == "enum":
        return {"type": "string", "enum": list(xdr.members)}
    if kind == "string":
        limit = {} if xdr.size == _UNBOUNDED else {"maxLength": xdr.size}
        return {"type": "string", **limit}
    if kind == "opaque":
        schema: dict[str, Any] = {"type": "string", "pattern": _BASE64}
        if xdr.size != _UNBOUNDED:
            schema["maxLength"] = (xdr.size + 2) // 3 * 4
            if xdr.fixed:
                schema["minLength"] = schema["maxLength"]
        return schema
    if kind == "array":
        schema = {"type": "array", "items": json_schema(xdr.item)}
        if xdr.size != _UNBOUNDED:
            schema["maxItems"] = xdr.size
        if xdr.fixed:
            schema["minItems"] = xdr.size
        return schema
    if kind == "optional":
        return {"anyOf": [json_schema(xdr.item), {"type": "null"}]}
    if kind == "struct":
        return _closed(
            {name: json_schema(t) for name, t in xdr.fields},
            [name for name, t in xdr.fields if t.kind != "optional"],
        )
    return {"type": "object", "oneOf": _union_branches(xdr)}


def _union_branches(xdr: XdrType) -> list[dict[str, Any]]:
    """One closed object per arm, told apart by the discriminant."""
    (tag_name, tag), *_ = xdr.fields
    taken = [v for values, _, _ in xdr.arms for v in values]

    def one_of(values: list[Any], json_type: str) -> dict[str, Any]:
        choice = {"const": values[0]} if len(values) == 1 else {"enum": values}
        return {"type": json_type, **choice}

    def matching(values: Any) -> dict[str, Any] | None:
        """The discriminant's schema for these numbers, None if there are none."""
        if tag.kind == "enum":
            names = [n for n, v in tag.members.items() if v in values]
            return one_of(names, "string") if names else None
        if tag.kind == "bool":
            bools = [bool(v) for v in values]
            return one_of(bools, "boolean") if bools else None
        return one_of(list(values), "integer")

    def branch(tag_schema: dict[str, Any], name: str | None, t: XdrType | None) -> dict[str, Any]:
        properties = {tag_name: tag_schema}
        required = [tag_name]
        if name is not None:
            properties[name] = json_schema(t)
            if t.kind != "optional":
                required.append(name)
        return _closed(properties, required)

    branches = [branch(matching(values), name, t) for values, name, t in xdr.arms]
    if xdr.default is not None:
        if tag.kind == "int":
            rest: dict[str, Any] | None = {**json_schema(tag), "not": {"enum": taken}}
        else:
            every = (0, 1) if tag.kind == "bool" else tag.members.values()
            rest = matching([v for v in every if v not in taken])
        if rest is not None:
            branches.append(branch(rest, *xdr.default))
    return branches


# --- encoding --------------------------------------------------------------


def encode(xdr: XdrType, value: Any) -> bytes:
    out = bytearray()
    _encode(xdr, value, out, "arguments")
    return bytes(out)


def _opaque(out: bytearray, data: bytes) -> None:
    out += data + bytes(-len(data) % 4)


def _integer(value: Any, low: int, high: int, where: str) -> int:
    # JSON Schema counts 1.0 as an integer, and Python counts True as one.
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool):
        raise XdrError(f"{where}: must be an integer")
    if not low <= value <= high:
        raise XdrError(f"{where}: out of range")
    return value


def _discriminant(tag: XdrType, value: Any, where: str) -> int:
    if tag.kind == "bool":
        if not isinstance(value, bool):
            raise XdrError(f"{where}: must be a boolean")
        return int(value)
    if tag.kind == "enum":
        if not isinstance(value, str) or value not in tag.members:
            raise XdrError(f"{where}: not one of the enum's names")
        return tag.members[value]
    return _integer(value, tag.low, tag.high, where)


def _object(value: Any, names: list[str], where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise XdrError(f"{where}: must be an object")
    if any(key not in names for key in value):
        raise XdrError(f"{where}: has a field the definition doesn't")
    return value


def _field(value: dict[str, Any], name: str, t: XdrType, out: bytearray, where: str) -> None:
    if name not in value and t.kind != "optional":
        raise XdrError(f"{where}.{name}: missing")
    _encode(t, value.get(name), out, f"{where}.{name}")


def _encode(xdr: XdrType, value: Any, out: bytearray, where: str) -> None:
    kind = xdr.kind
    if kind == "int":
        number = _integer(value, xdr.low, xdr.high, where)
        out += struct.pack(">I", number & 0xFFFFFFFF)
    elif kind == "hyper":
        digits = r"-?[0-9]{1,19}" if xdr.low < 0 else r"[0-9]{1,20}"
        if not isinstance(value, str) or not re.fullmatch(digits, value):
            raise XdrError(f"{where}: must be a decimal string")
        number = _integer(int(value), xdr.low, xdr.high, where)
        out += struct.pack(">Q", number & 0xFFFFFFFFFFFFFFFF)
    elif kind in ("bool", "enum"):
        out += struct.pack(">i", _discriminant(xdr, value, where))
    elif kind in ("float", "double"):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise XdrError(f"{where}: must be a number")
        try:
            if not math.isfinite(value):
                raise XdrError(f"{where}: must be finite")
            out += struct.pack(">f" if kind == "float" else ">d", value)
        except OverflowError:
            raise XdrError(f"{where}: too large for a {kind}") from None
    elif kind == "string":
        if not isinstance(value, str):
            raise XdrError(f"{where}: must be a string")
        try:
            data = value.encode("utf-8")
        except UnicodeEncodeError:
            raise XdrError(f"{where}: is not valid Unicode text") from None
        if b"\x00" in data:  # a C server would silently cut the string here
            raise XdrError(f"{where}: must not contain a NUL character")
        if len(data) > xdr.size:
            raise XdrError(f"{where}: longer than {xdr.size} bytes of UTF-8")
        out += struct.pack(">I", len(data))
        _opaque(out, data)
    elif kind == "opaque":
        if not isinstance(value, str) or not re.search(_BASE64, value):
            raise XdrError(f"{where}: must be padded base64")
        data = base64.b64decode(value)
        if xdr.fixed:
            if len(data) != xdr.size:
                raise XdrError(f"{where}: must be exactly {xdr.size} bytes")
        else:
            if len(data) > xdr.size:
                raise XdrError(f"{where}: longer than {xdr.size} bytes")
            out += struct.pack(">I", len(data))
        _opaque(out, data)
    elif kind == "array":
        if not isinstance(value, list):
            raise XdrError(f"{where}: must be an array")
        if len(value) > xdr.size or (xdr.fixed and len(value) != xdr.size):
            raise XdrError(f"{where}: wrong number of items")
        if not xdr.fixed:
            out += struct.pack(">I", len(value))
        for item in value:
            _encode(xdr.item, item, out, f"{where}[]")
    elif kind == "optional":
        out += struct.pack(">I", value is not None)
        if value is not None:
            _encode(xdr.item, value, out, where)
    elif kind == "struct":
        value = _object(value, [name for name, _ in xdr.fields], where)
        for name, t in xdr.fields:
            _field(value, name, t, out, where)
    else:
        (tag_name, tag), *_ = xdr.fields
        if not isinstance(value, dict) or tag_name not in value:
            raise XdrError(f"{where}.{tag_name}: missing")
        number = _discriminant(tag, value[tag_name], f"{where}.{tag_name}")
        name, t = _arm(xdr, number, where)
        _object(value, [tag_name, name], where)
        out += struct.pack(">I", number & 0xFFFFFFFF)
        if name is not None:
            _field(value, name, t, out, where)


def _arm(xdr: XdrType, number: int, where: str) -> tuple[str | None, XdrType | None]:
    for values, name, t in xdr.arms:
        if number in values:
            return name, t
    if xdr.default is None:
        raise XdrError(f"{where}: the union has no arm for this discriminant")
    return xdr.default


# --- decoding --------------------------------------------------------------


class Reader:
    """Reads a reply, which may hold anything: every length is checked against
    the bytes that are there before anything is built from it."""

    def __init__(self, data: bytes):
        self.data = data
        self.position = 0

    @property
    def left(self) -> int:
        return len(self.data) - self.position

    def take(self, size: int) -> bytes:
        """``size`` bytes, consuming the padding to a multiple of 4."""
        padded = size + -size % 4
        if padded > self.left:
            raise XdrError("the reply is cut short")
        chunk = self.data[self.position : self.position + size]
        self.position += padded
        return chunk

    def unsigned(self) -> int:
        return int.from_bytes(self.take(4), "big")

    def signed(self) -> int:
        return int.from_bytes(self.take(4), "big", signed=True)

    def flag(self) -> bool:
        value = self.unsigned()
        if value > 1:
            raise XdrError("the reply has a boolean that is neither 0 nor 1")
        return bool(value)

    def length(self, limit: int) -> int:
        value = self.unsigned()
        if value > limit:
            raise XdrError("the reply has a length over the definition's limit")
        return value


def decode(xdr: XdrType | None, data: bytes) -> Any:
    """The JSON value of a result, which must use every byte of ``data``."""
    reader = Reader(data)
    value = None if xdr is None else _decode(xdr, reader)
    if reader.left:
        raise XdrError("the reply has bytes left over after the result")
    return value


def _decode(xdr: XdrType, reader: Reader) -> Any:
    kind = xdr.kind
    if kind == "int":
        number = reader.unsigned() if xdr.high == 2**32 - 1 else reader.signed()
        if not xdr.low <= number <= xdr.high:
            raise XdrError("the reply has an integer out of its type's range")
        return number
    if kind == "hyper":
        return str(int.from_bytes(reader.take(8), "big", signed=xdr.low < 0))
    if kind == "bool":
        return reader.flag()
    if kind == "enum":
        number = reader.signed()
        for name, member in xdr.members.items():
            if member == number:
                return name
        raise XdrError("the reply has a value its enum doesn't")
    if kind in ("float", "double"):
        size, code = (4, ">f") if kind == "float" else (8, ">d")
        real = struct.unpack(code, reader.take(size))[0]
        if math.isfinite(real):
            return real
        # JSON has no NaN or infinity.
        return "NaN" if math.isnan(real) else "Infinity" if real > 0 else "-Infinity"
    if kind == "string":
        try:
            return reader.take(reader.length(xdr.size)).decode("utf-8")
        except UnicodeDecodeError:
            raise XdrError("the reply has a string that is not valid UTF-8") from None
    if kind == "opaque":
        size = xdr.size if xdr.fixed else reader.length(xdr.size)
        return base64.b64encode(reader.take(size)).decode("ascii")
    if kind == "array":
        count = xdr.size if xdr.fixed else reader.length(xdr.size)
        if count * 4 > reader.left:  # every XDR type takes at least 4 bytes
            raise XdrError("the reply has more items than it has bytes for")
        return [_decode(xdr.item, reader) for _ in range(count)]
    if kind == "optional":
        return _decode(xdr.item, reader) if reader.flag() else None
    if kind == "struct":
        return {name: _decode(t, reader) for name, t in xdr.fields}
    (tag_name, tag), *_ = xdr.fields
    value = _decode(tag, reader)
    number = tag.members[value] if tag.kind == "enum" else int(value)
    name, t = _arm(xdr, number, "reply")
    return {tag_name: value} if name is None else {tag_name: value, name: _decode(t, reader)}
