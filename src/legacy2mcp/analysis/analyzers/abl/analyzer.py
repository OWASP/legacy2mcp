"""
Dependency-free static analyzer for Progress 4GL / OpenEdge ABL.

Extracts `.p`/`.w` procedures, `.i` includes, `.cls` classes and methods, and
PASOE `OpenEdge.Web.WebHandler` HTTP handler methods (`HandleGet`, `HandlePost`,
`HandlePut`, `HandleDelete`, `HandlePatch`, `HandleHead`, `HandleOptions`).

Nothing in the scanned repository is compiled, loaded, or executed. Comments
(including nested `/* ... */` and `//` line comments) and string literals
(including tilde `~` escapes) are tokenized in one linear pass before statement
analysis so prose never creates false side effects. Unresolved includes, dynamic
targets, dynamic queries, dynamic `RUN VALUE(...)`, and parse errors are kept
explicit so an unverified flow is never classified `read_only`.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.model import (
    Class,
    EntryPoint,
    Function,
    Module,
    Param,
    SideEffect,
)
from legacy2mcp.analysis.walk import SourceFile


class _ParseError(ValueError):
    """Malformed ABL syntax such as an unterminated comment or string."""

    def __init__(self, message: str, line: int) -> None:
        super().__init__(message)
        self.line = line


@dataclass(frozen=True)
class _Token:
    kind: str  # word | string | include | number | symbol | stmt_end | block_colon
    value: str  # lowercase for keywords/words; raw text for string/include
    raw: str
    line: int
    spaced: bool = True


@dataclass
class AblIncludeRef:
    target: str
    line: int
    func_qualname: str
    effect: SideEffect | None = None


@dataclass
class AblRunRef:
    target: str
    line: int
    func_qualname: str
    is_internal_hint: bool = False


@dataclass
class AblAssignRef:
    qualifier: str
    effect: SideEffect
    func_qualname: str


@dataclass
class AblUnit:
    """Per-file ABL declarations and deferred cross-file references for `link_abl`."""

    path: str
    stem: str
    is_include: bool = False
    temp_tables: set[str] = field(default_factory=set)
    buffers: dict[str, tuple[str, bool]] = field(default_factory=dict)  # alias_lower -> (table_raw, is_temp)
    local_vars: set[str] = field(default_factory=set)
    includes: list[AblIncludeRef] = field(default_factory=list)
    run_calls: list[AblRunRef] = field(default_factory=list)
    unresolved_assigns: list[AblAssignRef] = field(default_factory=list)
    internal_procs: dict[str, str] = field(default_factory=dict)  # lower -> qualname
    class_name: str | None = None


_WEB_HANDLER_METHODS = {
    "handleget": "GET",
    "handlepost": "POST",
    "handleput": "PUT",
    "handledelete": "DELETE",
    "handlepatch": "PATCH",
    "handlehead": "HEAD",
    "handleoptions": "OPTIONS",
}

_HANDLE_CREATE_KINDS = {
    "alias",
    "browse",
    "buffer",
    "button",
    "call",
    "combo-box",
    "control-frame",
    "data-relation",
    "data-source",
    "dataset",
    "dialog-box",
    "editor",
    "fill-in",
    "frame",
    "image",
    "literal",
    "menu",
    "menu-item",
    "query",
    "radio-set",
    "rectangle",
    "sax-reader",
    "sax-writer",
    "selection-list",
    "server",
    "server-socket",
    "slider",
    "socket",
    "sub-menu",
    "temp-table",
    "text",
    "to-list",
    "toggle-box",
    "widget",
    "widget-pool",
    "window",
    "x-document",
    "x-noderef",
}

_HANDLE_DELETE_KINDS = {
    "alias",
    "object",
    "procedure",
    "widget",
    "widget-pool",
}

_SYSTEM_HANDLES = {
    "active-window",
    "audit-control",
    "audit-policy",
    "clipboard",
    "codebase-locator",
    "color-table",
    "compiler",
    "current-window",
    "debugger",
    "default-window",
    "error-status",
    "file-info",
    "focus",
    "font-table",
    "last-event",
    "log-manager",
    "profiler",
    "rcode-info",
    "security-policy",
    "self",
    "session",
    "source-procedure",
    "super",
    "target-procedure",
    "this-object",
    "this-procedure",
    "web-context",
}

_FIND_MODIFIERS = {"first", "last", "next", "prev", "current", "table"}
_DEF_KEYWORDS = {"define", "def"}
_DEF_MODIFIERS = {
    "new",
    "global",
    "shared",
    "private",
    "protected",
    "public",
    "static",
    "override",
    "final",
    "abstract",
    "undo",
    "no-undo",
    "temp",
    "before-table",
}
_HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "options"}
_HTTP_READ_VERBS = {"get", "head", "options"}
_IGNORED_OUTPUT_TARGETS = {"terminal", "clipboard"}
_NON_ASSIGN_STOP_WORDS = {
    "no-error",
    "no-lock",
    "share-lock",
    "exclusive-lock",
    "when",
    "where",
    "using",
    "except",
    "no-lobs",
    "use-index",
    "table-scan",
    "by",
}
_KEYWORDS_BEFORE_ASSIGN = {
    "if",
    "then",
    "else",
    "do",
    "repeat",
    "for",
    "while",
    "case",
    "when",
    "otherwise",
    "return",
    "leave",
    "next",
}
_URI_PARSE_RE = re.compile(r'URI\s*:\s*Parse\s*\(\s*["\']([^"\']+)["\']', re.IGNORECASE)
_LITERAL_URL_RE = re.compile(r'["\'](https?://[^"\']+|//[^"\']+|/[^"\']*)["\']', re.IGNORECASE)
_DYNAMIC_INCLUDE_RE = re.compile(r"[&?]")


def _is_word_start(ch: str) -> bool:
    return ch.isalpha() or ch == "_"


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in "_$#"


def _read_string(text: str, start: int, quote: str, line: int) -> tuple[str, int, int]:
    """Read an ABL quoted string handling tilde `~` escapes. Linear time."""
    out: list[str] = []
    i = start
    n = len(text)
    cur_line = line
    while i < n:
        ch = text[i]
        if ch == "~":
            if i + 1 < n:
                nxt = text[i + 1]
                if nxt == "\n":
                    cur_line += 1
                elif nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                else:
                    out.append(nxt)
                i += 2
                continue
            i += 1
            continue
        if ch == quote:
            # Doubled quotes are also accepted as escapes in some ABL code.
            if i + 1 < n and text[i + 1] == quote:
                out.append(quote)
                i += 2
                continue
            return "".join(out), i + 1, cur_line
        if ch == "\n":
            cur_line += 1
        out.append(ch)
        i += 1
    raise _ParseError(f"Unterminated string literal at line {line}", line)


def _skip_block_comment(text: str, start: int, line: int) -> tuple[int, int]:
    """Skip nested `/* ... */` comments in one linear pass."""
    depth = 1
    i = start
    n = len(text)
    cur_line = line
    while i < n:
        ch = text[i]
        if ch == "\n":
            cur_line += 1
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            depth += 1
            i += 2
            continue
        if ch == "*" and i + 1 < n and text[i + 1] == "/":
            depth -= 1
            i += 2
            if depth == 0:
                return i, cur_line
            continue
        i += 1
    raise _ParseError(f"Unterminated block comment at line {line}", line)


def _skip_preprocessor_line(text: str, start: int, line: int) -> tuple[int, int]:
    """Skip a `&DEFINE` / `&IF` preprocessor directive line (respecting `~` continuations)."""
    i = start
    n = len(text)
    cur_line = line
    while i < n:
        ch = text[i]
        if ch == "~" and i + 1 < n and text[i + 1] == "\n":
            cur_line += 1
            i += 2
            continue
        if ch == "\n":
            return i + 1, cur_line + 1
        i += 1
    return n, cur_line


def _tokenize(text: str) -> tuple[list[_Token], _ParseError | None]:
    """Tokenize ABL source in a single linear pass without executing anything."""
    tokens: list[_Token] = []
    i = 0
    n = len(text)
    line = 1
    prev_was_space = True
    error: _ParseError | None = None

    while i < n:
        ch = text[i]
        if ch.isspace():
            if ch == "\n":
                line += 1
            prev_was_space = True
            i += 1
            continue

        # Nested block comment.
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            try:
                i, line = _skip_block_comment(text, i + 2, line)
            except _ParseError as exc:
                error = exc
                break
            prev_was_space = True
            continue

        # Line comment: `//` at line start or after whitespace.
        if prev_was_space and ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            if nl == -1:
                break
            i = nl + 1
            line += 1
            prev_was_space = True
            continue

        # Preprocessor directive lines: `&SCOPED-DEFINE`, `&GLOBAL-DEFINE`, `&IF`, etc.
        if prev_was_space and ch == "&":
            i, line = _skip_preprocessor_line(text, i + 1, line)
            prev_was_space = True
            continue

        # Include directive `{path/to/file.i ...}` or preprocessor block `{&name}`.
        if ch == "{":
            start_line = line
            j = i + 1
            depth = 1
            while j < n and depth > 0:
                c = text[j]
                if c == "\n":
                    line += 1
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                elif c in ('"', "'"):
                    try:
                        _, j, line = _read_string(text, j + 1, c, line)
                    except _ParseError as exc:
                        error = exc
                        j = n
                        break
                    continue
                j += 1
            if error is not None:
                break
            if depth != 0:
                error = _ParseError(f"Unterminated include directive at line {start_line}", start_line)
                break
            inner = text[i + 1 : j - 1].strip()
            if inner:
                tokens.append(_Token("include", inner, text[i:j], start_line, prev_was_space))
            i = j
            prev_was_space = True
            continue

        # Quoted strings.
        if ch in ('"', "'"):
            start_line = line
            try:
                val, i, line = _read_string(text, i + 1, ch, line)
            except _ParseError as exc:
                error = exc
                break
            tokens.append(_Token("string", val, f"{ch}{val}{ch}", start_line, prev_was_space))
            prev_was_space = False
            continue

        # Statement terminator `.` vs dotted name (handled below inside words).
        if ch == ".":
            nxt = text[i + 1] if i + 1 < n else ""
            if not nxt or nxt.isspace() or nxt in (")", "}", "]"):
                tokens.append(_Token("stmt_end", ".", ".", line, prev_was_space))
            else:
                tokens.append(_Token("symbol", ".", ".", line, prev_was_space))
            i += 1
            prev_was_space = False
            continue

        # Block colon `:` vs OO method/property separator.
        if ch == ":":
            nxt = text[i + 1] if i + 1 < n else ""
            if not nxt or nxt.isspace() or nxt in ("/",) and (i + 2 < n and text[i + 2] in ("*", "/")):
                tokens.append(_Token("block_colon", ":", ":", line, prev_was_space))
            else:
                tokens.append(_Token("symbol", ":", ":", line, prev_was_space))
            i += 1
            prev_was_space = False
            continue

        # Numbers.
        if ch.isdigit():
            j = i + 1
            while j < n and (text[j].isdigit() or text[j] == "."):
                if text[j] == "." and (j + 1 >= n or not text[j + 1].isdigit()):
                    break
                j += 1
            raw = text[i:j]
            tokens.append(_Token("number", raw, raw, line, prev_was_space))
            i = j
            prev_was_space = False
            continue

        # Identifiers / keywords (ABL allows internal hyphens and dotted qualified names).
        if _is_word_start(ch):
            j = i + 1
            while j < n:
                c = text[j]
                if _is_ident_char(c):
                    j += 1
                    continue
                if c == "-" and j + 1 < n and _is_ident_char(text[j + 1]):
                    j += 1
                    continue
                if c == "." and j + 1 < n and _is_word_start(text[j + 1]):
                    j += 1
                    continue
                break
            raw = text[i:j]
            tokens.append(_Token("word", raw.lower(), raw, line, prev_was_space))
            i = j
            prev_was_space = False
            continue

        # Two-char operators.
        if i + 1 < n and text[i : i + 2] in ("==", "<=", ">=", "<>", "!=", "+=", "-="):
            op = text[i : i + 2]
            tokens.append(_Token("symbol", op, op, line, prev_was_space))
            i += 2
            prev_was_space = False
            continue

        tokens.append(_Token("symbol", ch, ch, line, prev_was_space))
        i += 1
        prev_was_space = False

    return tokens, error


def _split_statements(tokens: list[_Token]) -> list[list[_Token]]:
    """Split token stream into statements delimited by `stmt_end` or `block_colon`."""
    stmts: list[list[_Token]] = []
    cur: list[_Token] = []
    paren = 0
    for tok in tokens:
        if tok.kind == "symbol":
            if tok.value == "(":
                paren += 1
            elif tok.value == ")" and paren > 0:
                paren -= 1
        if paren == 0 and tok.kind in ("stmt_end", "block_colon"):
            if cur:
                stmts.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        stmts.append(cur)
    return stmts


def _extract_method_params(stmt: list[_Token]) -> list[Param]:
    """Extract parameter list from a `METHOD ... Name (INPUT x AS T, ...)` header."""
    if not any(t.kind == "symbol" and t.value == "(" for t in stmt):
        return []
    start = next(i for i, t in enumerate(stmt) if t.kind == "symbol" and t.value == "(")
    depth = 0
    inner: list[_Token] = []
    for tok in stmt[start:]:
        if tok.kind == "symbol" and tok.value == "(":
            depth += 1
            if depth == 1:
                continue
        elif tok.kind == "symbol" and tok.value == ")":
            depth -= 1
            if depth == 0:
                break
        if depth >= 1:
            inner.append(tok)
    if not inner:
        return []
    groups: list[list[_Token]] = []
    cur: list[_Token] = []
    for tok in inner:
        if tok.kind == "symbol" and tok.value == ",":
            if cur:
                groups.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        groups.append(cur)

    params: list[Param] = []
    for grp in groups:
        idx = 0
        if idx < len(grp) and grp[idx].kind == "word" and grp[idx].value in (
            "input",
            "output",
            "input-output",
            "buffer",
            "table",
            "table-handle",
        ):
            idx += 1
        if idx >= len(grp) or grp[idx].kind != "word":
            continue
        name = grp[idx].raw
        ptype: str | None = None
        if idx + 2 < len(grp) and grp[idx + 1].kind == "word" and grp[idx + 1].value == "as":
            ptype = grp[idx + 2].raw
        params.append(Param(name=name, type=ptype))
    return params


def _short_class_name(full_name: str) -> str:
    return full_name.rsplit(".", 1)[-1]


def _normalize_run_target(raw_target: str) -> str:
    return raw_target.replace("\\", "/").strip()


def _parse_include_target(inner: str) -> str | None:
    """Extract the first path token inside `{path/to/file.i ...}`."""
    first = inner.split(None, 1)[0].strip().strip('"').strip("'")
    if not first:
        return None
    if _DYNAMIC_INCLUDE_RE.search(first):
        return first
    return first.replace("\\", "/")


def _is_temp_target(name: str, temp_tables: set[str], buffers: dict[str, tuple[str, bool]]) -> bool:
    low = name.lower()
    if low in temp_tables:
        return True
    buf = buffers.get(low)
    return buf is not None and buf[1]


def _resolve_table(name: str, buffers: dict[str, tuple[str, bool]]) -> tuple[str, bool]:
    """Return `(resolved_table_raw, was_buffer_or_temp)`."""
    low = name.lower()
    buf = buffers.get(low)
    if buf is not None:
        return buf[0], True
    return name, False


class _AblParser:
    def __init__(self, source: SourceFile, text: str) -> None:
        self.source = source
        self.text = text
        self.stem = posixpath.basename(source.rel).rsplit(".", 1)[0]
        self.is_include = source.rel.lower().endswith(".i")
        self.is_class = source.rel.lower().endswith(".cls")
        self.lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)

        self.module = Module(
            path=source.rel,
            language="abl",
            name=source.rel.rsplit(".", 1)[0],
            lines=self.lines,
        )
        self.unit = AblUnit(path=source.rel, stem=self.stem, is_include=self.is_include)
        self.entry_points: list[EntryPoint] = []
        self.frameworks: set[str] = {"openedge-abl"}

        self._usings: dict[str, str] = {}  # short_lower -> full_name
        self._var_types: dict[str, str] = {}  # var_lower -> type_raw
        self._active_tables: set[str] = set()  # lower table names seen in current scope
        self._active_table_list: list[str] = []
        self._table_scope_stack: list[tuple[set[str], list[str]]] = []
        self._http_request_builder_seen: set[str] = set()  # func.qualname values that built an HTTP request
        self._class_obj: Class | None = None
        self._class_short: str = ""
        self._is_web_handler: bool = False
        self._current_func: Function | None = None
        self._main_func: Function | None = None
        self._func_stack: list[tuple[str, Function]] = []  # ("procedure"|"function"|"method"|"constructor"|"destructor", func)
        self._block_depth: int = 0
        self._proc_block_depths: list[int] = []

    def _ensure_main_func(self, line: int) -> Function:
        if self._current_func is not None:
            return self._current_func
        if self._main_func is None:
            self._main_func = Function(
                qualname=self.stem,
                line=line,
                end_line=self.lines,
            )
            self.module.functions.append(self._main_func)
        return self._main_func

    def _record_effect(self, func: Function, effect: SideEffect) -> None:
        func.side_effects.append(effect)
        if effect.line > func.end_line:
            func.end_line = effect.line

    def _record_call(self, func: Function, name: str, line: int) -> None:
        if name not in func.calls:
            func.calls.append(name)
        if name not in func.call_sites or line < func.call_sites[name]:
            func.call_sites[name] = line

    def _push_func(self, kind: str, func: Function) -> None:
        self.module.functions.append(func)
        self._func_stack.append((kind, func))
        self._proc_block_depths.append(self._block_depth)
        self._table_scope_stack.append((set(self._active_tables), list(self._active_table_list)))
        self._active_tables = set()
        self._active_table_list = []
        self._current_func = func

    def _pop_func(self, line: int) -> None:
        if not self._func_stack:
            return
        _, func = self._func_stack.pop()
        self._proc_block_depths.pop()
        if self._table_scope_stack:
            self._active_tables, self._active_table_list = self._table_scope_stack.pop()
        if line > func.end_line:
            func.end_line = line
        self._current_func = self._func_stack[-1][1] if self._func_stack else None

    def _check_block_end(self, stmt: list[_Token]) -> bool:
        if not stmt or stmt[0].kind != "word" or stmt[0].value != "end":
            return False
        line = stmt[0].line
        if len(stmt) >= 2 and stmt[1].kind == "word":
            kind = stmt[1].value
            if kind in ("procedure", "function", "method", "constructor", "destructor"):
                if self._func_stack and self._func_stack[-1][0] == kind:
                    self._pop_func(line)
                return True
            if kind == "class":
                while self._func_stack:
                    self._pop_func(line)
                return True
        if self._proc_block_depths and self._block_depth == self._proc_block_depths[-1]:
            self._pop_func(line)
            return True
        if self._block_depth > 0:
            self._block_depth -= 1
        return True

    def _handle_using(self, stmt: list[_Token]) -> None:
        if len(stmt) < 2 or stmt[1].kind != "word":
            return
        target = stmt[1].raw
        short = target.rsplit(".", 1)[-1].lower()
        self._usings[short] = target
        self.module.imports[target.rsplit(".", 1)[-1]] = target
        if target.lower().startswith("openedge.web."):
            self.frameworks.add("pasoe")

    def _handle_class(self, stmt: list[_Token]) -> None:
        if len(stmt) < 2 or stmt[1].kind != "word":
            return
        full_name = stmt[1].raw
        short_name = _short_class_name(full_name)
        bases: list[str] = []
        for idx, tok in enumerate(stmt):
            if tok.kind == "word" and tok.value == "inherits" and idx + 1 < len(stmt):
                base_raw = stmt[idx + 1].raw
                resolved_base = self._usings.get(base_raw.lower(), base_raw)
                bases.append(resolved_base)
        self._class_short = short_name
        self.unit.class_name = short_name
        self._class_obj = Class(name=short_name, line=stmt[0].line, bases=bases)
        self.module.classes.append(self._class_obj)
        for base in bases:
            base_low = base.lower()
            if base_low == "openedge.web.webhandler" or base_low.endswith(".webhandler") or base_low == "webhandler":
                self._is_web_handler = True
                self.frameworks.add("pasoe")

    def _handle_method(self, stmt: list[_Token]) -> None:
        line = stmt[0].line
        # Find the method name right before `(`.
        paren_idx = next((i for i, t in enumerate(stmt) if t.kind == "symbol" and t.value == "("), len(stmt))
        if paren_idx < 2 or stmt[paren_idx - 1].kind != "word":
            return
        method_name = stmt[paren_idx - 1].raw
        qualname = f"{self._class_short}.{method_name}" if self._class_short else method_name
        params = _extract_method_params(stmt)
        func = Function(qualname=qualname, line=line, end_line=line, params=params)
        if self._class_obj is not None:
            self._class_obj.methods.append(method_name)
        self._push_func("method", func)

        if self._is_web_handler:
            http_method = _WEB_HANDLER_METHODS.get(method_name.lower())
            if http_method is not None:
                # Placeholder path keeps `exposable=False` until PASOE openedge.properties is mapped.
                path = f"/<{self._class_short}>"
                self.entry_points.append(
                    EntryPoint(
                        kind="http_route",
                        framework="pasoe",
                        handler=f"{self.source.rel}::{qualname}",
                        file=self.source.rel,
                        line=line,
                        name=f"{http_method} {path}",
                        method=http_method,
                        path=path,
                        params=list(params),
                    )
                )

    def _handle_constructor_destructor(self, stmt: list[_Token], kind: str) -> None:
        line = stmt[0].line
        name = stmt[0].raw
        qualname = f"{self._class_short}.{name}" if self._class_short else name
        params = _extract_method_params(stmt) if kind == "constructor" else []
        func = Function(qualname=qualname, line=line, end_line=line, params=params)
        if self._class_obj is not None:
            self._class_obj.methods.append(name)
        self._push_func(kind, func)

    def _handle_procedure_or_function(self, stmt: list[_Token], kind: str) -> None:
        if len(stmt) < 2 or stmt[1].kind != "word":
            return
        name = stmt[1].raw
        # Skip `PROCEDURE ... EXTERNAL` declarations without bodies.
        if any(t.kind == "word" and t.value == "external" for t in stmt[2:]):
            return
        qualname = name
        func = Function(qualname=qualname, line=stmt[0].line, end_line=stmt[0].line)
        self.unit.internal_procs[name.lower()] = qualname
        self._push_func(kind, func)

    def _handle_define(self, stmt: list[_Token]) -> None:
        idx = 1
        while idx < len(stmt) and stmt[idx].kind == "word" and stmt[idx].value in _DEF_MODIFIERS:
            idx += 1
        if idx >= len(stmt) or stmt[idx].kind != "word":
            return
        kw = stmt[idx].value
        if kw in ("temp-table", "work-table", "workfile") and idx + 1 < len(stmt) and stmt[idx + 1].kind == "word":
            tt_name = stmt[idx + 1].raw.lower()
            self.unit.temp_tables.add(tt_name)
            return
        if kw in ("variable", "var") and idx + 1 < len(stmt) and stmt[idx + 1].kind == "word":
            var_name = stmt[idx + 1].raw.lower()
            self.unit.local_vars.add(var_name)
            if idx + 3 < len(stmt) and stmt[idx + 2].kind == "word" and stmt[idx + 2].value == "as":
                self._var_types[var_name] = stmt[idx + 3].raw
            return
        if kw in ("buffer", "buf") and idx + 3 < len(stmt) and stmt[idx + 1].kind == "word":
            alias = stmt[idx + 1].raw.lower()
            for_idx = idx + 2
            if stmt[for_idx].kind == "word" and stmt[for_idx].value == "for":
                t_idx = for_idx + 1
                is_temp = False
                if t_idx < len(stmt) and stmt[t_idx].kind == "word" and stmt[t_idx].value in ("temp-table", "work-table"):
                    is_temp = True
                    t_idx += 1
                if t_idx < len(stmt) and stmt[t_idx].kind == "word":
                    target_raw = stmt[t_idx].raw
                    if target_raw.lower() in self.unit.temp_tables:
                        is_temp = True
                    self.unit.buffers[alias] = (target_raw, is_temp)
            return
        if kw in ("input", "output", "input-output", "return") and idx + 1 < len(stmt):
            p_idx = idx + 1
            if stmt[p_idx].kind == "word" and stmt[p_idx].value in ("parameter", "param"):
                p_idx += 1
            if p_idx < len(stmt) and stmt[p_idx].kind == "word":
                if stmt[p_idx].value in ("table", "table-handle") and p_idx + 2 < len(stmt):
                    if stmt[p_idx + 1].value == "for" and stmt[p_idx + 2].kind == "word":
                        self.unit.temp_tables.add(stmt[p_idx + 2].raw.lower())
                    return
                if stmt[p_idx].value == "buffer" and p_idx + 3 < len(stmt):
                    alias = stmt[p_idx + 1].raw.lower()
                    if stmt[p_idx + 2].value == "for" and stmt[p_idx + 3].kind == "word":
                        target_raw = stmt[p_idx + 3].raw
                        is_temp = target_raw.lower() in self.unit.temp_tables
                        self.unit.buffers[alias] = (target_raw, is_temp)
                    return
                p_name = stmt[p_idx].raw
                self.unit.local_vars.add(p_name.lower())
                if self._current_func is not None:
                    ptype = None
                    if p_idx + 2 < len(stmt) and stmt[p_idx + 1].kind == "word" and stmt[p_idx + 1].value == "as":
                        ptype = stmt[p_idx + 2].raw
                        self._var_types[p_name.lower()] = ptype
                    self._current_func.params.append(Param(name=p_name, type=ptype))

    def _note_active_table(self, table_raw: str) -> None:
        low = table_raw.lower()
        if low not in self._active_tables:
            self._active_tables.add(low)
            self._active_table_list.append(table_raw)

    def _handle_for_each(self, stmt: list[_Token], func: Function) -> None:
        idx = 0
        while idx < len(stmt):
            tok = stmt[idx]
            if tok.kind == "word" and tok.value in ("for", "each", "first", "last"):
                is_clause = tok.value in ("each", "first", "last") and (
                    idx == 0
                    or (stmt[idx - 1].kind == "word" and stmt[idx - 1].value == "for")
                    or (stmt[idx - 1].kind == "symbol" and stmt[idx - 1].value == ",")
                )
                if is_clause and idx + 1 < len(stmt) and stmt[idx + 1].kind == "word":
                    target_raw = stmt[idx + 1].raw
                    if not _is_temp_target(target_raw, self.unit.temp_tables, self.unit.buffers):
                        resolved, _ = _resolve_table(target_raw, self.unit.buffers)
                        self._note_active_table(resolved)
                        self._note_active_table(target_raw)
                        verb = f"for {tok.value}"
                        self._record_effect(
                            func,
                            SideEffect(
                                kind="db",
                                op="read",
                                call=f"FOR {tok.raw.upper()} {target_raw}",
                                line=tok.line,
                                detail=resolved,
                                verb=verb,
                            ),
                        )
            idx += 1

    def _handle_find(self, stmt: list[_Token], func: Function) -> None:
        idx = 1
        while idx < len(stmt) and stmt[idx].kind == "word" and stmt[idx].value in _FIND_MODIFIERS:
            idx += 1
        if idx >= len(stmt) or stmt[idx].kind != "word":
            return
        target_raw = stmt[idx].raw
        if _is_temp_target(target_raw, self.unit.temp_tables, self.unit.buffers):
            return
        resolved, _ = _resolve_table(target_raw, self.unit.buffers)
        self._note_active_table(resolved)
        self._note_active_table(target_raw)
        self._record_effect(
            func,
            SideEffect(
                kind="db",
                op="read",
                call=f"FIND {target_raw}",
                line=stmt[0].line,
                detail=resolved,
                verb="find",
            ),
        )

    def _handle_create(self, stmt: list[_Token], func: Function) -> None:
        if len(stmt) < 2 or stmt[1].kind != "word":
            return
        target_tok = stmt[1]
        low = target_tok.value
        if low in _HANDLE_CREATE_KINDS:
            return
        if low == "value":
            self._record_effect(
                func,
                SideEffect(kind="db", op="unknown", call="CREATE VALUE(...)", line=stmt[0].line, detail="", verb="create"),
            )
            return
        target_raw = target_tok.raw
        if _is_temp_target(target_raw, self.unit.temp_tables, self.unit.buffers):
            return
        resolved, _ = _resolve_table(target_raw, self.unit.buffers)
        self._note_active_table(resolved)
        self._note_active_table(target_raw)
        self._record_effect(
            func,
            SideEffect(
                kind="db",
                op="write",
                call=f"CREATE {target_raw}",
                line=stmt[0].line,
                detail=resolved,
                verb="create",
            ),
        )

    def _handle_delete(self, stmt: list[_Token], func: Function) -> None:
        if len(stmt) < 2 or stmt[1].kind != "word":
            return
        target_tok = stmt[1]
        low = target_tok.value
        if low in _HANDLE_DELETE_KINDS:
            return
        if low == "value":
            self._record_effect(
                func,
                SideEffect(kind="db", op="unknown", call="DELETE VALUE(...)", line=stmt[0].line, detail="", verb="delete"),
            )
            return
        target_raw = target_tok.raw
        if _is_temp_target(target_raw, self.unit.temp_tables, self.unit.buffers):
            return
        resolved, _ = _resolve_table(target_raw, self.unit.buffers)
        self._record_effect(
            func,
            SideEffect(
                kind="db",
                op="write",
                call=f"DELETE {target_raw}",
                line=stmt[0].line,
                detail=resolved,
                verb="delete",
            ),
        )

    def _handle_buffer_copy(self, stmt: list[_Token], func: Function) -> None:
        if len(stmt) < 2 or stmt[1].kind != "word":
            return
        src_raw = stmt[1].raw
        to_idx = next(
            (i for i in range(2, len(stmt)) if stmt[i].kind == "word" and stmt[i].value == "to"),
            -1,
        )
        if to_idx == -1 or to_idx + 1 >= len(stmt):
            self._record_effect(
                func,
                SideEffect(
                    kind="db",
                    op="unknown",
                    call=f"BUFFER-COPY {src_raw}",
                    line=stmt[0].line,
                    detail="",
                    verb="buffer-copy",
                ),
            )
            return
        target_tok = stmt[to_idx + 1]
        if target_tok.kind != "word":
            return
        target_raw = target_tok.raw
        if not _is_temp_target(src_raw, self.unit.temp_tables, self.unit.buffers):
            src_resolved, _ = _resolve_table(src_raw, self.unit.buffers)
            self._record_effect(
                func,
                SideEffect(
                    kind="db",
                    op="read",
                    call=f"BUFFER-COPY {src_raw}",
                    line=stmt[0].line,
                    detail=src_resolved,
                    verb="buffer-copy",
                ),
            )
        if not _is_temp_target(target_raw, self.unit.temp_tables, self.unit.buffers):
            target_resolved, _ = _resolve_table(target_raw, self.unit.buffers)
            self._note_active_table(target_resolved)
            self._note_active_table(target_raw)
            self._record_effect(
                func,
                SideEffect(
                    kind="db",
                    op="write",
                    call=f"BUFFER-COPY {src_raw} TO {target_raw}",
                    line=stmt[0].line,
                    detail=target_resolved,
                    verb="buffer-copy",
                ),
            )
        assign_idx = next(
            (i for i in range(to_idx + 2, len(stmt)) if stmt[i].kind == "word" and stmt[i].value == "assign"),
            -1,
        )
        if assign_idx != -1:
            self._handle_assign_pairs(stmt[assign_idx + 1 :], func, is_explicit_assign=True)
            self._scan_oo_and_http_calls(stmt[assign_idx + 1 :], func)

    def _classify_assign_target(self, target_tok: _Token, func: Function, prefix_call: str) -> None:
        raw = target_tok.raw
        if "." in raw:
            qual, _, _field = raw.partition(".")
            qual_low = qual.lower()
            if qual_low in _SYSTEM_HANDLES:
                return
            if _is_temp_target(qual, self.unit.temp_tables, self.unit.buffers):
                return
            if qual_low in self.unit.local_vars:
                return
            buf = self.unit.buffers.get(qual_low)
            if buf is not None:
                resolved = buf[0]
                self._record_effect(
                    func,
                    SideEffect(
                        kind="db",
                        op="write",
                        call=f"{prefix_call} {raw}",
                        line=target_tok.line,
                        detail=resolved,
                        verb="assign",
                    ),
                )
                return
            if qual_low in self._active_tables:
                self._record_effect(
                    func,
                    SideEffect(
                        kind="db",
                        op="write",
                        call=f"{prefix_call} {raw}",
                        line=target_tok.line,
                        detail=qual,
                        verb="assign",
                    ),
                )
                return
            # Unresolved qualifier (may be a buffer/temp-table from an include or an unknown handle).
            eff = SideEffect(
                kind="db",
                op="unknown",
                call=f"{prefix_call} {raw}",
                line=target_tok.line,
                detail=qual,
                verb="assign",
            )
            self._record_effect(func, eff)
            self.unit.unresolved_assigns.append(AblAssignRef(qualifier=qual_low, effect=eff, func_qualname=func.qualname))
            return

        # Unqualified target: ignore declared local variables/parameters.
        low = raw.lower()
        if low in self.unit.local_vars or low in _SYSTEM_HANDLES:
            return
        if self._active_table_list:
            eff = SideEffect(
                kind="db",
                op="unknown",
                call=f"{prefix_call} {raw}",
                line=target_tok.line,
                detail="",
                verb="assign",
            )
            self._record_effect(func, eff)

    def _handle_assign_pairs(self, tokens: list[_Token], func: Function, *, is_explicit_assign: bool) -> None:
        """Scan `target = expr` and indexed `target[i] = expr` pairs, skipping OO `obj:prop =`."""
        paren = 0
        bracket = 0
        i = 0
        n = len(tokens)
        label = "ASSIGN" if is_explicit_assign else "SET"
        while i < n:
            tok = tokens[i]
            if tok.kind == "symbol":
                if tok.value == "(":
                    paren += 1
                elif tok.value == ")" and paren > 0:
                    paren -= 1
                elif tok.value == "[":
                    bracket += 1
                elif tok.value == "]" and bracket > 0:
                    bracket -= 1
                i += 1
                continue
            if paren == 0 and bracket == 0 and tok.kind == "word":
                # Allow an optional ABL extent subscript `[expr]` between target and `=`.
                op_idx = i + 1
                if op_idx < n and tokens[op_idx].kind == "symbol" and tokens[op_idx].value == "[":
                    sub_depth = 1
                    op_idx += 1
                    while op_idx < n and sub_depth > 0:
                        if tokens[op_idx].kind == "symbol":
                            if tokens[op_idx].value == "[":
                                sub_depth += 1
                            elif tokens[op_idx].value == "]":
                                sub_depth -= 1
                        op_idx += 1
                    if sub_depth != 0:
                        i += 1
                        continue
                if op_idx < n and tokens[op_idx].kind == "symbol" and tokens[op_idx].value in ("=", "+=", "-="):
                    prev_sym = tokens[i - 1].value if i > 0 and tokens[i - 1].kind == "symbol" else ""
                    if prev_sym == ":":
                        i = op_idx + 1
                        continue
                    if i > 0 and tokens[i - 1].kind == "word" and tokens[i - 1].value in _NON_ASSIGN_STOP_WORDS:
                        i += 1
                        continue
                    self._classify_assign_target(tok, func, label)
                    i = op_idx + 1
                    continue
            i += 1

    def _handle_output(self, stmt: list[_Token], func: Function) -> None:
        idx = 1
        if idx < len(stmt) and stmt[idx].kind == "word" and stmt[idx].value in ("stream", "stream-handle"):
            idx += 2
        if idx >= len(stmt) or stmt[idx].kind != "word":
            return
        mode = stmt[idx].value
        if mode == "to":
            if idx + 1 >= len(stmt):
                return
            target_tok = stmt[idx + 1]
            if target_tok.kind == "word" and target_tok.value in _IGNORED_OUTPUT_TARGETS:
                return
            if target_tok.kind == "string" and target_tok.value.lower() in _IGNORED_OUTPUT_TARGETS:
                return
            if target_tok.kind == "word" and target_tok.value == "value":
                detail = ""
                call_text = "OUTPUT TO VALUE(...)"
            else:
                detail = target_tok.value if target_tok.kind == "string" else target_tok.raw
                call_text = f"OUTPUT TO {detail}"
            self._record_effect(
                func,
                SideEffect(kind="file", op="write", call=call_text, line=stmt[0].line, detail=detail, verb="output"),
            )
            return
        if mode == "through":
            if idx + 1 >= len(stmt):
                return
            cmd_tok = stmt[idx + 1]
            is_literal = cmd_tok.kind == "string"
            detail = cmd_tok.value if is_literal else cmd_tok.raw
            self._record_effect(
                func,
                SideEffect(
                    kind="process",
                    op="write",
                    call=f"OUTPUT THROUGH {detail}",
                    line=stmt[0].line,
                    detail=detail,
                    verb="output through" if is_literal else "dynamic",
                ),
            )

    def _handle_run(self, stmt: list[_Token], func: Function) -> None:
        if len(stmt) < 2:
            return
        target_tok = stmt[1]
        if target_tok.kind == "word" and target_tok.value == "value":
            self._record_effect(
                func,
                SideEffect(
                    kind="unresolved",
                    op="unknown",
                    call="RUN VALUE(...)",
                    line=stmt[0].line,
                    detail="",
                    verb="dynamic run",
                ),
            )
            return
        if target_tok.kind == "string":
            raw_target = _normalize_run_target(target_tok.value)
        elif target_tok.kind == "word" or (target_tok.kind == "symbol" and target_tok.value in (".", "/", "\\")):
            # Join adjacent path tokens such as `./save.p`, `../helpers/save.p`, or `helpers/delete-order.p`.
            parts = [target_tok.raw]
            j = 2
            while j < len(stmt):
                nxt = stmt[j]
                if nxt.spaced:
                    break
                if nxt.kind in ("word", "number") or (nxt.kind == "symbol" and nxt.value in ("/", "\\", ".", "-")):
                    parts.append(nxt.raw)
                    j += 1
                    continue
                break
            raw_target = _normalize_run_target("".join(parts))
        else:
            raw_repr = target_tok.raw or "expression"
            self._record_effect(
                func,
                SideEffect(
                    kind="unresolved",
                    op="unknown",
                    call=f"RUN {raw_repr}",
                    line=stmt[0].line,
                    detail="",
                    verb="dynamic run",
                ),
            )
            return
        if not raw_target:
            return
        base = posixpath.basename(raw_target).lower()
        if base == "smtpmail.p":
            self._record_effect(
                func,
                SideEffect(
                    kind="email",
                    op="write",
                    call=f"RUN {raw_target}",
                    line=stmt[0].line,
                    detail=raw_target,
                    verb="send",
                ),
            )
            return
        self._record_call(func, raw_target, stmt[0].line)
        self.unit.run_calls.append(AblRunRef(target=raw_target, line=stmt[0].line, func_qualname=func.qualname))

    def _scan_oo_and_http_calls(self, stmt: list[_Token], func: Function) -> None:
        saw_request_builder = False
        n = len(stmt)
        for i, tok in enumerate(stmt):
            if tok.kind != "symbol" or tok.value != ":":
                continue
            if i == 0 or i + 1 >= n:
                continue
            recv = stmt[i - 1]
            meth = stmt[i + 1]
            if recv.kind != "word" or meth.kind != "word":
                continue
            recv_low = recv.value
            meth_low = meth.value

            # `RequestBuilder:GET/POST/PUT/PATCH/DELETE(...)`
            if recv_low in ("requestbuilder", "openedge.net.http.requestbuilder") and meth_low in _HTTP_VERBS:
                saw_request_builder = True
                self._http_request_builder_seen.add(func.qualname)
                raw_slice = " ".join(t.raw for t in stmt[i + 1 : min(n, i + 12)])
                url_match = _URI_PARSE_RE.search(raw_slice) or _LITERAL_URL_RE.search(raw_slice)
                url = url_match.group(1) if url_match else ""
                op = "read" if meth_low in _HTTP_READ_VERBS else "write"
                self._record_effect(
                    func,
                    SideEffect(
                        kind="http_out",
                        op=op,
                        call=f"RequestBuilder:{meth.raw}",
                        line=meth.line,
                        detail=url,
                        verb=meth_low,
                    ),
                )
                continue

            # Dynamic buffer handle operations (`hBuf:BUFFER-DELETE()`, `hBuf:BUFFER-CREATE()`, `hBuf:BUFFER-COPY(...)`).
            if meth_low == "buffer-delete":
                self._record_effect(
                    func,
                    SideEffect(kind="db", op="write", call=f"{recv.raw}:BUFFER-DELETE", line=meth.line, detail="", verb="delete"),
                )
                continue
            if meth_low == "buffer-create":
                self._record_effect(
                    func,
                    SideEffect(kind="db", op="write", call=f"{recv.raw}:BUFFER-CREATE", line=meth.line, detail="", verb="create"),
                )
                continue
            if meth_low == "buffer-copy":
                self._record_effect(
                    func,
                    SideEffect(kind="db", op="unknown", call=f"{recv.raw}:BUFFER-COPY", line=meth.line, detail="", verb="buffer-copy"),
                )
                continue
            if meth_low == "query-prepare":
                self._record_effect(
                    func,
                    SideEffect(kind="db", op="unknown", call=f"{recv.raw}:QUERY-PREPARE", line=meth.line, detail="", verb="dynamic query"),
                )
                continue

            # `Client:Execute(...)` when no RequestBuilder verb was already recorded in this function.
            if meth_low == "execute" and recv_low in ("client", "oclient", "httpclient"):
                if not saw_request_builder and func.qualname not in self._http_request_builder_seen:
                    self._record_effect(
                        func,
                        SideEffect(kind="http_out", op="unknown", call=f"{recv.raw}:Execute", line=meth.line, detail="", verb="execute"),
                    )
                continue

            # Internal / typed OO method calls (`THIS-OBJECT:Helper(...)`, `oSvc:Method(...)`).
            if i + 2 < n and stmt[i + 2].kind == "symbol" and stmt[i + 2].value == "(":
                if recv_low == "this-object" and self._class_short:
                    self._record_call(func, f"{self._class_short}.{meth.raw}", meth.line)
                elif recv_low in self._var_types:
                    short_t = _short_class_name(self._var_types[recv_low])
                    self._record_call(func, f"{short_t}.{meth.raw}", meth.line)

    def _handle_include_token(self, tok: _Token, func: Function) -> None:
        target = _parse_include_target(tok.value)
        if not target:
            return
        self.module.imports[target] = target
        eff = SideEffect(
            kind="unresolved",
            op="unknown",
            call=f"{{{target}}}",
            line=tok.line,
            detail=target,
            verb="include",
        )
        self._record_effect(func, eff)
        self.unit.includes.append(AblIncludeRef(target=target, line=tok.line, func_qualname=func.qualname, effect=eff))

    def _analyze_statement(self, stmt: list[_Token]) -> None:
        # Handle inline include tokens anywhere in the statement.
        for tok in stmt:
            if tok.kind == "include":
                func = self._ensure_main_func(tok.line)
                self._handle_include_token(tok, func)

        # Strip standalone include tokens so leading keyword checks work cleanly.
        stmt = [t for t in stmt if t.kind != "include"]
        if not stmt:
            return

        first = stmt[0]
        if first.kind != "word":
            return
        kw = first.value

        # Handle `IF ... THEN <stmt>` and `ELSE <stmt>` prefixes by inspecting trailing clause.
        if kw == "if":
            then_idx = next((i for i, t in enumerate(stmt) if t.kind == "word" and t.value == "then"), -1)
            if then_idx != -1 and then_idx + 1 < len(stmt):
                self._analyze_statement(stmt[then_idx + 1 :])
            return
        if kw == "else" and len(stmt) > 1:
            self._analyze_statement(stmt[1:])
            return

        if self._check_block_end(stmt):
            return

        if kw == "using":
            self._handle_using(stmt)
            return
        if kw == "class":
            self._handle_class(stmt)
            return
        if kw == "method":
            self._handle_method(stmt)
            return
        if kw == "constructor":
            self._handle_constructor_destructor(stmt, "constructor")
            return
        if kw == "destructor":
            self._handle_constructor_destructor(stmt, "destructor")
            return
        if kw in ("procedure", "proc"):
            self._handle_procedure_or_function(stmt, "procedure")
            return
        if kw in ("function", "func"):
            self._handle_procedure_or_function(stmt, "function")
            return
        if kw in _DEF_KEYWORDS:
            self._handle_define(stmt)
            return
        if kw == "do":
            self._block_depth += 1
            return

        func = self._ensure_main_func(first.line)

        if kw == "for":
            self._handle_for_each(stmt, func)
            return
        if kw == "find":
            self._handle_find(stmt, func)
            return
        if kw == "create":
            self._handle_create(stmt, func)
            return
        if kw == "delete":
            self._handle_delete(stmt, func)
            return
        if kw == "buffer-copy":
            self._handle_buffer_copy(stmt, func)
            return
        if kw == "assign":
            self._handle_assign_pairs(stmt[1:], func, is_explicit_assign=True)
            self._scan_oo_and_http_calls(stmt[1:], func)
            return
        if kw == "output":
            self._handle_output(stmt, func)
            return
        if kw == "run":
            self._handle_run(stmt, func)
            return

        # Skip display/message prose statements for assignments, still check embedded OO calls.
        if kw not in ("message", "display", "disp", "return"):
            self._handle_assign_pairs(stmt, func, is_explicit_assign=False)
        self._scan_oo_and_http_calls(stmt, func)

    def run(self) -> FileResult:
        tokens, parse_err = _tokenize(self.text)
        for stmt in _split_statements(tokens):
            self._analyze_statement(stmt)

        if parse_err is not None:
            self.module.parse_error = str(parse_err)
            func = self._ensure_main_func(parse_err.line)
            self._record_effect(
                func,
                SideEffect(
                    kind="unresolved",
                    op="unknown",
                    call=f"parse error at line {parse_err.line}",
                    line=parse_err.line,
                    detail=str(parse_err),
                    verb="parse error",
                ),
            )

        # Standalone `.p` / `.w` files become batch `cli_command` entry points (not HTTP tools).
        if not self.is_class and not self.is_include:
            main = self._ensure_main_func(1)
            self.entry_points.append(
                EntryPoint(
                    kind="cli_command",
                    framework="openedge-abl",
                    handler=f"{self.source.rel}::{main.qualname}",
                    file=self.source.rel,
                    line=main.line,
                    name=self.stem,
                )
            )

        for func in self.module.functions:
            func.calls.sort()

        return FileResult(
            module=self.module,
            entry_points=self.entry_points,
            frameworks=self.frameworks,
            abl=self.unit,
        )


_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:/")


def _normalize_in_repo(path: str) -> str | None:
    """Normalize a repo-relative POSIX path, returning None for absolute or escaping paths."""
    norm = posixpath.normpath(path)
    if norm in ("", ".") or norm.startswith("/") or norm == ".." or norm.startswith("../"):
        return None
    if norm.startswith("./"):
        norm = norm[2:]
    return norm


def _resolve_repo_path(caller_path: str, target: str, by_rel_lower: dict[str, str], by_base_lower: dict[str, list[str]]) -> str | None:
    cleaned = target.replace("\\", "/").strip()
    if not cleaned or _DYNAMIC_INCLUDE_RE.search(cleaned):
        return None
    if cleaned.startswith("/") or _DRIVE_ABS_RE.match(cleaned):
        return None
    caller_dir = posixpath.dirname(caller_path)
    joined_raw = posixpath.join(caller_dir, cleaned) if caller_dir else cleaned
    joined = _normalize_in_repo(joined_raw)
    if joined is not None and joined.lower() in by_rel_lower:
        return by_rel_lower[joined.lower()]
    # Explicit `./` or `../` targets are strictly caller-relative and must not jump to repo root.
    if cleaned.startswith(("./", "../")) or cleaned in (".", ".."):
        return None
    repo_norm = _normalize_in_repo(cleaned)
    if repo_norm is not None and repo_norm.lower() in by_rel_lower:
        return by_rel_lower[repo_norm.lower()]
    # Explicit directory-qualified paths must not fall back to an unrelated same-named file.
    if "/" in cleaned:
        return None
    base_matches = by_base_lower.get(posixpath.basename(cleaned).lower(), [])
    if len(base_matches) == 1:
        return base_matches[0]
    return None


def link_abl(results: list[FileResult]) -> None:
    """Resolve ABL includes and `RUN` targets across scanned files in place.

    Includes that exist in the scanned repo propagate their `TEMP-TABLE` and
    `BUFFER` declarations into includers and clear their `unresolved` include
    markers (while adding a call edge if the include has code). Missing or
    dynamic includes and unresolved `RUN` calls remain `unresolved` so they
    are never classified `read_only`.
    """
    abl_results = [r for r in results if r.module.language == "abl" and r.abl is not None]
    if not abl_results:
        return

    by_path: dict[str, FileResult] = {r.module.path: r for r in abl_results}
    by_rel_lower: dict[str, str] = {r.module.path.lower(): r.module.path for r in abl_results}
    by_base_lower: dict[str, list[str]] = {}
    for r in abl_results:
        base = posixpath.basename(r.module.path).lower()
        by_base_lower.setdefault(base, []).append(r.module.path)

    # First resolve include graph and transitively collect declarations.
    resolved_includes: dict[str, dict[int, str]] = {}
    for r in abl_results:
        unit = r.abl
        assert unit is not None
        mapping: dict[int, str] = {}
        for idx, inc in enumerate(unit.includes):
            found = _resolve_repo_path(unit.path, inc.target, by_rel_lower, by_base_lower)
            if found is not None and found in by_path and found.lower().endswith(".i"):
                mapping[idx] = found
        resolved_includes[unit.path] = mapping

    def gather_decls(path: str, seen: set[str]) -> tuple[set[str], dict[str, tuple[str, bool]]]:
        if path in seen:
            return set(), {}
        seen.add(path)
        unit = by_path[path].abl
        assert unit is not None
        tts = set(unit.temp_tables)
        bufs = dict(unit.buffers)
        for inc_path in resolved_includes.get(path, {}).values():
            sub_tts, sub_bufs = gather_decls(inc_path, seen)
            tts |= sub_tts
            for k, v in sub_bufs.items():
                bufs.setdefault(k, v)
        return tts, bufs

    for r in abl_results:
        unit = r.abl
        assert unit is not None
        funcs_by_q = {f.qualname: f for f in r.module.functions}
        inc_map = resolved_includes[unit.path]

        # Clear unresolved include marker only when the `.i` file is present in the repo.
        for idx, inc_path in inc_map.items():
            inc_ref = unit.includes[idx]
            inc_mod = by_path[inc_path].module
            func = funcs_by_q.get(inc_ref.func_qualname)
            if func is not None and inc_ref.effect in func.side_effects:
                func.side_effects.remove(inc_ref.effect)
            if inc_mod.functions and func is not None:
                inc_entry = inc_mod.functions[0]
                if inc_entry.side_effects or inc_entry.calls:
                    call_key = f"{inc_path}::{inc_entry.qualname}"
                    if call_key not in func.calls:
                        func.calls.append(call_key)
                    func.call_sites.setdefault(call_key, inc_ref.line)

        # Re-check deferred `db` effects using declarations from included `.i` files.
        if inc_map:
            all_tts, all_bufs = gather_decls(unit.path, set())
            if all_tts or all_bufs:
                for func in r.module.functions:
                    kept: list[SideEffect] = []
                    for eff in func.side_effects:
                        if eff.kind == "db" and eff.detail:
                            q_low = eff.detail.lower()
                            buf = all_bufs.get(q_low)
                            if q_low in all_tts or (buf is not None and (buf[1] or buf[0].lower() in all_tts)):
                                continue
                            if buf is not None:
                                eff.detail = buf[0]
                                if eff.op == "unknown" and eff.verb == "assign":
                                    eff.op = "write"
                        kept.append(eff)
                    func.side_effects = kept

        # Check `RUN` calls: flag any target not resolving locally or to a scanned `.p`/`.w` file.
        for run_ref in unit.run_calls:
            func = funcs_by_q.get(run_ref.func_qualname)
            if func is None:
                continue
            if run_ref.target.lower() in unit.internal_procs:
                internal_q = unit.internal_procs[run_ref.target.lower()]
                if run_ref.target != internal_q:
                    if run_ref.target in func.calls:
                        func.calls.remove(run_ref.target)
                    if internal_q not in func.calls:
                        func.calls.append(internal_q)
                    func.call_sites.setdefault(internal_q, run_ref.line)
                    func.call_sites.pop(run_ref.target, None)
                continue
            found = _resolve_repo_path(unit.path, run_ref.target, by_rel_lower, by_base_lower)
            if found is not None:
                target_res = by_path[found]
                target_unit = target_res.abl
                if target_unit is not None and target_res.module.functions:
                    target_func = next(
                        (f for f in target_res.module.functions if f.qualname.lower() == target_unit.stem.lower()),
                        target_res.module.functions[0],
                    )
                    call_key = f"{found}::{target_func.qualname}"
                    if run_ref.target in func.calls:
                        func.calls.remove(run_ref.target)
                    if call_key not in func.calls:
                        func.calls.append(call_key)
                    func.call_sites.setdefault(call_key, run_ref.line)
                    func.call_sites.pop(run_ref.target, None)
                continue
            func.side_effects.append(
                SideEffect(
                    kind="unresolved",
                    op="unknown",
                    call=f"RUN {run_ref.target}",
                    line=run_ref.line,
                    detail=run_ref.target,
                    verb="call",
                )
            )
            if run_ref.line > func.end_line:
                func.end_line = run_ref.line

        for func in r.module.functions:
            func.calls.sort()


class AblAnalyzer:
    languages = ("abl",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        return _AblParser(source, text).run()
