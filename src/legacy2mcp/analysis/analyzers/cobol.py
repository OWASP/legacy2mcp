"""Initial fixed-format COBOL reader; only CICS RECEIVE MAP entries are modeled."""

from __future__ import annotations

import re
from dataclasses import dataclass

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.model import EntryPoint, Function, Module, SideEffect
from legacy2mcp.analysis.walk import SourceFile


class _ParseError(ValueError):
    """Invalid input or source outside the first-slice grammar."""


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str
    line: int


_TOKEN = re.compile(r"\s+|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[A-Za-z0-9][A-Za-z0-9_-]*|[^\s]")
_FREE = re.compile(r'>>\s*SOURCE\s+(?:FORMAT\s+)?(?:IS\s+)?FREE\b|\$SET\s+SOURCEFORMAT\s*\(?["\']?FREE\b', re.I)


def _tokenize(text: str) -> list[_Token]:
    """Strip card metadata, retain physical lines, and keep literals opaque."""
    chars: list[str] = []
    locations: list[int] = []
    quote = ""
    previous = False

    def append(value: str, line: int) -> None:
        chars.extend(value)
        locations.extend([line] * len(value))

    for line, card in enumerate(text.splitlines(), 1):
        if "\t" in card or "\ufffd" in card:
            raise _ParseError(f"Unsupported tab or undecodable character at line {line}")
        if not card.strip():
            continue
        indicator = card[6:7]
        if indicator in ("*", "/"):
            continue
        area = card[7:72]
        if _FREE.match(area.lstrip()) or _FREE.match(card.lstrip()):
            raise _ParseError(f"Free format is not supported at line {line}")
        if indicator not in (" ", "-"):
            raise _ParseError(f"Unsupported fixed-format indicator at line {line}")
        if indicator == "-":
            if not previous or area[:4].strip():
                raise _ParseError(f"Invalid continuation at line {line}")
            area = area[4:].lstrip()
            if not area:
                raise _ParseError(f"Empty continuation at line {line}")
            if quote:
                if not area.startswith(quote):
                    raise _ParseError(f"Expected literal continuation at line {line}")
                # The repeated opening delimiter belongs to the card format.
                area = area[1:]
            else:
                # A continued word joins the last nonblank source character.
                while chars and chars[-1].isspace():
                    chars.pop()
                    locations.pop()
        else:
            if quote:
                raise _ParseError(f"Missing literal continuation at line {line}")
            append("\n", line)

        # Walk source text, respecting doubled delimiters and inline comments.
        i = 0
        while i < len(area):
            char = area[i]
            if quote:
                if char == quote:
                    if area[i:i + 2] == quote * 2:
                        append(quote * 2, line)
                        i += 2
                        continue
                    quote = ""
            elif area[i:i + 2] == "*>":
                break
            elif area[i:i + 2] == "==":
                raise _ParseError(f"Pseudo-text is not supported at line {line}")
            elif char in ("'", '"'):
                quote = char
            append(char, line)
            i += 1
        if quote:
            # An open literal extends through column 72, including blanks.
            append(" " * max(0, 72 - len(card)), line)
        previous = True

    if quote:
        raise _ParseError("Unterminated literal at end of source")

    tokens: list[_Token] = []
    for match in _TOKEN.finditer("".join(chars)):
        value = match.group()
        if value.isspace():
            continue
        if value.startswith(("'", '"')):
            kind = "literal"
            # The first slice does not interpret literal values.
            value = ""
        elif value[0].isalnum() and value.isascii():
            kind = "word"
            value = value.upper()
        else:
            kind = "symbol"
        tokens.append(_Token(kind, value, locations[match.start()]))
    return tokens


def _matches(tokens: list[_Token], start: int, *values: str) -> bool:
    return tuple(t.value for t in tokens[start:start + len(values)]) == values


def _program(tokens: list[_Token]) -> tuple[_Token, int, int]:
    ids = [i for i, t in enumerate(tokens) if t.kind == "word" and t.value == "PROGRAM-ID"]
    if len(ids) != 1:
        raise _ParseError("The first slice requires exactly one PROGRAM-ID")
    i = ids[0]
    if i + 3 >= len(tokens) or not _matches(tokens, i + 1, "."):
        raise _ParseError(f"Unsupported PROGRAM-ID at line {tokens[i].line}")
    name = tokens[i + 2]
    if name.kind != "word" or not _matches(tokens, i + 3, "."):
        raise _ParseError(f"Unsupported PROGRAM-ID form at line {tokens[i].line}")
    start = next((p for p in range(i + 4, len(tokens))
                  if _matches(tokens, p, "PROCEDURE", "DIVISION")), None)
    if start is None:
        raise _ParseError(f"No PROCEDURE DIVISION for {name.value}")
    end = next((p for p in range(start + 2, len(tokens))
                if _matches(tokens, p, "END", "PROGRAM")), len(tokens))
    return name, start, end


def _receive_map_line(tokens: list[_Token], start: int, end: int) -> int | None:
    """Find the first complete EXEC CICS RECEIVE MAP(...) END-EXEC block."""
    first = None
    i = start
    while i < end:
        if not _matches(tokens, i, "EXEC"):
            i += 1
            continue
        j = next((p for p in range(i + 1, end) if _matches(tokens, p, "END-EXEC")), None)
        if j is None:
            raise _ParseError(f"Unterminated EXEC block at line {tokens[i].line}")
        if first is None and i + 6 < j and _matches(tokens, i + 1, "CICS", "RECEIVE", "MAP", "("):
            if tokens[i + 5].kind in ("word", "literal") and _matches(tokens, i + 6, ")"):
                first = tokens[i].line
        i = j + 1
    return first


class COBOLAnalyzer:
    languages = ("cobol",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        module = Module(
            path=source.rel,
            language="cobol",
            name=source.rel.rsplit(".", 1)[0],
            lines=len(text.splitlines()),
        )
        try:
            if source.rel.lower().endswith(".cpy"):
                raise _ParseError("Copybook analysis is deferred from this first slice")
            tokens = _tokenize(text)
            program, start, end = _program(tokens)
            entry_line = _receive_map_line(tokens, start, end)
        except _ParseError as exc:
            module.parse_error = str(exc)
            return FileResult(module=module)

        module.name = program.value
        # No effect classification is claimed by this slice. Existing risk rules
        # classify unresolved effects conservatively instead of as read-only.
        module.functions.append(Function(
            qualname=program.value,
            line=program.line,
            end_line=module.lines,
            side_effects=[SideEffect(
                kind="unresolved", op="unknown", line=tokens[start].line,
                call="COBOL draft: procedure effects not analyzed",
            )],
        ))
        entries = []
        if entry_line is not None:
            entries.append(EntryPoint(
                kind="message_handler", framework="cics",
                handler=f"{source.rel}::{program.value}", file=source.rel,
                line=entry_line, name=program.value,
            ))
        return FileResult(module=module, entry_points=entries,
                          frameworks={"cics"} if entries else set())
