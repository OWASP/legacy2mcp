"""VB.NET analyzer for `legacy2mcp analyze`, built on a hand-written scanner.

There is no standalone VB.NET grammar on PyPI, so this module tokenizes source
text (comments, strings, line continuations and attributes included) and walks
class/module and method blocks to recover the web surface and the .NET effects
that matter for legacy line-of-business applications:

- ASP.NET MVC / Web API actions from ``<HttpGet>``, ``<HttpPost>``, ``<Route>``
  and related attributes, including class-level route prefixes and
  ``<Authorize>`` / ``<AllowAnonymous>``;
- WebForms code-behind pages: ``Page_Load`` and ``Handles btnSave.Click`` event
  handlers, reported at the ``.aspx`` page's path;
- the nearest ``Web.config`` ``<authorization>`` rule that denies anonymous
  users;
- ADO.NET commands (``ExecuteNonQuery`` vs ``ExecuteReader``/``ExecuteScalar``),
  Entity Framework ``SaveChanges`` / SQL calls, typed DataSet
  ``TableAdapter.Update`` / ``Fill``;
- ``HttpWebRequest`` / ``WebClient`` / ``HttpClient``, ``SmtpClient``,
  ``File.WriteAllText`` (and the other ``File.*`` calls) and MSMQ
  ``MessageQueue.Send``.

Nothing from the scanned repository is compiled, imported or executed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import Class, EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile


class _ParseError(ValueError):
    """A construct the scanner cannot read; recorded on the module, never fatal."""


@dataclass(frozen=True)
class _Token:
    kind: str  # "word", "string", "number", "op", "nl"
    value: str
    line: int
    escaped: bool = False  # written as `[Sub]`, so a name and never a keyword


@dataclass
class _Attribute:
    name: str
    norm: str
    args: list[_Token]
    raw: str


@dataclass
class _State:
    var_types: dict[str, str] = field(default_factory=dict)
    string_vars: dict[str, str] = field(default_factory=dict)
    command_text: dict[str, str] = field(default_factory=dict)
    request_url: dict[str, str] = field(default_factory=dict)
    request_method: dict[str, str] = field(default_factory=dict)
    base_url: dict[str, str] = field(default_factory=dict)
    queue_path: dict[str, str] = field(default_factory=dict)

    def copy(self) -> _State:
        return _State(
            dict(self.var_types),
            dict(self.string_vars),
            dict(self.command_text),
            dict(self.request_url),
            dict(self.request_method),
            dict(self.base_url),
            dict(self.queue_path),
        )


@dataclass
class _Container:
    kind: str
    name: str
    line: int
    attrs: list[_Attribute]
    bases: list[str] = field(default_factory=list)
    method_names: list[str] = field(default_factory=list)
    fields: _State = field(default_factory=_State)
    route_prefix: str = ""
    class_authenticated: bool = False
    class_allow_anonymous: bool = False
    full_name: str = ""


_MODIFIERS = {
    "public", "private", "protected", "friend", "shared", "static", "readonly",
    "writeonly", "shadows", "overloads", "overrides", "overridable",
    "notoverridable", "mustoverride", "notinheritable", "partial", "async",
    "iterator", "withevents", "custom", "default", "widening", "narrowing",
}

_CONTAINER_KINDS = {"class", "module", "structure"}
_SKIP_BLOCKS = {"interface", "enum"}
_HTTP_METHOD_ATTRS = {
    "httpget": "GET",
    "httppost": "POST",
    "httpput": "PUT",
    "httpdelete": "DELETE",
    "httppatch": "PATCH",
    "httphead": "HEAD",
    "httpoptions": "OPTIONS",
}
_ROUTE_ATTRS = {"route", "routeprefix"}
_AUTH_ATTRS = {"authorize", "authorizeattribute"}
_ALLOW_ANONYMOUS_ATTRS = {"allowanonymous", "allowanonymousattribute"}
_NAMED_ROUTE_KEYS = {"template", "value", "path", "url", "route"}
_CONTROL_WORDS = {
    "if", "then", "else", "elseif", "end", "for", "each", "to", "next",
    "while", "do", "loop", "select", "case", "try", "catch", "finally",
    "using", "dim", "as", "byval", "byref", "optional", "handles",
    "implements", "inherits", "return", "throw", "await", "yield", "new",
    "of", "and", "or", "xor", "not", "mod", "is", "isnot", "like", "in",
    "with", "call", "exit", "continue", "goTo", "redim", "erase", "raiseevent",
    "addhandler", "removehandler", "syncLock", "throw", "until", "step",
}
_WRITE_FILE_METHODS = {
    "writealltext", "writeallbytes", "writealllines", "appendalltext",
    "appendalllines", "appendtext", "create", "createtext", "delete", "copy",
    "move", "replace", "openwrite",
}
_READ_FILE_METHODS = {
    "readalltext", "readalllines", "readallbytes", "readlines", "openread",
    "opentext",
}
_REQUEST_READ_METHODS = {"get", "getvalues", "getvalue", "item"}
_HTTP_READ_WEB_METHODS = {
    "downloadstring", "downloaddata", "downloadfile", "openread",
    "getstring", "getbytearray", "getstream", "getfromjson", "get",
}
_HTTP_WRITE_WEB_METHODS = {
    "uploadstring", "uploaddata", "uploadfile", "uploadvalues",
    "post", "postasjson", "put", "putasjson", "delete", "patch",
    "patchasjson",
}


# Characters VB.NET reads as their ASCII form outside a string.
_SAME_AS = {
    **{chr(ord(ch) + 0xFEE0): ch for ch in ".:!'"},  # full-width
    "\u2018": "'", "\u2019": "'", "\u0085": "\n", "\u2028": "\n", "\u2029": "\n",
}
_OPEN_PARENS = {"(", "\uff08"}
_CLOSE_PARENS = {")", "\uff09"}
_LINE_ENDS = "\r\n\u0085\u2028\u2029"
_CURLY_STRING = re.compile("[\u201c\u201d]([^\"\u201c\u201d\r\n]*)[\u201c\u201d]")


def _is_word_start(ch: str) -> bool:
    return ch.isalpha() or ch == "_"


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _tokenize(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    line = 1
    n = len(text)
    line_start = True
    while i < n:
        ch = _SAME_AS.get(text[i], text[i])
        if ch == "\r":
            i += 1
            continue
        if ch == "\n":
            tokens.append(_Token("nl", "\n", line))
            line += 1
            i += 1
            line_start = True
            continue
        if ch.isspace() or ch == "\u200b":
            i += 1
            continue
        if line_start and ch == "#":
            while i < n and text[i] not in _LINE_ENDS:
                i += 1
            continue
        if line_start and text[i:i + 3].lower() == "rem":
            j = i + 3
            if j >= n or not _is_word_char(text[j]):
                while i < n and text[i] not in _LINE_ENDS:
                    i += 1
                continue
        if ch == "'" and (text[i] == "'" or not text[i - 1:i].isalpha()):  # not an apostrophe in a word
            while i < n and text[i] not in _LINE_ENDS:
                i += 1
            continue
        if ch == "_" and (i + 1 >= n or not _is_word_char(text[i + 1])):
            j = i + 1
            while j < n and (text[j].isspace() or text[j] == "\u200b") and text[j] not in _LINE_ENDS:
                j += 1
            if j < n and _SAME_AS.get(text[j], text[j]) == "'":  # VB 16 allows a comment after the `_`
                while j < n and text[j] not in _LINE_ENDS:
                    j += 1
            if j < n and text[j] == "\r":
                j += 1
            if j < n and _SAME_AS.get(text[j], text[j]) == "\n":
                i = j + 1
                line += 1
                line_start = False
                continue
        curly = _CURLY_STRING.match(text, i)
        if curly:
            tokens.append(_Token("string", curly[1], line))
            i = curly.end()
            line_start = False
            continue
        if ch == '"' or (ch == "$" and i + 1 < n and text[i + 1] == '"'):
            start_line = line
            i += 2 if ch == "$" else 1
            parts: list[str] = []
            closed = False
            while i < n:
                c = text[i]
                if c == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        parts.append('"')
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                if c in "\r\n":
                    raise _ParseError(f"unterminated string at line {start_line}")
                parts.append(c)
                i += 1
            if not closed:
                raise _ParseError(f"unterminated string at line {start_line}")
            if i < n and text[i] in "cC" and (i + 1 >= n or not _is_word_char(text[i + 1])):
                i += 1
            tokens.append(_Token("string", "".join(parts), start_line))
            line_start = False
            continue
        if _is_word_start(ch):
            start = i
            while i < n and _is_word_char(text[i]):
                i += 1
            if text[start:i].lower() == "rem" and not (text[start - 1:start].isalnum() or text[start - 1:start] in {".", "!"}):
                while i < n and text[i] not in _LINE_ENDS:
                    i += 1
                continue
            tokens.append(_Token("word", text[start:i], line))
            line_start = False
            continue
        if ch == "[":
            j = i + 1
            while j < n and _is_word_char(text[j]):
                j += 1
            if j > i + 1 and j < n and text[j] == "]":
                tokens.append(_Token("word", text[i + 1:j], line, escaped=True))
                i = j + 1
                line_start = False
                continue
        if ch.isdigit():
            start = i
            while i < n and text[i].isdigit():
                i += 1
            if i + 1 < n and text[i] == "." and text[i + 1].isdigit():
                i += 1
                while i < n and text[i].isdigit():
                    i += 1
            tokens.append(_Token("number", text[start:i], line))
            line_start = False
            continue
        two = text[i:i + 2]
        if two in {":=", "<=", ">=", "<>", "+=", "-=", "*=", "/=", "&=", "=>"}:
            tokens.append(_Token("op", two, line))
            i += 2
            line_start = False
            continue
        tokens.append(_Token("op", ch, line))
        i += 1
        line_start = False
    return tokens


def _is_word(tok: _Token | None, value: str) -> bool:
    return tok is not None and tok.kind == "word" and tok.value.lower() == value


def _split_top(tokens: list[_Token], separator: str = ",") -> list[list[_Token]]:
    parts: list[list[_Token]] = []
    current: list[_Token] = []
    depth = 0
    for tok in tokens:
        if tok.kind == "op":
            if tok.value in "([{":
                depth += 1
            elif tok.value in ")]}":
                depth = max(0, depth - 1)
            elif tok.value == separator and depth == 0:
                parts.append(current)
                current = []
                continue
        current.append(tok)
    if current or parts:
        parts.append(current)
    return parts


def _render_tokens(tokens: list[_Token]) -> str:
    out: list[str] = []
    for tok in tokens:
        if tok.kind == "string":
            piece = '"' + tok.value.replace('"', '""') + '"'
        else:
            piece = tok.value
        if out and piece not in {",", ")", "]", "}"} and out[-1] not in {"(", "[", "{"}:
            if out[-1] == ",":
                out.append(" ")
            elif piece not in {".", ":"}:
                out.append(" ")
        out.append(piece)
    return "".join(out)


def _type_from_tokens(tokens: list[_Token]) -> str:
    """Last identifier of a dotted/generic type name: ``A.B(Of C)`` -> ``B``."""
    name = ""
    depth = 0
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == "op" and tok.value == "(":
            if i + 1 < len(tokens) and _is_word(tokens[i + 1], "of"):
                depth += 1
                i += 1
                continue
            break
        if tok.kind == "word":
            if depth == 0:
                name = tok.value
        i += 1
    return name


def _normalize_attr_name(name: str) -> str:
    low = name.lower()
    if low.endswith("attribute") and len(low) > len("attribute"):
        return low[: -len("attribute")]
    return low


def _paren_inner(tokens: list[_Token], open_idx: int) -> tuple[list[_Token], int]:
    depth = 0
    out: list[_Token] = []
    i = open_idx
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == "op" and tok.value == "(":
            depth += 1
            if depth > 1:
                out.append(tok)
        elif tok.kind == "op" and tok.value == ")":
            depth -= 1
            if depth == 0:
                return out, i + 1
            out.append(tok)
        else:
            out.append(tok)
        i += 1
    return out, i


def _attributes_from_group(group: list[_Token]) -> list[_Attribute]:
    """Turn the tokens inside ``<...>`` into attributes (empty for assembly attrs)."""
    attrs: list[_Attribute] = []
    for part in _split_top(group):
        if not part:
            continue
        if part[0].kind == "word" and part[0].value.lower() == "assembly":
            return []
        # A target prefix (Module:, Assembly:) is not an attribute we model.
        depth = 0
        target = False
        for tok in part:
            if tok.kind == "op" and tok.value in "([{":
                depth += 1
            elif tok.kind == "op" and tok.value in ")]}":
                depth = max(0, depth - 1)
            elif tok.kind == "op" and tok.value == ":" and depth == 0:
                target = True
                break
        if target:
            continue
        name_tokens: list[_Token] = []
        args_tokens: list[_Token] = []
        i = 0
        while i < len(part):
            tok = part[i]
            if tok.kind == "op" and tok.value == "(":
                args_tokens, _ = _paren_inner(part, i)
                break
            name_tokens.append(tok)
            i += 1
        words = [tok.value for tok in name_tokens if tok.kind == "word"]
        if not words:
            continue
        name = words[-1]
        raw_name = ".".join(words)
        args_render = _render_tokens(args_tokens) if args_tokens else ""
        raw = f"<{raw_name}({args_render})>" if args_tokens else f"<{raw_name}>"
        attrs.append(
            _Attribute(name=name, norm=_normalize_attr_name(name), args=args_tokens, raw=raw)
        )
    return attrs


def _top_level_named_split(tokens: list[_Token]) -> tuple[str | None, list[_Token]]:
    depth = 0
    for i, tok in enumerate(tokens):
        if tok.kind == "op" and tok.value in "([{":
            depth += 1
        elif tok.kind == "op" and tok.value in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "op" and tok.value in {"=", ":="}:
            key_words = [t.value for t in tokens[:i] if t.kind == "word"]
            return (key_words[-1].lower() if key_words else ""), tokens[i + 1:]
    return None, tokens


def _literal_string(tokens: list[_Token]) -> str | None:
    literals = [tok.value for tok in tokens if tok.kind == "string"]
    if not literals:
        return None
    return "".join(literals)


def _attribute_string(attr: _Attribute) -> str | None:
    groups = _split_top(attr.args) if attr.args else []
    positional: list[list[_Token]] = []
    for group in groups:
        if not group:
            continue
        key, rhs = _top_level_named_split(group)
        if key is None:
            positional.append(group)
        elif key in _NAMED_ROUTE_KEYS:
            val = _literal_string(rhs)
            if val is not None:
                return val
    for group in positional:
        val = _literal_string(group)
        if val is not None:
            return val
    return None


def _attribute_strings_all(attr: _Attribute) -> list[str]:
    groups = _split_top(attr.args) if attr.args else []
    values: list[str] = []
    for group in groups:
        _, rhs = _top_level_named_split(group)
        val = _literal_string(rhs)
        if val is not None:
            values.append(val)
    return values


def _expr_string(tokens: list[_Token], state: _State) -> str | None:
    if not tokens:
        return None
    while (
        len(tokens) >= 2
        and tokens[0].kind == "op"
        and tokens[0].value == "("
        and tokens[-1].kind == "op"
        and tokens[-1].value == ")"
    ):
        inner, after = _paren_inner(tokens, 0)
        if after != len(tokens):
            break
        tokens = inner
    if len(tokens) == 1 and tokens[0].kind == "word":
        return state.string_vars.get(tokens[0].value.lower())
    literals = [tok.value for tok in tokens if tok.kind == "string"]
    if literals:
        return "".join(literals)
    return None


def _strip_decl_prefix(tokens: list[_Token]) -> list[_Token]:
    i = 0
    prefixes = _MODIFIERS | {"dim", "const", "using", "static"}
    while i < len(tokens) and tokens[i].kind == "word" and tokens[i].value.lower() in prefixes:
        i += 1
    return tokens[i:]


def _find_top_word(tokens: list[_Token], value: str) -> int | None:
    depth = 0
    for i, tok in enumerate(tokens):
        if tok.kind == "op" and tok.value in "([{":
            depth += 1
        elif tok.kind == "op" and tok.value in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "word" and tok.value.lower() == value:
            return i
    return None


def _find_top_op(tokens: list[_Token], value: str) -> int | None:
    depth = 0
    for i, tok in enumerate(tokens):
        if tok.kind == "op" and tok.value in "([{":
            depth += 1
        elif tok.kind == "op" and tok.value in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "op" and tok.value == value:
            return i
    return None


def _constructor_parts(tokens: list[_Token]) -> tuple[str, list[list[_Token]]]:
    type_tokens: list[_Token] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == "op" and tok.value == "(":
            if i + 1 < len(tokens) and _is_word(tokens[i + 1], "of"):
                _, i = _paren_inner(tokens, i)
                continue
            inner, _ = _paren_inner(tokens, i)
            args = _split_top(inner) if inner else []
            return _type_from_tokens(type_tokens), args
        type_tokens.append(tok)
        i += 1
    return _type_from_tokens(type_tokens), []


def _arg_string(args: list[list[_Token]], index: int, state: _State) -> str | None:
    if index >= len(args):
        return None
    return _expr_string(args[index], state)


def _arg_simple_word(args: list[list[_Token]], index: int) -> str | None:
    if index >= len(args):
        return None
    arg = args[index]
    if len(arg) == 1 and arg[0].kind == "word":
        return arg[0].value.lower()
    return None


def _find_created_url(tokens: list[_Token], state: _State) -> str | None:
    for i, tok in enumerate(tokens):
        if tok.kind != "word" or tok.value.lower() not in {"webrequest", "httpwebrequest", "filewebrequest"}:
            continue
        if i + 2 >= len(tokens):
            continue
        if tokens[i + 1].value != "." or not _is_word(tokens[i + 2], "create"):
            continue
        j = i + 3
        if j < len(tokens) and tokens[j].kind == "op" and tokens[j].value == "(":
            inner, _ = _paren_inner(tokens, j)
            args = _split_top(inner) if inner else []
            url = _arg_string(args, 0, state)
            if url is not None:
                return url
    return None


def _apply_new(type_name: str, args: list[list[_Token]], name: str, state: _State) -> None:
    state.var_types[name] = type_name
    low = type_name.lower()
    if low.endswith("command"):
        val = _arg_string(args, 0, state)
        if val is not None:
            state.command_text[name] = val
            state.string_vars.pop(name, None)
    elif low.endswith("dataadapter"):
        val = _arg_string(args, 0, state)
        if val is None:
            word = _arg_simple_word(args, 0)
            if word and word in state.command_text:
                val = state.command_text[word]
        if val is not None:
            state.command_text[name] = val
    elif low == "messagequeue":
        val = _arg_string(args, 0, state)
        if val is not None:
            state.queue_path[name] = val


def _lhs_receiver_key(lhs_without_property: list[_Token]) -> str:
    words = [tok.value for tok in lhs_without_property if tok.kind == "word"]
    if len(words) >= 2 and words[0].lower() in {"me", "mybase", "myclass"}:
        words = words[1:]
    return words[-1].lower() if words else ""


def _apply_assignment(tokens: list[_Token], state: _State) -> bool:
    eq = _find_top_op(tokens, "=")
    if eq is None or eq == 0:
        return False
    lhs = tokens[:eq]
    rhs = tokens[eq + 1:]
    if not lhs or not rhs:
        return False
    if not all(t.kind == "word" or (t.kind == "op" and t.value == ".") for t in lhs):
        return False
    if lhs[0].kind == "word" and lhs[0].value.lower() in _CONTROL_WORDS:
        return False
    if len(lhs) == 1 and lhs[0].kind == "word":
        name = lhs[0].value.lower()
        if rhs[0].kind == "word" and rhs[0].value.lower() == "new":
            ty, args = _constructor_parts(rhs[1:])
            if ty:
                _apply_new(ty, args, name, state)
                return True
        url = _find_created_url(rhs, state)
        if url is not None:
            state.request_url[name] = url
            if name not in state.var_types or state.var_types[name].lower() not in {
                "httpwebrequest", "webrequest", "filewebrequest",
            }:
                state.var_types[name] = "HttpWebRequest"
            return True
        if any(t.kind == "word" and t.value.lower() == "createcommand" for t in rhs):
            state.var_types[name] = "SqlCommand"
            return True
        val = _expr_string(rhs, state)
        if val is not None:
            state.string_vars[name] = val
            cur_type = state.var_types.get(name, "").lower()
            if cur_type.endswith("command"):
                state.command_text[name] = val
        else:
            state.string_vars.pop(name, None)
            if state.var_types.get(name, "").lower().endswith("command"):
                state.command_text.pop(name, None)
        return True
    # Dotted property assignment: req.Method = "POST", cmd.CommandText = ...
    if not lhs or lhs[-1].kind != "word":
        return False
    if len(lhs) < 3 or lhs[-2].value != ".":
        return False
    prop = lhs[-1].value.lower()
    key = _lhs_receiver_key(lhs[:-2])
    val = _expr_string(rhs, state)
    if prop == "commandtext":
        if val is not None:
            state.command_text[key] = val
        else:
            word = _arg_simple_word([rhs], 0)
            if word and word in state.command_text:
                state.command_text[key] = state.command_text[word]
            else:
                state.command_text.pop(key, None)
    elif prop == "method":
        if val is not None:
            state.request_method[key] = val.upper()
    elif prop == "requesturi":
        if val is not None:
            state.request_url[key] = val
    elif prop == "baseaddress":
        if val is not None:
            state.base_url[key] = val
    return True


def _apply_variable_declarations(tokens: list[_Token], state: _State) -> None:
    body = _strip_decl_prefix(tokens)
    if not body:
        return
    for clause in _split_top(body):
        if not clause:
            continue
        eq = _find_top_op(clause, "=")
        lhs = clause[:eq] if eq is not None else clause
        rhs = clause[eq + 1:] if eq is not None else []
        as_idx = _find_top_word(lhs, "as")
        if as_idx is not None:
            name_tokens = lhs[:as_idx]
            after_as = lhs[as_idx + 1:]
        else:
            name_tokens = lhs
            after_as = []
        name_words = [tok.value for tok in name_tokens if tok.kind == "word"]
        if not name_words:
            continue
        name = name_words[-1].lower()
        explicit_type = ""
        constructor_type = ""
        ctor_args: list[list[_Token]] = []
        if after_as:
            if after_as[0].kind == "word" and after_as[0].value.lower() == "new":
                constructor_type, ctor_args = _constructor_parts(after_as[1:])
            else:
                explicit_type = _type_from_tokens(after_as)
        if rhs and rhs[0].kind == "word" and rhs[0].value.lower() == "new":
            constructor_type, ctor_args = _constructor_parts(rhs[1:])
        if constructor_type:
            _apply_new(constructor_type, ctor_args, name, state)
        elif explicit_type:
            state.var_types[name] = explicit_type
        url = _find_created_url(rhs, state) if rhs else None
        if url is not None:
            state.request_url[name] = url
            if not explicit_type:
                state.var_types[name] = "HttpWebRequest"
        if not constructor_type and rhs:
            if any(t.kind == "word" and t.value.lower() == "createcommand" for t in rhs):
                state.var_types.setdefault(name, "SqlCommand")
            val = _expr_string(rhs, state)
            if val is not None:
                state.string_vars[name] = val
                if state.var_types.get(name, "").lower().endswith("command"):
                    state.command_text[name] = val
        if not explicit_type and not constructor_type and url is None and not (rhs and any(
            t.kind == "word" and t.value.lower() == "createcommand" for t in rhs
        )):
            # ``Dim reader = cmd.ExecuteReader()`` — no useful static type.
            pass


def _normalize_method(method: str) -> str:
    low = method.lower()
    for suffix in ("taskasync", "async"):
        if low.endswith(suffix) and len(low) > len(suffix):
            return low[: -len(suffix)]
    return low


def _receiver_keys(segments: list[str]) -> list[str]:
    if not segments:
        return []
    lower = [seg.lower() for seg in segments]
    if lower[0] in {"me", "mybase", "myclass"}:
        return lower[1:]
    return lower


def _lookup_receiver(segments: list[str] | None, state: _State) -> tuple[str, str]:
    if not segments:
        return "", ""
    keys = _receiver_keys(segments)
    for key in keys:
        if (
            key in state.var_types
            or key in state.command_text
            or key in state.request_url
            or key in state.queue_path
            or key in state.base_url
        ):
            return key, state.var_types.get(key, "")
    return (keys[0] if keys else ""), ""


def _sql_side_effect(
    sql: str,
    call: str,
    line: int,
    fallback_op: str,
    fallback_verb: str,
) -> SideEffect:
    if sql:
        parsed = sql_effect(sql)
        if parsed is not None:
            op, detail, verb = parsed
            return SideEffect("db", op, call, line, detail=detail, verb=verb)
        stripped = sql.strip()
        if stripped:
            match = re.match(r"(?i)^(?:exec(?:ute)?)\s+([A-Za-z_][\w.]*)", stripped)
            if match:
                return SideEffect("db", "write", call, line, detail=match.group(1), verb="EXEC")
    return SideEffect("db", fallback_op, call, line, detail="", verb=fallback_verb)


def _looks_like_ef(
    receiver_segments: list[str] | None,
    receiver_type: str,
    key: str,
    state: _State,
    ctx: _Container | None,
) -> bool:
    low_type = receiver_type.lower()
    if low_type == "dbcontext" or low_type == "objectcontext" or low_type.endswith("context") or low_type.endswith("entities"):
        return True
    if ctx and any(base.lower() in {"dbcontext", "objectcontext"} for base in ctx.bases):
        if not receiver_segments or receiver_segments[0].lower() in {"me", "mybase", "myclass"}:
            return True
    if key in {"db", "_db", "context", "_context", "ctx", "entities", "_entities"}:
        return True
    return False


def _dbset_detail(receiver_segments: list[str] | None, receiver_type: str) -> str:
    if receiver_segments:
        last = receiver_segments[-1]
        if last.lower() not in {"me", "mybase", "myclass"}:
            return last
    return receiver_type or "Entity Framework"


def _resolve_http_url(
    raw_url: str,
    key: str,
    state: _State,
    explicit_base_url: str,
) -> str:
    base = explicit_base_url or state.base_url.get(key, "")
    if base and raw_url and not re.match(r"(?i)^[a-z][a-z0-9+.-]*://", raw_url):
        return base.rstrip("/") + "/" + raw_url.lstrip("/")
    return raw_url or base


def _classify_effect(
    receiver_segments: list[str] | None,
    receiver_display: str,
    receiver_type: str,
    key: str,
    method: str,
    method_low: str,
    args: list[list[_Token]],
    state: _State,
    call: str,
    line: int,
    explicit_url: str,
    explicit_method: str,
    explicit_command_text: str,
    explicit_queue_path: str,
    explicit_base_url: str,
    ctx: _Container | None,
) -> SideEffect | None:
    rtype = receiver_type.lower()
    last_seg = receiver_segments[-1].lower() if receiver_segments else ""
    command_text = explicit_command_text or (state.command_text.get(key, "") if key else "")
    queue_path = explicit_queue_path or (state.queue_path.get(key, "") if key else "")

    # Running another program: Process.Start, a ProcessStartInfo started
    # through a Process, and VB's Shell(). Any argument that isn't a string
    # literal makes the command dynamic, so high-risk.
    is_process_start = method_low == "start" and (
        last_seg == "process" or rtype in {"process", "system.diagnostics.process"}
    )
    is_shell = method_low == "shell" and last_seg in {"", "interaction", "microsoft.visualbasic.interaction"}
    if is_process_start or is_shell:
        # Only an argument that is a single string literal counts: `"/c " & cmd`
        # has a literal part but is built at run time.
        command = [
            args[i][0].value if len(args[i]) == 1 and args[i][0].kind == "string" else None
            for i in range(min(len(args), 1 if is_shell else 2))
        ]
        literal = bool(command) and None not in command
        return SideEffect("process", "write", call, line,
                          detail=" ".join(command)[:120] if literal else "",
                          verb=method_low if literal else "dynamic")

    # ADO.NET commands
    if rtype.endswith("command") or (key and state.var_types.get(key, "").lower().endswith("command")):
        if method_low == "executenonquery":
            return _sql_side_effect(command_text, call, line, "write", "execute")
        if method_low in {"executereader", "executescalar", "executexmlreader"}:
            return _sql_side_effect(command_text, call, line, "read", "read")

    # Typed DataSet TableAdapter and DbDataAdapter
    if rtype.endswith("tableadapter"):
        table = receiver_type[: -len("TableAdapter")] if len(receiver_type) > len("TableAdapter") else ""
        if method_low == "update" or method_low.startswith("update"):
            return SideEffect("db", "write", call, line, detail=table, verb="UPDATE")
        if method_low in {"insert", "delete"}:
            return SideEffect("db", "write", call, line, detail=table, verb=method_low.upper())
        if method_low.startswith("fill") or method_low.startswith("getdata"):
            return SideEffect("db", "read", call, line, detail=table, verb="SELECT")
    if rtype.endswith("dataadapter"):
        if method_low.startswith("fill"):
            return _sql_side_effect(command_text, call, line, "read", "fill")
        if method_low == "update":
            return _sql_side_effect(command_text, call, line, "write", "UPDATE")

    # Entity Framework
    if method_low == "savechanges":
        detail = receiver_type if rtype and rtype not in {"dbcontext", "objectcontext"} else "Entity Framework"
        return SideEffect("db", "write", call, line, detail=detail, verb="SAVE")
    if method_low in {"executesqlcommand", "executesqlraw", "executesqlinterpolated"}:
        sql = _arg_string(args, 0, state) or ""
        return _sql_side_effect(sql, call, line, "write", "execute")
    if method_low in {"sqlquery", "fromsqlraw", "fromsqlinterpolated", "fromsql"}:
        sql = _arg_string(args, 0, state) or ""
        return _sql_side_effect(sql, call, line, "read", "SELECT")
    if method_low in {"add", "addrange", "update", "updaterange", "remove", "removerange"} and _looks_like_ef(
        receiver_segments, receiver_type, key, state, ctx
    ):
        detail = _dbset_detail(receiver_segments, receiver_type)
        verb = {
            "add": "INSERT", "addrange": "INSERT", "update": "UPDATE",
            "updaterange": "UPDATE", "remove": "DELETE", "removerange": "DELETE",
        }[method_low]
        return SideEffect("db", "write", call, line, detail=detail, verb=verb)
    if method_low in {
        "find", "first", "firstordefault", "single", "singleordefault", "tolist",
        "count", "any", "longcount",
    } and _looks_like_ef(receiver_segments, receiver_type, key, state, ctx):
        detail = _dbset_detail(receiver_segments, receiver_type)
        return SideEffect("db", "read", call, line, detail=detail, verb="SELECT")

    # WebClient
    if rtype == "webclient":
        raw_url = _arg_string(args, 0, state) or explicit_url
        url = _resolve_http_url(raw_url, key, state, explicit_base_url)
        if method_low in _HTTP_READ_WEB_METHODS:
            return SideEffect("http_out", "read", call, line, detail=url, verb="get")
        if method_low in _HTTP_WRITE_WEB_METHODS:
            if method_low.startswith("post"):
                verb = "POST"
            elif method_low.startswith("put"):
                verb = "PUT"
            elif method_low.startswith("delete"):
                verb = "DELETE"
            elif method_low.startswith("patch"):
                verb = "PATCH"
            else:
                verb = "POST"
                if len(args) >= 3:
                    declared = _arg_string(args, 1, state)
                    if declared and declared.upper() in {"POST", "PUT", "PATCH", "DELETE", "GET"}:
                        verb = declared.upper()
            return SideEffect("http_out", "write", call, line, detail=url, verb=verb.lower())

    # HttpClient
    if rtype == "httpclient":
        url = _resolve_http_url(_arg_string(args, 0, state) or explicit_url, key, state, explicit_base_url)
        if method_low.startswith("get") or method_low == "getfromjson":
            return SideEffect("http_out", "read", call, line, detail=url, verb="get")
        for prefix in ("post", "put", "delete", "patch"):
            if method_low.startswith(prefix):
                return SideEffect("http_out", "write", call, line, detail=url, verb=prefix)
        if method_low == "send":
            return SideEffect("http_out", "unknown", call, line, detail=url, verb="send")

    # HttpWebRequest / WebRequest
    if rtype in {"httpwebrequest", "webrequest", "filewebrequest"}:
        if method_low == "getresponse":
            verb = (explicit_method or state.request_method.get(key, "") or "GET").upper()
            url = explicit_url or (state.request_url.get(key, "") if key else "")
            if verb in {"GET", "HEAD", "OPTIONS", "TRACE"}:
                op = "read"
            elif verb in {"POST", "PUT", "PATCH", "DELETE"}:
                op = "write"
            else:
                op = "unknown"
            return SideEffect("http_out", op, call, line, detail=url, verb=verb.lower())

    # SmtpClient / SmtpMail
    if rtype in {"smtpclient", "smtpmail"} and method_low in {"send", "sendmail"}:
        return SideEffect("email", "write", call, line, detail="", verb=method_low)

    # System.IO.File / My.Computer.FileSystem
    if last_seg in {"file", "filesystem"} or rtype in {"file", "filesystem"}:
        if method_low in _WRITE_FILE_METHODS:
            index = 0
            if method_low in {"copy", "move"} and len(args) >= 2:
                index = 1
            detail = _arg_string(args, index, state) or ""
            return SideEffect("file", "write", call, line, detail=detail, verb=method_low)
        if method_low in _READ_FILE_METHODS:
            detail = _arg_string(args, 0, state) or ""
            return SideEffect("file", "read", call, line, detail=detail, verb=method_low)
    if rtype == "fileinfo" and method_low == "delete":
        detail = _arg_string(args, 0, state) or ""
        return SideEffect("file", "write", call, line, detail=detail, verb="delete")

    # MSMQ MessageQueue
    if rtype == "messagequeue" or (key and key in state.queue_path) or queue_path:
        queue_detail = queue_path or "MSMQ"
        if method_low in {"send", "sendmail"}:
            return SideEffect("queue", "write", call, line, detail=queue_detail, verb="send")
        if method_low in {"receive", "peek", "getallmessages", "beginreceive"}:
            return SideEffect("queue", "read", call, line, detail=queue_detail, verb=method_low)

    return None


def _call_return_context(
    receiver_segments: list[str] | None,
    receiver_type: str,
    method_low: str,
    args: list[list[_Token]],
    state: _State,
) -> tuple[str, str, str, str, str, str]:
    """(type, url, method, command_text, queue_path, base_url) for a chained call."""
    last_seg = receiver_segments[-1].lower() if receiver_segments else ""
    rtype = receiver_type.lower()
    if method_low in {"create", "createhttp"} and (
        last_seg in {"webrequest", "httpwebrequest", "filewebrequest"}
        or rtype in {"webrequest", "httpwebrequest", "filewebrequest"}
    ):
        url = _arg_string(args, 0, state) or ""
        if last_seg == "filewebrequest" or rtype == "filewebrequest":
            return "FileWebRequest", url, "", "", "", ""
        return "HttpWebRequest", url, "", "", "", ""
    if method_low == "createcommand" and (rtype.endswith("connection") or "connection" in rtype):
        return "SqlCommand", "", "", "", "", ""
    if method_low == "createcommand" and last_seg and "connection" in last_seg:
        return "SqlCommand", "", "", "", "", ""
    return "", "", "", "", "", ""


def _add_request_param(
    params_found: dict[str, Param],
    name: str | None,
    location: str,
) -> None:
    if not name:
        return
    params_found.setdefault(
        name.lower(),
        Param(name=name, type=None, required=False, location=location),
    )


def _call_target(
    receiver_segments: list[str] | None,
    receiver_display: str,
    method: str,
    state: _State,
    ctx: _Container | None,
    explicit_type: str,
) -> str:
    if receiver_segments is None:
        return f"{receiver_display}.{method}" if receiver_display else method
    if not receiver_segments:
        return f"this.{method}" if ctx else method
    if len(receiver_segments) == 1 and receiver_segments[0].lower() in {"me", "mybase", "myclass"}:
        return f"this.{method}"
    keys = _receiver_keys(receiver_segments)
    root_key = keys[0] if keys else ""
    root_type = state.var_types.get(root_key, "") if root_key else ""
    if not root_type and explicit_type:
        root_type = explicit_type
    if root_type:
        return f"{root_type}.{method}"
    if len(receiver_segments) == 1:
        return f"{receiver_segments[0]}.{method}"
    if receiver_segments[0].lower() in {"system", "microsoft", "my"}:
        return f"{receiver_segments[-1]}.{method}"
    return f"{receiver_segments[-1]}.{method}"


def _handle_call(
    receiver_segments: list[str] | None,
    receiver_display: str,
    explicit_type: str,
    explicit_url: str,
    explicit_method: str,
    explicit_command_text: str,
    explicit_queue_path: str,
    explicit_base_url: str,
    method_tok: _Token,
    args: list[list[_Token]],
    state: _State,
    ctx: _Container | None,
    effects: list[SideEffect],
    calls: dict[str, int],
    params_found: dict[str, Param],
) -> tuple[str, str, str, str, str, str]:
    method = method_tok.value
    method_low = _normalize_method(method)
    key, found_type = _lookup_receiver(receiver_segments, state)
    rtype = explicit_type or found_type
    display_call = f"{receiver_display}.{method}" if receiver_display else method

    # HTTP request inputs read directly from Request.*.
    if receiver_segments:
        last_seg = receiver_segments[-1].lower()
        if last_seg == "request" and method_low in {"form", "querystring", "cookies", "headers", "item"}:
            location = {
                "form": "form", "querystring": "query", "cookies": "cookie",
                "headers": "header", "item": "query",
            }[method_low]
            _add_request_param(params_found, _arg_string(args, 0, state), location)
        elif last_seg in {"form", "querystring", "cookies", "headers"} and method_low in _REQUEST_READ_METHODS:
            location = {
                "form": "form", "querystring": "query", "cookies": "cookie",
                "headers": "header",
            }[last_seg]
            _add_request_param(params_found, _arg_string(args, 0, state), location)

    target = _call_target(receiver_segments, receiver_display, method, state, ctx, explicit_type)
    if target:
        calls.setdefault(target, method_tok.line)

    effect = _classify_effect(
        receiver_segments,
        receiver_display,
        rtype,
        key,
        method,
        method_low,
        args,
        state,
        display_call,
        method_tok.line,
        explicit_url,
        explicit_method,
        explicit_command_text,
        explicit_queue_path,
        explicit_base_url,
        ctx,
    )
    if effect is not None:
        effects.append(effect)

    return _call_return_context(receiver_segments, rtype, method_low, args, state)


def _scan_postfix(
    tokens: list[_Token],
    i: int,
    receiver_segments: list[str] | None,
    receiver_display: str,
    expr_type: str,
    expr_url: str,
    expr_method: str,
    expr_command_text: str,
    expr_queue_path: str,
    expr_base_url: str,
    state: _State,
    ctx: _Container | None,
    effects: list[SideEffect],
    calls: dict[str, int],
    params_found: dict[str, Param],
) -> int:
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind != "op" or tok.value != "." or i + 1 >= n or tokens[i + 1].kind != "word":
            break
        member_tok = tokens[i + 1]
        j = i + 2
        if (
            j + 1 < n
            and tokens[j].kind == "op"
            and tokens[j].value == "("
            and _is_word(tokens[j + 1], "of")
        ):
            _, j = _paren_inner(tokens, j)
        if j < n and tokens[j].kind == "op" and tokens[j].value == "(":
            inner, after = _paren_inner(tokens, j)
            args = _split_top(inner) if inner else []
            for arg in args:
                _scan_expression(arg, state, ctx, effects, calls, params_found)
            ret = _handle_call(
                receiver_segments,
                receiver_display,
                expr_type,
                expr_url,
                expr_method,
                expr_command_text,
                expr_queue_path,
                expr_base_url,
                member_tok,
                args,
                state,
                ctx,
                effects,
                calls,
                params_found,
            )
            receiver_display = (
                f"{receiver_display}.{member_tok.value}" if receiver_display else member_tok.value
            )
            receiver_segments = None
            (
                expr_type,
                expr_url,
                expr_method,
                expr_command_text,
                expr_queue_path,
                expr_base_url,
            ) = ret
            i = after
            continue
        if receiver_segments is not None:
            receiver_segments = [*receiver_segments, member_tok.value]
        receiver_display = (
            f"{receiver_display}.{member_tok.value}" if receiver_display else member_tok.value
        )
        i = j
    return i


def _scan_new_chain(
    tokens: list[_Token],
    start: int,
    state: _State,
    ctx: _Container | None,
    effects: list[SideEffect],
    calls: dict[str, int],
    params_found: dict[str, Param],
) -> int:
    n = len(tokens)
    i = start + 1
    type_words: list[str] = []
    args: list[list[_Token]] = []
    while i < n:
        tok = tokens[i]
        if tok.kind == "word":
            type_words.append(tok.value)
            i += 1
            continue
        if tok.kind == "op" and tok.value == ".":
            i += 1
            continue
        if tok.kind == "op" and tok.value == "(":
            if i + 1 < n and _is_word(tokens[i + 1], "of"):
                _, i = _paren_inner(tokens, i)
                continue
            inner, after = _paren_inner(tokens, i)
            args = _split_top(inner) if inner else []
            i = after
            break
        break
    type_name = type_words[-1] if type_words else ""
    for arg in args:
        _scan_expression(arg, state, ctx, effects, calls, params_found)
    expr_type = type_name
    expr_command_text = ""
    expr_queue_path = ""
    low_type = type_name.lower()
    if low_type.endswith("command"):
        expr_command_text = _arg_string(args, 0, state) or ""
    elif low_type == "messagequeue":
        expr_queue_path = _arg_string(args, 0, state) or ""
    display = f"New {type_name}" if type_name else "New"
    return _scan_postfix(
        tokens, i, None, display, expr_type, "", "", expr_command_text,
        expr_queue_path, "", state, ctx, effects, calls, params_found,
    )


def _scan_word_chain(
    tokens: list[_Token],
    start: int,
    state: _State,
    ctx: _Container | None,
    effects: list[SideEffect],
    calls: dict[str, int],
    params_found: dict[str, Param],
) -> int:
    word_tok = tokens[start]
    word = word_tok.value
    low = word.lower()
    n = len(tokens)
    i = start + 1
    if low in {"ctype", "trycast", "directcast", "gettype", "nameof", "typeof"} and (
        i < n and tokens[i].kind == "op" and tokens[i].value == "("
    ):
        inner, after = _paren_inner(tokens, i)
        args = _split_top(inner) if inner else []
        for arg in args:
            _scan_expression(arg, state, ctx, effects, calls, params_found)
        cast_type = ""
        cast_url = ""
        if low in {"ctype", "trycast", "directcast"} and len(args) >= 2:
            cast_type = _type_from_tokens(args[-1])
            cast_url = _find_created_url(args[0], state) or ""
        return _scan_postfix(
            tokens, after, None, word, cast_type, cast_url, "", "", "", "",
            state, ctx, effects, calls, params_found,
        )
    if i < n and tokens[i].kind == "op" and tokens[i].value == "(":
        inner, after = _paren_inner(tokens, i)
        args = _split_top(inner) if inner else []
        for arg in args:
            _scan_expression(arg, state, ctx, effects, calls, params_found)
        ret = _handle_call(
            [], "", "", "", "", "", "", "", word_tok, args, state, ctx,
            effects, calls, params_found,
        )
        return _scan_postfix(
            tokens, after, None, word, *ret, state, ctx, effects, calls, params_found,
        )
    return _scan_postfix(
        tokens, i, [word], word, "", "", "", "", "", "",
        state, ctx, effects, calls, params_found,
    )


def _scan_expression(
    tokens: list[_Token],
    state: _State,
    ctx: _Container | None,
    effects: list[SideEffect],
    calls: dict[str, int],
    params_found: dict[str, Param],
) -> None:
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind != "word":
            i += 1
            continue
        low = tok.value.lower()
        if low == "new":
            i = _scan_new_chain(tokens, i, state, ctx, effects, calls, params_found)
            continue
        if low in _CONTROL_WORDS:
            i += 1
            continue
        i = _scan_word_chain(tokens, i, state, ctx, effects, calls, params_found)


def _join_route(prefix: str, suffix: str) -> str:
    p = (prefix or "").strip()
    s = (suffix or "").strip()
    if s.startswith(("~/", "/")):
        return "/" + s.lstrip("~/").lstrip("/")
    if p.startswith("~/"):
        p = p[2:]
    parts = [part.strip("/") for part in (p, s) if part and part.strip("/")]
    return "/" + "/".join(parts) if parts else "/"


def _normalize_route(path: str, controller_name: str, action_name: str) -> str:
    route = re.sub(r"\[controller\]", controller_name, path, flags=re.IGNORECASE)
    route = re.sub(r"\[action\]", action_name, route, flags=re.IGNORECASE)
    route = re.sub(r"\{\*?(\w+)(?::[^{}]+)?\??\}", r"{\1}", route)
    route = re.sub(r"/{2,}", "/", route)
    if not route.startswith("/"):
        route = "/" + route
    if len(route) > 1:
        route = route.rstrip("/") or "/"
    return route


class _Parser:
    def __init__(
        self,
        rel: str,
        tokens: list[_Token],
        module: Module,
        result: FileResult,
        web_config_marker: str | None,
    ) -> None:
        self.rel = rel
        self.tokens = tokens
        self.module = module
        self.result = result
        self.web_config_marker = web_config_marker
        self.pos = 0
        self.errors: list[str] = []
        self.class_models: dict[str, Class] = {}
        self._after_paren: dict[int, int] = {}  # index of "(" -> index after its ")"
        unclosed: list[int] = []
        for i, tok in enumerate(tokens):
            if tok.kind == "op" and tok.value in _OPEN_PARENS:
                unclosed.append(i)
            elif tok.kind == "op" and tok.value in _CLOSE_PARENS and unclosed:
                self._after_paren[unclosed.pop()] = i + 1

    def parse(self) -> None:
        self._parse_scope(None)

    def _peek(self, offset: int = 0) -> _Token | None:
        idx = self.pos + offset
        return self.tokens[idx] if 0 <= idx < len(self.tokens) else None

    def _at_end(self) -> bool:
        return self.pos >= len(self.tokens)

    def _skip_separators(self) -> None:
        while self.pos < len(self.tokens):
            tok = self.tokens[self.pos]
            if tok.kind == "nl" or (tok.kind == "op" and tok.value == ":"):
                self.pos += 1
                continue
            break

    def _statement_end(self, start: int) -> int:
        depth = 0
        i = start
        while i < len(self.tokens):
            tok = self.tokens[i]
            if tok.kind == "op" and tok.value in "([{":
                depth += 1
            elif tok.kind == "op" and tok.value in ")]}":
                depth = max(0, depth - 1)
            elif depth == 0 and (tok.kind == "nl" or (tok.kind == "op" and tok.value == ":")):
                return i
            i += 1
        return i

    def _parse_attribute_group(self) -> list[_Attribute]:
        start_tok = self.tokens[self.pos]
        assert start_tok.kind == "op" and start_tok.value == "<"
        i = self.pos + 1
        depth = 0
        group: list[_Token] = []
        while i < len(self.tokens):
            tok = self.tokens[i]
            if tok.kind == "op" and tok.value in "([{":
                depth += 1
            elif tok.kind == "op" and tok.value in ")]}":
                depth = max(0, depth - 1)
            elif depth == 0 and tok.kind == "op" and tok.value == ">":
                self.pos = i + 1
                return _attributes_from_group(group)
            group.append(tok)
            i += 1
        raise _ParseError(f"unterminated attribute at line {start_tok.line}")

    @staticmethod
    def _declaration_info(stmt: list[_Token]) -> tuple[str, object]:
        i = 0
        mods: list[str] = []
        while i < len(stmt) and stmt[i].kind == "word" and stmt[i].value.lower() in _MODIFIERS:
            mods.append(stmt[i].value.lower())
            i += 1
        if i >= len(stmt) or stmt[i].kind != "word":
            return "other", None
        keyword = stmt[i].value.lower()
        if keyword == "end":
            j = i + 1
            while j < len(stmt) and stmt[j].kind != "word":
                j += 1
            return "end", (stmt[j].value.lower() if j < len(stmt) else "")
        if keyword in _CONTAINER_KINDS:
            j = i + 1
            while j < len(stmt) and stmt[j].kind != "word":
                j += 1
            if j >= len(stmt):
                return "other", None
            return "container", (keyword, stmt[j].value, mods)
        if keyword in _SKIP_BLOCKS:
            j = i + 1
            while j < len(stmt) and stmt[j].kind != "word":
                j += 1
            name = stmt[j].value if j < len(stmt) else keyword
            return "skip", (keyword, name)
        if keyword in {"sub", "function", "operator"}:
            j = i + 1
            name = keyword
            if j < len(stmt):
                name = stmt[j].value
            return "method", (keyword, name, mods)
        if keyword == "property":
            return "property", mods
        if keyword in {"inherits", "implements"}:
            return "inherits", (keyword, stmt[i + 1:])
        if keyword in {"namespace", "imports", "option"}:
            return keyword, stmt[i + 1:]
        return "other", None

    def _parse_scope(self, container: _Container | None) -> None:
        pending: list[_Attribute] = []
        while True:
            self._skip_separators()
            if self._at_end():
                if container is not None:
                    raise _ParseError(
                        f"unterminated {container.kind} {container.name} at line {container.line}"
                    )
                return
            tok = self.tokens[self.pos]
            if tok.kind == "op" and tok.value == "<":
                pending.extend(self._parse_attribute_group())
                continue
            end = self._statement_end(self.pos)
            stmt = self.tokens[self.pos:end]
            if not stmt:
                self.pos = end
                self._skip_separators()
                continue
            line = stmt[0].line
            kind, info = self._declaration_info(stmt)
            if kind == "end":
                end_kind = str(info)
                self.pos = end
                if container is not None and end_kind == container.kind:
                    return
                if container is None and end_kind in {"namespace", "module", "class"}:
                    continue
                continue
            if container is None:
                if kind == "namespace":
                    self.pos = end
                    pending = []
                    continue
                if kind == "container":
                    self.pos = end
                    self._parse_container(None, pending, info, line)
                    pending = []
                    continue
                if kind == "skip":
                    self.pos = end
                    self._skip_block(info, line)
                    pending = []
                    continue
                if kind == "method":
                    self.pos = end
                    self._parse_method(None, pending, stmt, info)
                    pending = []
                    continue
                self.pos = end
                pending = []
                continue
            if kind == "inherits":
                keyword, rest = info
                if keyword == "inherits":
                    for part in _split_top(rest):
                        name = _type_from_tokens(part)
                        if name and name not in container.bases:
                            container.bases.append(name)
                self.pos = end
                pending = []
                continue
            if kind == "container":
                self.pos = end
                self._parse_container(container, pending, info, line)
                pending = []
                continue
            if kind == "skip":
                self.pos = end
                self._skip_block(info, line)
                pending = []
                continue
            if kind == "method":
                self.pos = end
                self._parse_method(container, pending, stmt, info)
                pending = []
                continue
            if kind == "property":
                self.pos = end
                if self._property_has_accessors():
                    self._skip_property(line)
                pending = []
                continue
            _apply_variable_declarations(stmt, container.fields)
            self.pos = end
            pending = []

    def _parse_container(
        self,
        parent: _Container | None,
        attrs: list[_Attribute],
        info: object,
        line: int,
    ) -> None:
        if not isinstance(info, tuple):
            return
        kind, name, _mods = info
        full_name = f"{parent.full_name}.{name}" if parent and parent.full_name else name
        container = _Container(
            kind=kind,
            name=name,
            line=line,
            attrs=list(attrs),
            full_name=full_name,
        )
        for attr in attrs:
            if attr.norm in _ROUTE_ATTRS:
                value = _attribute_string(attr)
                if value:
                    container.route_prefix = value
            if attr.norm in _AUTH_ATTRS:
                container.class_authenticated = True
            if attr.norm in _ALLOW_ANONYMOUS_ATTRS:
                container.class_allow_anonymous = True
        cls_model = Class(name=full_name, line=line, bases=[], methods=[])
        self.module.classes.append(cls_model)
        self.class_models[full_name] = cls_model
        try:
            self._parse_scope(container)
        finally:
            cls_model.bases = list(container.bases)
            cls_model.methods = list(container.method_names)

    def _skip_block(self, info: object, line: int) -> None:
        if not isinstance(info, tuple):
            return
        kind, _name = info
        i = self.pos
        while i < len(self.tokens):
            if _is_word(self.tokens[i], "end"):
                j = i + 1
                while j < len(self.tokens) and self.tokens[j].kind == "nl":
                    j += 1
                if j < len(self.tokens) and _is_word(self.tokens[j], kind):
                    self.pos = j + 1
                    return
            i += 1
        raise _ParseError(f"unterminated {kind} at line {line}")

    def _property_has_accessors(self) -> bool:
        j = self.pos
        while j < len(self.tokens):
            tok = self.tokens[j]
            if tok.kind == "nl" or (tok.kind == "op" and tok.value == ":"):
                j += 1
                continue
            if tok.kind == "op" and tok.value == "<":
                j += 1
                while j < len(self.tokens):
                    if self.tokens[j].kind == "op" and self.tokens[j].value == ">":
                        j += 1
                        break
                    j += 1
                continue
            if tok.kind == "word" and tok.value.lower() in _MODIFIERS:
                j += 1
                continue
            return tok.kind == "word" and tok.value.lower() in {"get", "set"}
        return False

    def _skip_property(self, line: int) -> None:
        i = self.pos
        while i < len(self.tokens):
            if _is_word(self.tokens[i], "end"):
                j = i + 1
                while j < len(self.tokens) and self.tokens[j].kind == "nl":
                    j += 1
                if j < len(self.tokens) and _is_word(self.tokens[j], "property"):
                    self.pos = j + 1
                    return
            i += 1
        raise _ParseError(f"unterminated property at line {line}")

    def _starts_statement(self, i: int) -> bool:
        before = self.tokens[i - 1]
        return before.kind == "nl" or (before.kind == "op" and before.value == ":")

    def _starts_method(self, i: int) -> bool:
        """Whether the keyword at `i` is in the first line of a method, such as one
        in the text of an XML literal. It has its own `End`."""
        if i + 1 >= len(self.tokens) or self.tokens[i + 1].kind == "nl" or self.tokens[i + 1].value in {*_OPEN_PARENS, ":="}:
            return False
        name, after = self.tokens[i + 1], self.tokens[i + 2:i + 3]
        if name.kind == "word" and name.value.lower() not in _CONTROL_WORDS and after and after[0].value in _OPEN_PARENS:
            return not _is_word(self.tokens[i - 1], "exit")  # `Sub Name(` is never a lambda
        first = i
        while self.tokens[first - 1].kind == "word" and self.tokens[first - 1].value.lower() in _MODIFIERS:
            first -= 1
        return self._starts_statement(first) or self.tokens[first - 1].value in {">", "["}  # `<HttpPost> Sub`, `<![CDATA[Sub`

    def _is_block_word(self, i: int) -> bool:
        """Whether the word at `i` is the keyword `Sub`, `Function` or `Operator`, not a
        name (`[Sub]`, `sheet.Function`)."""
        tok = self.tokens[i]
        if tok.kind != "word" or tok.escaped or tok.value.lower() not in {"sub", "function", "operator"}:
            return False
        before = self.tokens[i - 1]
        return not (before.kind == "op" and before.value in {".", "!"})

    def _opens_lambda_block(self, i: int) -> bool:
        """Whether the keyword at `i` starts a lambda with its own `End Sub`/`End Function`.
        A one-line lambda, such as `Function(o) o.Id`, has none."""
        end = self._after_paren.get(i + 1)
        return end is not None and end < len(self.tokens) and (self.tokens[end].kind == "nl" or (_is_word(self.tokens[end], "as") and not self.tokens[end].escaped))

    def _collect_body(self, expected_kind: str, name: str, line: int) -> tuple[list[_Token], int]:
        start = self.pos
        i = start
        opened: list[bool] = []  # blocks inside the body, True for a method in XML text
        n = len(self.tokens)
        while i < n:
            tok = self.tokens[i]
            # In XML text, `End Sub` can be anywhere on a line.
            if tok.kind == "word" and tok.value.lower() == "end" and (self._starts_statement(i) or opened[-1:] == [True]):
                j = i + 1
                while j < n and self.tokens[j].kind == "nl":
                    j += 1
                if j < n and self.tokens[j].kind == "word" and self.tokens[j].value.lower() in {
                    "sub", "function", "operator",
                }:
                    ending = self.tokens[j].value.lower()
                    if ending == expected_kind and not opened:
                        self.pos = j + 1
                        return self.tokens[start:i], tok.line
                    if opened:
                        opened.pop()
                    i = j + 1
                    continue
            if self._is_block_word(i):
                method = self._starts_method(i)
                if method or self._opens_lambda_block(i):
                    opened.append(method)
            i += 1
        raise _ParseError(f"unterminated {expected_kind} {name} at line {line}")

    @staticmethod
    def _statement_ranges(tokens: list[_Token]) -> list[list[_Token]]:
        statements: list[list[_Token]] = []
        current: list[_Token] = []
        depth = 0
        for tok in tokens:
            if tok.kind == "op" and tok.value in "([{":
                depth += 1
                current.append(tok)
                continue
            if tok.kind == "op" and tok.value in ")]}":
                depth = max(0, depth - 1)
                current.append(tok)
                continue
            if depth == 0 and (tok.kind == "nl" or (tok.kind == "op" and tok.value == ":")):
                if current:
                    statements.append(current)
                    current = []
                continue
            if tok.kind == "nl":
                continue
            current.append(tok)
        if current:
            statements.append(current)
        return statements

    @staticmethod
    def _parse_handles(stmt: list[_Token]) -> list[str]:
        idx = _find_top_word(stmt, "handles")
        if idx is None:
            return []
        handles: list[str] = []
        for part in _split_top(stmt[idx + 1:]):
            words = [tok.value for tok in part if tok.kind == "word"]
            if words:
                handles.append(".".join(words).lower())
        return handles

    @staticmethod
    def _parse_params(stmt: list[_Token], keyword: str) -> list[Param]:
        k = 0
        while k < len(stmt) and not _is_word(stmt[k], keyword):
            k += 1
        j = k + 1
        if j < len(stmt):
            j += 1  # method name
        if (
            j + 1 < len(stmt)
            and stmt[j].kind == "op"
            and stmt[j].value == "("
            and _is_word(stmt[j + 1], "of")
        ):
            _, j = _paren_inner(stmt, j)
        if j >= len(stmt) or stmt[j].kind != "op" or stmt[j].value != "(":
            return []
        inner, _ = _paren_inner(stmt, j)
        params: list[Param] = []
        for clause in _split_top(inner):
            if not clause:
                continue
            eq = _find_top_op(clause, "=")
            head = clause[:eq] if eq is not None else clause
            as_idx = _find_top_word(head, "as")
            before = head[:as_idx] if as_idx is not None else head
            after = head[as_idx + 1:] if as_idx is not None else []
            words = [
                tok.value for tok in before
                if tok.kind == "word"
                and tok.value.lower() not in {"byval", "byref", "optional", "paramarray"}
            ]
            if not words:
                continue
            types = [tok.value.lower() for tok in before if tok.kind == "word"]
            required = "optional" not in types and eq is None
            type_str = _type_from_tokens(after) if after else None
            params.append(
                Param(name=words[-1], type=type_str or None, required=required, location=None)
            )
        return params

    @staticmethod
    def _is_declaration_statement(stmt: list[_Token]) -> bool:
        i = 0
        while i < len(stmt) and stmt[i].kind == "word" and stmt[i].value.lower() in _MODIFIERS:
            i += 1
        return (
            i < len(stmt)
            and stmt[i].kind == "word"
            and stmt[i].value.lower() in {"dim", "const", "using", "static"}
        )

    def _process_statement(
        self,
        stmt: list[_Token],
        state: _State,
        ctx: _Container | None,
        effects: list[SideEffect],
        calls: dict[str, int],
        params_found: dict[str, Param],
    ) -> None:
        if self._is_declaration_statement(stmt):
            _apply_variable_declarations(stmt, state)
        else:
            _apply_assignment(stmt, state)
        _scan_expression(stmt, state, ctx, effects, calls, params_found)
        for idx, tok in enumerate(stmt):
            if tok.kind != "word" or tok.value.lower() != "isauthenticated":
                continue
            chain = [tok.value]
            j = idx
            while (
                j >= 2
                and stmt[j - 1].kind == "op"
                and stmt[j - 1].value == "."
                and stmt[j - 2].kind == "word"
            ):
                chain.append(stmt[j - 2].value)
                j -= 2
            call = ".".join(reversed(chain))
            calls.setdefault(call, tok.line)
            if not any(e.kind == "auth" and e.call == call and e.line == tok.line for e in effects):
                effects.append(SideEffect("auth", "read", call, tok.line, detail="", verb="verify"))
            break

    def _parse_method(
        self,
        parent: _Container | None,
        attrs: list[_Attribute],
        stmt: list[_Token],
        info: object,
    ) -> None:
        if not isinstance(info, tuple):
            return
        keyword, name, mods = info
        name = str(name)
        mods_lower = [str(m).lower() for m in mods]
        qualname = f"{parent.full_name}.{name}" if parent and parent.full_name else name
        signature_params = self._parse_params(stmt, keyword)
        handles = self._parse_handles(stmt)
        webforms_page = self.rel.lower().endswith(".aspx.vb")
        event_handler = webforms_page and (name.lower() == "page_load" or bool(handles))
        if event_handler:
            signature_params = [
                p for p in signature_params
                if p.name.lower() not in {"sender", "e"}
                and (p.type or "").lower() not in {"object", "eventargs", "system.eventargs"}
            ]
        func = Function(
            qualname=qualname,
            line=stmt[0].line,
            end_line=stmt[0].line,
            params=list(signature_params),
            decorators=[a.raw for a in attrs],
            is_async="async" in mods_lower,
        )
        self.module.functions.append(func)
        if parent is not None:
            parent.method_names.append(qualname)
        if "mustoverride" in mods_lower:
            func.end_line = func.line
            return
        body_tokens, end_line = self._collect_body(str(keyword), name, stmt[0].line)
        func.end_line = end_line
        state = parent.fields.copy() if parent is not None else _State()
        for p in signature_params:
            if p.type:
                state.var_types.setdefault(p.name.lower(), p.type)
        effects: list[SideEffect] = []
        calls: dict[str, int] = {}
        params_found: dict[str, Param] = {}
        for body_stmt in self._statement_ranges(body_tokens):
            if body_stmt:
                self._process_statement(body_stmt, state, parent, effects, calls, params_found)
        seen = {p.name.lower() for p in signature_params}
        for key in sorted(params_found):
            if key in seen:
                continue
            signature_params.append(params_found[key])
            seen.add(key)
        func.params = signature_params
        func.calls = sorted(calls)
        func.call_sites = dict(sorted(calls.items()))
        func.side_effects = sorted(effects, key=lambda e: (e.line, e.kind, e.call, e.detail, e.verb))
        self._emit_entries(parent, attrs, func, stmt, handles, name, webforms_page)

    @staticmethod
    def _is_controller(container: _Container | None) -> bool:
        if container is None:
            return False
        if container.name.lower().endswith("controller"):
            return True
        for base in container.bases:
            low = base.lower()
            if low in {"controller", "apicontroller", "asynccontroller"} or low.endswith("controller"):
                return True
        return any(
            attr.norm in {"apicontroller", "controller", "route", "routeprefix"}
            for attr in container.attrs
        )

    def _effective_middleware(
        self,
        parent: _Container | None,
        attrs: list[_Attribute],
        allow_anonymous: bool,
    ) -> list[str]:
        values: list[str] = []
        if parent is not None:
            for attr in parent.attrs:
                if allow_anonymous and attr.norm in _AUTH_ATTRS:
                    continue
                values.append(attr.raw)
        for attr in attrs:
            if allow_anonymous and attr.norm in _AUTH_ATTRS:
                continue
            values.append(attr.raw)
        if self.web_config_marker:
            values.append(self.web_config_marker)
        return sorted(set(values))

    def _emit_entries(
        self,
        parent: _Container | None,
        attrs: list[_Attribute],
        func: Function,
        stmt: list[_Token],
        handles: list[str],
        method_name: str,
        webforms_page: bool,
    ) -> None:
        handler = f"{self.rel}::{func.qualname}"
        verbs: list[str] = []
        http_templates: list[str] = []
        route_templates: list[str] = []
        for attr in attrs:
            if attr.norm in _HTTP_METHOD_ATTRS:
                verb = _HTTP_METHOD_ATTRS[attr.norm]
                if verb not in verbs:
                    verbs.append(verb)
                template = _attribute_string(attr)
                if template:
                    http_templates.append(template)
            elif attr.norm == "acceptverbs":
                for raw in _attribute_strings_all(attr):
                    for piece in raw.split(","):
                        verb = piece.strip().upper()
                        if verb and verb not in verbs:
                            verbs.append(verb)
            elif attr.norm in _ROUTE_ATTRS:
                template = _attribute_string(attr)
                if template:
                    route_templates.append(template)
        has_http_attrs = bool(verbs or route_templates)
        if not verbs and route_templates:
            verbs = ["ANY"]
        if has_http_attrs and self._is_controller(parent):
            assert parent is not None
            controller_name = parent.name[:-len("Controller")] if parent.name.lower().endswith("controller") else parent.name
            templates: list[str | None] = route_templates or http_templates or [None]
            allow_anonymous = parent.class_allow_anonymous or any(
                attr.norm in _ALLOW_ANONYMOUS_ATTRS for attr in attrs
            )
            middleware = self._effective_middleware(parent, attrs, allow_anonymous)
            for verb in verbs:
                for template in templates:
                    if template is not None:
                        path = _join_route(parent.route_prefix, template)
                    elif parent.route_prefix:
                        path = _join_route(parent.route_prefix, method_name)
                    else:
                        path = _join_route("", f"{controller_name}/{method_name}")
                    path = _normalize_route(path, controller_name, method_name)
                    self.result.entry_points.append(
                        EntryPoint(
                            kind="http_route",
                            framework="aspnet-mvc",
                            handler=handler,
                            file=self.rel,
                            line=func.line,
                            name=f"{verb} {path}",
                            method=verb,
                            path=path,
                            params=list(func.params),
                            middleware=middleware,
                        )
                    )
                    self.result.frameworks.add("aspnet-mvc")
            func.http_methods = sorted(set(verb for verb in verbs if verb != "ANY"))
        if webforms_page and parent is not None and (method_name.lower() == "page_load" or handles):
            page_path = "/" + self.rel[:-3].replace("\\", "/")
            page_lifecycle = method_name.lower().startswith("page_") or any(
                handle.startswith(("me.", "mybase.", "page.")) for handle in handles
            )
            verb = "GET" if page_lifecycle else "POST"
            middleware = self._effective_middleware(parent, attrs, False)
            self.result.entry_points.append(
                EntryPoint(
                    kind="http_route",
                    framework="aspnet-webforms",
                    handler=handler,
                    file=self.rel,
                    line=func.line,
                    name=f"{verb} {page_path}",
                    method=verb,
                    path=page_path,
                    params=list(func.params),
                    middleware=middleware,
                )
            )
            self.result.frameworks.add("aspnet-webforms")
            func.http_methods = sorted(set([*func.http_methods, verb]))

    def finalize(self) -> None:
        self.result.frameworks.add("vbnet")
        # Case-insensitive local call normalization: bare calls and Me.Foo()
        # become ``this.<actual method name>`` so the graph resolver can match
        # them even when VB code uses different casing.
        same_class: dict[tuple[str, str], str] = {}
        for func in self.module.functions:
            if "." not in func.qualname:
                continue
            cls, _, method = func.qualname.rpartition(".")
            same_class[(cls.lower(), method.lower())] = method
        for func in self.module.functions:
            if "." not in func.qualname:
                continue
            cls, _, _ = func.qualname.rpartition(".")
            new_calls: dict[str, int] = {}
            for call, line in func.call_sites.items():
                new_call = call
                low = call.lower()
                if low.startswith("this."):
                    method_part = low[5:]
                    if "." not in method_part:
                        actual = same_class.get((cls.lower(), method_part))
                        if actual:
                            new_call = f"this.{actual}"
                new_calls[new_call] = min(line, new_calls.get(new_call, line))
            func.call_sites = dict(sorted(new_calls.items()))
            func.calls = sorted(new_calls)


_MAX_WEB_CONFIG_BYTES = 1_000_000


def _parse_web_config_xml(path: Path) -> ET.Element | None:
    try:
        if path.stat().st_size > _MAX_WEB_CONFIG_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data or b"<!ENTITY" in data:
        return None
    try:
        from defusedxml import ElementTree as SafeET
    except ImportError:
        SafeET = None
    try:
        return SafeET.fromstring(data) if SafeET is not None else ET.fromstring(data)  # nosec B314
    except (ET.ParseError, ValueError):
        return None


def _anonymous_policy_from_web_config(path: Path) -> bool | None:
    """True if anonymous users are denied, False if explicitly allowed, None if no rule."""
    root = _parse_web_config_xml(path)
    if root is None:
        return None

    def local(el: ET.Element) -> str:
        return el.tag.rsplit("}", 1)[-1].lower()

    for child in root:
        if local(child) != "system.web":
            continue
        for sub in child:
            if local(sub) != "authorization":
                continue
            for rule in sub:
                action = local(rule)
                if action not in {"allow", "deny"}:
                    continue
                users = rule.attrib.get("users", "")
                names = {piece.strip().lower() for piece in users.split(",") if piece.strip()}
                if "?" in names or "*" in names:
                    return action == "deny"
    return None


def _web_config_auth_marker(source: SourceFile) -> str | None:
    try:
        scan_root = source.path.parents[len(source.rel.split("/")) - 1]
    except IndexError:
        scan_root = None
    for parent in list(source.path.parents)[:8]:
        if scan_root is not None:
            try:
                parent.relative_to(scan_root)
            except ValueError:
                break
        for name in ("Web.config", "web.config", "Web.Config"):
            config = parent / name
            if not config.is_file():
                continue
            policy = _anonymous_policy_from_web_config(config)
            if policy is None:
                continue
            if not policy:
                return None
            try:
                rel = config.relative_to(scan_root).as_posix() if scan_root is not None else config.name
            except ValueError:
                rel = config.name
            return f"{rel}::authorization"
        if (parent / ".git").exists():
            break
    return None


class VBnetAnalyzer:
    languages = ("vbnet",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        if text.startswith("\ufeff"):
            text = text[1:]
        rel = source.rel
        name = rel[:-3] if rel.lower().endswith(".vb") else rel
        module = Module(
            path=rel,
            language="vbnet",
            name=name,
            lines=text.count("\n") + (0 if text.endswith("\n") or not text else 1),
        )
        result = FileResult(module=module)
        try:
            tokens = _tokenize(text)
        except _ParseError as exc:
            module.parse_error = str(exc)
            return result
        parser = _Parser(
            rel=rel,
            tokens=tokens,
            module=module,
            result=result,
            web_config_marker=_web_config_auth_marker(source),
        )
        try:
            parser.parse()
        except _ParseError as exc:
            parser.errors.append(str(exc))
        except RecursionError:
            parser.errors.append("nested too deeply")
        parser.finalize()
        if parser.errors:
            module.parse_error = "; ".join(parser.errors[:3])
        return result
