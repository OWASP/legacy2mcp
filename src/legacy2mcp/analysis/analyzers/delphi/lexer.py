"""Split Delphi / Object Pascal source into tokens and choose between the sides of `{$IFDEF}`.

Both sides of a condition are read. Where each side is a run of whole
statements, both stay in the text between two marks, and the parser makes one
branch of each. Anything else, such as two headings for one body, can't be
read in one go, so the file is read more than once, each time with other sides.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_MAX_READINGS = 8
_MAX_NESTING = 50  # of conditions inside each other


class Token:
    """`key` is what the parser compares: a word in lower case or a symbol, and nothing for text and numbers."""

    __slots__ = ("kind", "key", "text", "line")

    def __init__(self, kind: str, key: str, text: str, line: int):
        self.kind = kind  # "word", "op", "string", "number", "mark" or "end"
        self.key = key
        self.text = text
        self.line = line

    def __repr__(self) -> str:
        return f"{self.kind}:{self.text!r}@{self.line}"


RESERVED = frozenset(
    "and array as asm begin case class const constructor destructor dispinterface div do downto else end except exports file"
    " finalization finally for function goto if implementation in inherited initialization inline interface is label library mod nil"
    " not object of or packed procedure program property raise record repeat resourcestring set shl shr string then threadvar to try"
    " type unit until uses var while with xor".split()
)
_TOKEN = re.compile(
    r"(?P<space>\s+)"
    r"|(?P<comment>//[^\n]*|\{[^}]*\}?|\(\*(?:[^*]|\*(?!\)))*(?:\*\))?)"
    r"|(?P<multi>'(?:'')+(?=[ \t]*\n))"
    r"|(?P<string>(?:'(?:[^'\n]|'')*'?|\#(?:\$[0-9a-fA-F]+|\d+))+)"
    r"|(?P<number>\$[0-9a-fA-F_]+|%[01]+|&[0-7]+|\d[\d_]*(?:\.\d[\d_]*|\.(?![.\w)]))?(?:[eE][+-]?\d+)?)"
    r"|(?P<word>&?[^\W\d]\w*)"
    r"|(?P<op>:=|<=|>=|<>|\.\.|[-+*/]=|.)"
)
_PIECE = re.compile(r"'((?:[^'\n]|'')*)('?)|#(?:\$([0-9a-fA-F]+)|(\d+))")
_DIRECTIVE = re.compile(r"\$\s*(\w+)")
_OPENS = frozenset(("ifdef", "ifndef", "if", "ifopt"))
_CLOSES = frozenset(("endif", "ifend"))


@dataclass
class _Group:
    """One `{$IFDEF} ... {$ELSE} ... {$ENDIF}`."""

    line: int
    symbol: str  # "" when the condition is more than one name
    holds: bool = True  # False for `$IFNDEF`
    branches: list[list[Token | _Group]] = field(default_factory=lambda: [[]])
    has_else: bool = False
    whole: bool = False  # each side is a run of whole statements
    done: list[bool] = field(default_factory=list)  # which sides some reading had in full


@dataclass
class Lexed:
    readings: list[list[Token]]
    includes: list[tuple[int, str]]
    errors: list[tuple[int, str]]
    split_lines: list[tuple[int, str]]  # conditions that are not one run of statements: (line, symbol)


def decode_string(raw: str) -> str:
    """`'It''s'#13#10` -> the text it stands for."""
    parts = []
    for m in _PIECE.finditer(raw):
        if m[3] or m[4]:
            digits = (m[3] or m[4]).lstrip("0") or "0"
            code = int(digits, 16 if m[3] else 10) if len(digits) < 8 else 0x110000
            parts.append(chr(code) if code < 0x110000 and not 0xD800 <= code < 0xE000 else "\ufffd")
        else:
            parts.append(m[1].replace("''", "'"))
    return "".join(parts)


def lex(text: str) -> Lexed:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    errors: list[tuple[int, str]] = []
    includes: list[tuple[int, str]] = []
    top: list[Token | _Group] = []
    open_groups: list[_Group] = []
    defined: set[str] = set()  # by the file itself, so a condition on it can change half way
    target = top
    skipped = 0  # conditions nested too deep to follow
    line, at, end = 1, 0, len(text)
    without_end: set[str] = set()
    while at < end:
        m = _TOKEN.match(text, at)
        if m is None:  # can't happen: the last alternative takes any character
            break
        kind, raw, at = m.lastgroup, m[0], m.end()
        start = line
        line += raw.count("\n")
        if kind == "space":
            continue
        if kind == "comment":
            if raw[0] == "{" and raw[-1] != "}" or raw[0] == "(" and (raw[-2:] != "*)" or len(raw) < 4):
                errors.append((start, "a comment that is not closed"))
            inside = raw[1:].rstrip("}") if raw[0] == "{" else raw[2:].removesuffix("*)")
            directive = _DIRECTIVE.match(inside)
            if raw[0] == "/" or directive is None:
                continue
            name, rest = directive[1].lower(), inside[directive.end():].strip()
            if name in _OPENS:
                if len(open_groups) >= _MAX_NESTING:
                    skipped += 1
                    errors.append((start, "compiler conditions that are nested too deep"))
                    continue
                symbol = rest.lower() if name in ("ifdef", "ifndef") and rest.isidentifier() else ""
                group = _Group(start, symbol, name != "ifndef")
                target.append(group)
                open_groups.append(group)
                target = group.branches[0]
            elif name in _CLOSES or name in ("else", "elseif"):
                if skipped:
                    skipped -= name in _CLOSES
                elif not open_groups:
                    errors.append((start, "a compiler condition that was not opened"))
                elif name in _CLOSES:
                    open_groups.pop()
                    target = open_groups[-1].branches[-1] if open_groups else top
                else:
                    group = open_groups[-1]
                    group.branches.append([])
                    group.has_else = group.has_else or name == "else"
                    target = group.branches[-1]
            elif name in ("define", "undef"):
                defined.add(rest.lower())
            elif name in ("i", "include") and rest[:1] not in ("", "+", "-", "%"):
                file = rest.strip("'\" ").replace("\\", "/").rpartition("/")[2]
                includes.append((start, file))
                target.append(Token("mark", "{include", file, start))
        elif kind == "multi":
            close = None
            if raw not in without_end:
                close = re.compile(r"\n([ \t]*)" + raw + r"(?!')").search(text, at)
            if close is None:
                without_end.add(raw)
                errors.append((start, "a text that is not closed"))
                target.append(Token("string", "", "", start))
                continue
            rows = text[at:close.start()].split("\n")[1:]
            target.append(Token("string", "", "\n".join(row.removeprefix(close[1]) for row in rows), start))
            line += text.count("\n", at, close.end())
            at = close.end()
        elif kind == "string":
            if raw.count("'") % 2:
                errors.append((start, "a text that is not closed"))
            target.append(Token("string", "", decode_string(raw), start))
        elif kind == "word":
            key = raw.lower()
            if key[0] == "&":  # `&type` is a name, also where `type` would not be
                key = key if key[1:] in RESERVED else key[1:]
                raw = raw[1:]
            target.append(Token("word", key, raw, start))
        elif kind == "number":
            target.append(Token("number", "", raw, start))
        elif raw != "\x1a":  # the end mark of old DOS files
            target.append(Token("op", raw, raw, start))
    if open_groups:
        errors.append((open_groups[-1].line, "a compiler condition that is not closed"))
    splits: list[_Group] = []
    _classify(top, defined, splits)
    readings = _readings(top, splits, line, errors)
    return Lexed(readings, includes, errors, [(g.line, g.symbol or f"?{g.line}") for g in splits])


# -- the sides of a condition -----------------------------------------------

_BEFORE_A_STATEMENT = frozenset((";", "begin", "try", "finally", "except", "repeat"))
_AFTER_A_STATEMENT = frozenset(("end", "until", "finally", "except"))
_NOT_IN_A_RUN = frozenset(
    "procedure function constructor destructor operator class record interface object dispinterface implementation unit program"
    " library package initialization finalization uses asm var const type label".split()
)
_PAIRS = {"end": "begin", "until": "repeat", ")": "(", "]": "["}


def _classify(items: list[Token | _Group], defined: set[str], splits: list[_Group]) -> None:
    before = ""
    kept: list[Token | _Group] = []
    following = [""] * len(items)  # the next word that is not in a condition
    for index in range(len(items) - 2, -1, -1):
        item = items[index + 1]
        following[index] = item.key if isinstance(item, Token) else following[index + 1]
    for index, item in enumerate(items):
        if isinstance(item, Token):
            before = item.key
            kept.append(item)
            continue
        if item.symbol in defined:
            item.symbol = ""
        inner: list[_Group] = []
        for branch in item.branches:
            _classify(branch, defined, inner)
        if not any(item.branches):
            continue  # only settings or comments
        item.whole = before in _BEFORE_A_STATEMENT and not inner and all(_is_run(b, following[index]) for b in item.branches)
        if not item.whole:
            if not item.has_else:
                item.branches.append([])
            item.done = [False] * len(item.branches)
            splits.append(item)
            before = ""
        else:
            before = ";"
        splits += inner
        kept.append(item)
    items[:] = kept


def _is_run(branch: list[Token | _Group], after: str) -> bool:
    opened: list[str] = []
    last = ";"
    for item in branch:
        if isinstance(item, _Group):
            last = ";"
            continue
        key, previous = item.key, last
        last = key
        if not key or previous == ".":
            continue
        if key in _NOT_IN_A_RUN or key in ("else", "begin") and previous == ";" and not opened:
            return False
        if key in ("begin", "case", "try"):
            opened.append("begin")
        elif key in ("(", "[", "repeat"):
            opened.append(key)
        elif key in _PAIRS:
            if not opened or opened.pop() != _PAIRS[key]:
                return False
        elif key in ("finally", "except") and not opened:
            return False
    return not opened and (last == ";" or after in _AFTER_A_STATEMENT)


def _readings(top: list[Token | _Group], splits: list[_Group], last_line: int, errors: list[tuple[int, str]]) -> list[list[Token]]:
    readings = []
    strict = True
    while len(readings) < _MAX_READINGS:
        tokens: list[Token] = []
        left = sum(not done for group in splits for done in group.done)
        _emit(top, tokens, {}, strict)
        if readings and left == sum(not done for group in splits for done in group.done):
            if not strict:
                break
            strict = False  # what is left needs a name to be both defined and not defined
            continue
        tokens.append(Token("end", "", "", last_line))
        readings.append(tokens)
        if all(all(group.done) for group in splits):
            return readings
    line = min(group.line for group in splits if not all(group.done))
    errors.append((line, "more compiler conditions than can be followed"))
    return readings


def _emit(items: list[Token | _Group], tokens: list[Token], chosen: dict[str, bool], strict: bool) -> bool:
    """Add one side of each condition. True if nothing in `items` is left for another reading."""
    complete = True
    for item in items:
        if isinstance(item, Token):
            tokens.append(item)
        elif item.whole:
            for index, branch in enumerate(item.branches):
                tokens.append(Token("mark", "{else" if index else "{if", "", item.line))
                _emit(branch, tokens, chosen, strict)
            tokens.append(Token("mark", "{end" if item.has_else else "{end if", "", item.line))
        else:
            index = next((i for i, done in enumerate(item.done) if not done), 0)
            if strict and item.symbol and len(item.branches) == 2:
                known = chosen.setdefault(item.symbol, (index == 0) == item.holds)
                index = 0 if known == item.holds else 1
            item.done[index] = _emit(item.branches[index], tokens, chosen, strict)
            complete = complete and all(item.done)
    return complete
