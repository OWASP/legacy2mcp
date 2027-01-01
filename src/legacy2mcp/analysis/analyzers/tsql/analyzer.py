"""
T-SQL (SQL Server) analyzer for `legacy2mcp analyze`.

A tokenizer and a keyword scan, with no dependency. Two rules of the language
make a full grammar unnecessary: CREATE PROCEDURE has to be alone in its
batch, so a routine runs until the next GO, and an EXEC argument is a single
constant or variable, never an expression. Nothing from the scanned repo is
run, and no SQL Server is contacted.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.model import EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile


class _ParseError(ValueError):
    """An invalid or unterminated T-SQL construct."""


@dataclass(frozen=True)
class _Token:
    kind: str  # "word" | "name" (quoted) | "var" | "string" | "number" | "symbol"
    value: str
    line: int


_TOKEN_RE = re.compile(
    r"(?P<space>[\s\ufeff]+|--[^\n]*)"
    r"|(?P<comment>/\*)"
    r"|(?P<string>[nN]?')"
    r"|(?P<name>[\[\"])"
    r"|(?P<var>@@?[\w$#@]+)"
    # #temp and ##temp tables, and sqlcmd's $(Database)
    r"|(?P<word>(?:[^\W\d]|\#)[\w$#@]*|\$\(\w+\))"
    r"|(?P<number>\d[\w.]*)"
    r"|(?P<symbol>.)"
)
_COMMENT_EDGE_RE = re.compile(r"/\*|\*/")
_CLOSING = {"'": "'", "[": "]", '"': '"'}


def _tokenize(text: str, line: int = 1) -> list[_Token]:
    tokens: list[_Token] = []
    position = 0
    while match := _TOKEN_RE.match(text, position):
        kind, value, end = match.lastgroup, match.group(), match.end()
        if kind == "comment":
            depth = 1
            while depth:  # unlike in other dialects, comments nest
                edge = _COMMENT_EDGE_RE.search(text, end)
                if edge is None:
                    raise _ParseError(f"Unterminated comment at line {line}")
                depth += 1 if edge.group() == "/*" else -1
                end = edge.end()
        elif kind in ("string", "name"):
            quote = _CLOSING[value[-1]]
            start = end
            while (end := text.find(quote, end) + 1) and text.startswith(quote, end):
                end += 1  # a doubled quote is the character itself
            if not end:
                raise _ParseError(f"Unterminated {kind} at line {line}")
            tokens.append(_Token(kind, text[start:end - 1].replace(quote * 2, quote), line))
        elif kind != "space":
            tokens.append(_Token(kind or "", value, line))
        line += text.count("\n", position, end)
        position = end
    return tokens


def _word(tokens: list[_Token], index: int) -> str:
    """The unquoted word at `index` in lower case, or ""."""
    if 0 <= index < len(tokens) and tokens[index].kind == "word":
        return tokens[index].value.lower()
    return ""


def _symbol(tokens: list[_Token], index: int, value: str) -> bool:
    return 0 <= index < len(tokens) and tokens[index].kind == "symbol" and tokens[index].value == value


def _is_name(tokens: list[_Token], index: int) -> bool:
    return 0 <= index < len(tokens) and tokens[index].kind in ("word", "name")


def _read_name(tokens: list[_Token], index: int) -> tuple[str, int]:
    """(name without its quotes, position after it): `[SRV].Payroll..Orders`, or a
    variable. The name is "" when there is none."""
    if not _is_name(tokens, index):
        if 0 <= index < len(tokens) and tokens[index].kind == "var":
            return tokens[index].value, index + 1
        return "", index
    name = tokens[index].value
    index += 1
    while _symbol(tokens, index, "."):
        name += "."
        index += 1
        if _is_name(tokens, index):
            name += tokens[index].value
            index += 1
    return name, index


def _closing(tokens: list[_Token]) -> dict[int, int]:
    """`(` -> its `)`, or the end of the tokens when it is never closed. Worked out once,
    so that a file full of unclosed ones doesn't take forever."""
    closing: dict[int, int] = {}
    unclosed: list[int] = []
    for index in range(len(tokens)):
        if _symbol(tokens, index, "("):
            unclosed.append(index)
        elif _symbol(tokens, index, ")") and unclosed:
            closing[unclosed.pop()] = index
    return closing | dict.fromkeys(unclosed, len(tokens))


def _is_local(name: str) -> bool:
    """A table variable or a temporary table: nothing outside the session sees it."""
    return name.startswith("@") or name.rpartition(".")[2].startswith("#")


# ---------------------------------------------------------------- statements

_DML = {"insert", "update", "delete", "merge"}
_PERMISSIONS = {"grant", "deny", "revoke"}
_DDL = {"create", "alter", "drop", "truncate"}
_DDL_MODIFIERS = {"unique", "clustered", "nonclustered", "columnstore"}
_DDL_OBJECTS = {
    "table", "view", "index", "procedure", "proc", "function", "trigger", "schema",
    "database", "sequence", "synonym", "type", "statistics", "login", "user", "role",
}
# Words that start another statement. END and ELSE are left out: they also belong to CASE.
_NEXT_STATEMENT = _DML | _DDL | {
    "select", "exec", "execute", "declare", "if", "while", "begin", "return", "print",
    "commit", "rollback",
}
_SOURCE_WORDS = {"from", "join", "apply", "using"}
# `FROM Orders (NOLOCK)` is a table with a hint; `FROM fn_Orders (@id)` is a function call.
_TABLE_HINTS = {
    "nolock", "readuncommitted", "readcommitted", "repeatableread", "serializable", "holdlock",
    "updlock", "xlock", "rowlock", "paglock", "tablock", "tablockx", "readpast", "nowait",
    "noexpand", "index", "forceseek", "forcescan", "snapshot",
}
# Run a query written for another server, so its text is dynamic SQL.
_PASS_THROUGH = {"openquery", "openrowset"}
_BLOCKLESS_BEGIN = {"tran", "transaction", "distributed", "dialog", "conversation"}


@dataclass(frozen=True)
class _Source:
    """One table of a FROM clause."""

    name: str
    position: int
    alias: str
    is_call: bool


def _sources(tokens: list[_Token], closing: dict[int, int], index: int) -> list[_Source]:
    """The comma-separated tables from `index`, up to a derived table or the end of the list."""
    found: list[_Source] = []
    while True:
        name, end = _read_name(tokens, index)
        if not name or _word(tokens, index) in _NEXT_STATEMENT | _SOURCE_WORDS:
            return found
        is_call = _symbol(tokens, end, "(") and _word(tokens, end + 1) not in _TABLE_HINTS
        if _symbol(tokens, end, "("):
            end = closing[end] + 1
        end += _word(tokens, end) == "as"
        alias = ""
        if _is_name(tokens, end) and _word(tokens, end) != "with":
            alias = tokens[end].value.lower()
            end += 1
        found.append(_Source(name, index, alias, is_call))
        if _word(tokens, end) == "with" and _symbol(tokens, end + 1, "("):
            end = closing[end + 1] + 1
        if not _symbol(tokens, end, ","):
            return found
        index = end + 1


def _arguments(tokens: list[_Token], index: int) -> list[tuple[str, _Token]]:
    """(parameter name or "", value) of each argument of an EXEC."""
    found: list[tuple[str, _Token]] = []
    while index < len(tokens):
        name = ""
        if tokens[index].kind == "var" and _symbol(tokens, index + 1, "="):
            name = tokens[index].value.lower()
            index += 2
        index += _symbol(tokens, index, "-") or _symbol(tokens, index, "+")
        if index >= len(tokens):
            break
        found.append((name, tokens[index]))
        index += 1
        index += _word(tokens, index) in {"out", "output"}
        if not _symbol(tokens, index, ","):
            break
        index += 1
    return found


def _literal(arguments: list[tuple[str, _Token]], name: str, position: int) -> _Token | None:
    """The string passed as `@name`, or as the argument at `position` when it isn't named."""
    for index, (given, value) in enumerate(arguments):
        if given == f"@{name}" or (not given and index == position):
            return value if value.kind == "string" else None
    return None


def _procedure(tokens: list[_Token], index: int) -> tuple[str, int]:
    """(name, position of the arguments) for the EXEC at `index`. The name is "" for
    `EXECUTE AS` and `EXEC (...)`, and a variable for `EXEC @procedure`."""
    index += 1
    if _word(tokens, index) in {"as", "on"}:  # EXECUTE AS OWNER, GRANT EXECUTE ON
        return "", index
    if _symbol(tokens, index + 1, "=") and tokens[index].kind == "var":
        index += 2
    return _read_name(tokens, index)


class _Scan:
    """The side effects and calls of one stretch of code."""

    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.effects: list[SideEffect] = []
        self.calls: dict[str, int] = {}
        self._closing = _closing(tokens)
        self._ctes: dict[str, str] = {}  # CTE -> the first table it reads
        self._new_ctes: list[str] = []  # CTEs whose first FROM is still ahead
        self._targets: set[int] = set()  # positions of names already reported as written
        self._merge_target = ""
        self._cursor_from = False  # the next FROM names a cursor or a user, not a table
        self._http: SideEffect | None = None  # the last HTTP object created
        for index in range(len(tokens)):
            if _is_name(tokens, index) and not _symbol(tokens, index - 1, "."):
                self._read(index)

    def _add(self, kind: str, op: str, call: str, index: int, detail: str = "", verb: str = "") -> SideEffect:
        effect = SideEffect(kind=kind, op=op, call=call, line=self.tokens[index].line, detail=detail,
                            verb=verb or call.lower())
        self.effects.append(effect)
        return effect

    def _write(self, verb: str, index: int, name: str) -> None:
        if not _is_local(name):
            self._add("db", "write", verb.upper(), index, name)

    def _read(self, index: int) -> None:
        tokens = self.tokens
        word, previous = _word(tokens, index), _word(tokens, index - 1)
        if word in {"fetch", "revoke"}:
            self._cursor_from = True
        elif word == "only" or (word == "select" and previous not in _PERMISSIONS):
            # OFFSET ... FETCH NEXT 5 ROWS ONLY has no FROM
            self._cursor_from = False

        if word in _DML:
            # GRANT INSERT, UPDATE ON ..., and a foreign key's ON DELETE CASCADE
            if previous not in _PERMISSIONS | {"on"} and not _symbol(tokens, index - 1, ","):
                self._dml(word, previous, index)
        elif word in _PERMISSIONS:
            if previous not in {"with", "revoke"}:  # WITH GRANT OPTION
                self._write(word, index, "permissions")
        elif word in _DDL:
            self._ddl(word, index)
        elif word == "into":
            if index + 1 not in self._targets:
                self._write(word, index, _read_name(tokens, index + 1)[0])
        elif word == "next" and (_word(tokens, index + 1), _word(tokens, index + 2)) == ("value", "for"):
            name = _read_name(tokens, index + 3)[0]
            self._add("db", "write", "NEXT VALUE FOR", index, name, verb="next value")
        elif word in _SOURCE_WORDS:
            if word == "from" and (self._cursor_from or previous == "distinct"):
                self._cursor_from = False
            else:
                self._sources_read(index)
        elif word in {"exec", "execute"}:
            if previous not in _PERMISSIONS and not _symbol(tokens, index - 1, ","):
                self._exec(index)
        else:
            self._name(previous, index)

    def _dml(self, word: str, previous: str, index: int) -> None:
        tokens = self.tokens
        if previous == "then":  # WHEN MATCHED THEN DELETE; T-SQL's IF has no THEN
            if word == "delete":
                self._write(word, index, self._merge_target)
            return
        following = _word(tokens, index + 1)
        if word == "update" and (
            previous == "for"  # a cursor's FOR UPDATE
            or following == "statistics"
            or _symbol(tokens, index + 1, "(")  # IF UPDATE(column), in a trigger
        ):
            return
        if word == "merge" and following in {"join", "union"}:  # a join hint
            return

        position = index + 1
        if _word(tokens, position) == "top":
            position += 1
            position = self._closing.get(position, position) + 1
            position += _word(tokens, position) == "percent"
        position += _word(tokens, position) in {"into", "from"}
        name, end = _read_name(tokens, position)
        self._targets.add(position)
        if name.lower() in _PASS_THROUGH and _symbol(tokens, end, "("):
            name = _read_name(tokens, end + 1)[0] or name  # the linked server
        elif word in {"update", "delete"}:
            name = self._behind_alias(name, end)
        if word == "merge":
            self._merge_target = name
        self._write(word, index, name)

    def _behind_alias(self, name: str, index: int) -> str:
        """The table that `UPDATE o ... FROM dbo.Orders AS o` changes."""
        tokens = self.tokens
        while index < len(tokens) and not (_symbol(tokens, index, ";") or _symbol(tokens, index, ")")):
            word = _word(tokens, index)
            if word in _NEXT_STATEMENT:
                break
            if word in _SOURCE_WORDS:
                for source in _sources(tokens, self._closing, index + 1):
                    if source.alias == name.lower():
                        self._targets.add(source.position)
                        return self._ctes.get(source.name.lower(), source.name)
            index = self._closing.get(index, index) + 1  # past a subquery
        return self._ctes.get(name.lower(), name)

    def _ddl(self, word: str, index: int) -> None:
        tokens = self.tokens
        position = index + 1
        while _word(tokens, position) in _DDL_MODIFIERS:
            position += 1
        kind = _word(tokens, position)
        if kind not in _DDL_OBJECTS:  # ALTER TABLE t DROP COLUMN c is one statement
            return
        position += 1
        if _word(tokens, position) == "if":  # IF EXISTS
            position += 2
        name, end = _read_name(tokens, position)
        if _word(tokens, end) == "on" and kind in {"index", "statistics"}:
            position = end + 1
            name = _read_name(tokens, position)[0]
        self._targets.add(position)
        self._write(word, index, name)

    def _sources_read(self, index: int) -> None:
        sources = _sources(self.tokens, self._closing, index + 1)
        if sources:
            table = self._ctes.get(sources[0].name.lower(), sources[0].name)
            self._ctes.update(dict.fromkeys(self._new_ctes, table))
            self._new_ctes = []
        for source in sources:
            name = source.name.lower()
            if source.is_call:
                position = _read_name(self.tokens, source.position)[1]
                if name in _PASS_THROUGH and _word(self.tokens, position + 1) != "bulk":
                    literals = [t for t in self.tokens[position:self._closing[position]]
                                if t.kind == "string"]
                    self._dynamic(source.name.upper(), source.position, literals[-1] if literals else None)
            elif not (source.position in self._targets or _is_local(name) or name.startswith("@")
                      or name in self._ctes or name in {"inserted", "deleted"}):
                self._add("db", "read", "SELECT", source.position, source.name)

    def _dynamic(self, call: str, index: int, literal: _Token | None) -> None:
        """SQL built at run time is never read-only. When its text is a literal,
        what that shows is reported too."""
        self._add("db", "unknown", call, index, verb="dynamic sql")
        if literal is not None:
            try:
                inner = _Scan(_tokenize(literal.value, literal.line))
            except _ParseError:
                return
            self.effects += inner.effects
            for name, line in inner.calls.items():
                self.calls.setdefault(name, line)

    def _exec(self, index: int) -> None:
        tokens = self.tokens
        name, position = _procedure(tokens, index)
        if not name:
            if _symbol(tokens, position, "("):
                inside = tokens[position + 1:self._closing[position]]
                only = inside[0] if len(inside) == 1 and inside[0].kind == "string" else None
                self._dynamic("EXEC (...)", index, only)
            return
        if name.startswith("@"):
            self._dynamic(f"EXEC {name}", index, None)
            return

        arguments = _arguments(tokens, position)
        base = name.lower().rpartition(".")[2]
        if base == "sp_executesql":
            first = arguments[0][1] if arguments else None
            self._dynamic(name, index, first if first and first.kind == "string" else None)
        elif base == "xp_cmdshell":
            # Without the command as a detail: it can hold a password.
            self._add("process", "write", name, index, verb=base)
        elif base in {"sp_send_dbmail", "xp_sendmail"}:
            self._add("email", "write", name, index, verb=base)
        elif base == "sp_oacreate":
            progid = _literal(arguments, "progid", 0)
            if progid is not None and "http" in progid.value.lower():
                self._http = self._add("http_out", "unknown", name, index, verb=base)
            else:
                self._add("process", "write", name, index, verb=base)
        elif base == "sp_oamethod":
            self._http_open(name, index, arguments)
        elif base not in {"sp_oadestroy", "sp_oageterrorinfo", "sp_oagetproperty", "sp_oasetproperty"}:
            self.calls.setdefault(name, tokens[index].line)
            # Dropped by the pipeline when the procedure turns out to be in the repo.
            self._add("db", "unknown", name, index, name, verb="stored procedure")

    def _http_open(self, name: str, index: int, arguments: list[tuple[str, _Token]]) -> None:
        """`sp_OAMethod @http, 'open', NULL, 'POST', @url` names the request."""
        method_name = _literal(arguments, "methodname", 1)
        if self._http is None or method_name is None or method_name.value.lower() != "open":
            return
        method, url = _literal(arguments, "", 3), _literal(arguments, "", 4)
        request = self._http
        if request.verb != "sp_oacreate":  # the object is used again
            request = self._add("http_out", "unknown", name, index)
        request.call, request.line = name, self.tokens[index].line
        request.detail = url.value if url else ""
        request.verb = method.value.lower() if method else "open"
        if method is not None:
            request.op = "read" if request.verb in {"get", "head"} else "write"

    def _name(self, previous: str, index: int) -> None:
        tokens = self.tokens
        name, end = _read_name(tokens, index)
        if previous == "with" or _symbol(tokens, index - 1, ","):  # WITH name (columns) AS (SELECT
            body = self._closing[end] + 1 if _symbol(tokens, end, "(") else end
            if _word(tokens, body) == "as" and _symbol(tokens, body + 1, "(") and (
                _word(tokens, body + 2) == "select"
            ):
                self._ctes[name.lower()] = name
                self._new_ctes.append(name.lower())
                return
        # A user function in an expression always has its schema.
        if "." in name and _symbol(tokens, end, "(") and index not in self._targets and (
            previous not in {"into", "references"}
        ):
            self.calls.setdefault(name, tokens[index].line)


# ------------------------------------------------------------------ routines


@dataclass
class _Routine:
    kind: str  # "procedure" | "function" | "trigger"
    name: str
    line: int
    end_line: int
    body: list[_Token]
    params: list[Param] = field(default_factory=list)
    table: str = ""  # what a trigger is on


def _is_go(tokens: list[_Token], index: int) -> bool:
    """GO is only a batch separator when it is alone on its line, or with a count."""
    line = tokens[index].line
    after = index + 1
    if after < len(tokens) and tokens[after].line == line and tokens[after].kind == "number":
        after += 1
    return (
        _word(tokens, index) == "go"
        and (index == 0 or tokens[index - 1].line != line)
        and (after >= len(tokens) or tokens[after].line != line)
    )


def _routine_start(tokens: list[_Token], index: int) -> tuple[str, int] | None:
    """(kind, position of the name) when CREATE or ALTER at `index` defines a routine."""
    if _word(tokens, index) not in {"create", "alter"} or _symbol(tokens, index - 1, "."):
        return None
    index += 1
    if _word(tokens, index) == "or" and _word(tokens, index + 1) == "alter":
        index += 2
    kind = {"proc": "procedure"}.get(_word(tokens, index), _word(tokens, index))
    return (kind, index + 1) if kind in {"procedure", "function", "trigger"} else None


def _params(tokens: list[_Token]) -> list[Param]:
    """`@Amount DECIMAL(10, 2) = 0` in the header of a procedure or function."""
    found = []
    closing = _closing(tokens)
    for index, token in enumerate(tokens):
        if token.kind != "var" or not (
            index == 0 or _symbol(tokens, index - 1, ",") or _symbol(tokens, index - 1, "(")
        ):
            continue
        start = index + 1 + (_word(tokens, index + 1) == "as")
        type_, end = _read_name(tokens, start)
        if _symbol(tokens, end, "("):
            close = closing[end]
            type_ += "".join(t.value for t in tokens[end:close + 1])
            end = close + 1
        while _word(tokens, end) in {"varying", "not", "null"}:
            end += 1
        found.append(Param(name=token.value[1:], type=type_ or None, required=not _symbol(tokens, end, "=")))
    return found


def _read_routine(tokens: list[_Token], kind: str, index: int) -> _Routine:
    line = tokens[0].line
    name, header = _read_name(tokens, index)
    routine = _Routine(kind, name, line, tokens[-1].line, [])
    if kind == "function" and _symbol(tokens, header, "("):
        # AS is optional in a function, and nothing before the body can be taken for a statement.
        close = _closing(tokens)[header]
        routine.params = _params(tokens[header:close])
        routine.body = tokens[close + 1:]
        return routine

    depth = 0
    for position in range(header, len(tokens)):
        depth += _symbol(tokens, position, "(") - _symbol(tokens, position, ")")
        # Not the AS of `@id AS INT` or `WITH EXECUTE AS OWNER`.
        if not depth and _word(tokens, position) == "as" and tokens[position - 1].kind != "var" and (
            _word(tokens, position - 1) not in {"exec", "execute"}
        ):
            routine.body = tokens[position + 1:]
            if kind == "trigger":
                routine.table = _read_name(tokens, header + 1)[0]
            else:
                start = header + 2 * _symbol(tokens, header, ";")  # the old `name;1` numbering
                routine.params = _params(tokens[start:position])
            return routine
    raise _ParseError(f"Incomplete declaration at line {line}")


def _routines(tokens: list[_Token]) -> Iterator[tuple[list[_Token], str, int]]:
    """(tokens, kind, position of the name) of each routine, which ends with its batch."""
    index = 0
    while index < len(tokens):
        start = _routine_start(tokens, index)
        end = index + 1
        if start is not None:
            while end < len(tokens) and not _is_go(tokens, end) and (
                end <= start[1] or _routine_start(tokens, end) is None
            ):
                end += 1
            yield tokens[index:end], start[0], start[1] - index
        index = end


def _check_blocks(tokens: list[_Token]) -> None:
    """Raise when BEGIN, CASE and END don't pair up, which a cut-off file shows."""
    open_blocks: list[_Token] = []
    for index, token in enumerate(tokens):
        word, following = _word(tokens, index), _word(tokens, index + 1)
        if _symbol(tokens, index - 1, "."):
            continue
        if word == "case" or (word == "begin" and following not in _BLOCKLESS_BEGIN):
            open_blocks.append(token)
        elif word == "end" and following != "conversation":
            if not open_blocks:
                raise _ParseError(f"Unexpected END at line {token.line}")
            open_blocks.pop()
    if open_blocks:
        raise _ParseError(f"Unclosed {open_blocks[-1].value.upper()} at line {open_blocks[-1].line}")


def _routine_function(routine: _Routine) -> Function:
    body = routine.body
    scan = _Scan(body)
    effects = scan.effects
    for index, token in enumerate(body):  # a function's body starts at its RETURNS
        if _word(body, index) == "external" and _word(body, index + 1) == "name":  # a CLR assembly
            effects = [SideEffect(kind="process", op="write", call="EXTERNAL NAME", line=token.line,
                                  detail=_read_name(body, index + 2)[0], verb="external name")]
    return Function(
        qualname=routine.name, line=routine.line, end_line=routine.end_line, params=routine.params,
        calls=sorted(scan.calls), call_sites=scan.calls, side_effects=effects,
    )


# ---------------------------------------------------------------- Agent jobs

_NOT_A_PROCEDURE = _NEXT_STATEMENT | {"set", "throw", "kill", "checkpoint", "use", "go"}


def _command_scan(command: _Token) -> _Scan:
    tokens = _tokenize(command.value, command.line)
    name, end = _read_name(tokens, 0)
    if name and _word(tokens, 0) not in _NOT_A_PROCEDURE and (
        end == len(tokens) or tokens[end].kind in ("var", "string", "number")
    ):
        # A batch can start with a procedure's name and no EXEC.
        tokens.insert(0, _Token("word", "EXEC", tokens[0].line))
    return _Scan(tokens)


def _job_steps(path: str, tokens: list[_Token]) -> Iterator[tuple[EntryPoint, Function]]:
    """Each scripted `sp_add_jobstep`, with its command read as the code that runs."""
    job = ""
    for index, token in enumerate(tokens):
        if _word(tokens, index) not in {"exec", "execute"}:
            continue
        name, position = _procedure(tokens, index)
        base = name.lower().rpartition(".")[2]
        if base not in {"sp_add_job", "sp_add_jobstep"}:
            continue
        arguments = _arguments(tokens, position)
        given = _literal(arguments, "job_name", int(base == "sp_add_jobstep"))
        if base == "sp_add_job":
            job = given.value if given else ""
            continue

        step = _literal(arguments, "step_name", 3)
        subsystem = _literal(arguments, "subsystem", 4)
        command = _literal(arguments, "command", 5)
        function = Function(qualname=f"<job_step_{token.line}>", line=token.line, end_line=token.line)
        if subsystem is not None and subsystem.value.upper() != "TSQL":
            # CmdExec, PowerShell, SSIS, ...
            function.side_effects = [SideEffect(
                kind="process", op="write", call=name, line=token.line, detail=subsystem.value, verb=base)]
        else:
            try:
                if command is None:
                    raise _ParseError("the command isn't a literal")
                scan = _command_scan(command)
            except _ParseError:
                function.side_effects = [SideEffect(
                    kind="db", op="unknown", call=name, line=token.line, verb="dynamic sql")]
            else:
                function.side_effects = scan.effects
                function.calls, function.call_sites = sorted(scan.calls), scan.calls
        label = " / ".join(filter(None, (given.value if given else job, step.value if step else "")))
        yield EntryPoint(
            kind="scheduled_job", framework="sql_agent", handler=f"{path}::{function.qualname}", file=path,
            line=token.line, name=f"job {label or f'step at line {token.line}'}",
        ), function


class TSQLAnalyzer:
    """Analyze T-SQL source without connecting to SQL Server."""

    languages = ("tsql",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        module = Module(
            path=source.rel,
            language="tsql",
            name=source.rel.rsplit(".", 1)[0],
            lines=len(text.splitlines()),
        )
        try:
            tokens = _tokenize(text)
        except _ParseError as error:
            module.parse_error = str(error)
            return FileResult(module=module)

        # Names ignore case. A file that creates a stub and then alters it ends with the last one.
        routines: dict[str, _Routine] = {}
        for batch, kind, name_at in _routines(tokens):
            try:
                routine = _read_routine(batch, kind, name_at)
                routines[routine.name.lower()] = routine
                _check_blocks(routine.body)
            except _ParseError as error:
                # The rest of the file, often a whole schema in one script, is still read.
                module.parse_error = module.parse_error or str(error)

        entry_points = []
        for routine in routines.values():
            module.functions.append(_routine_function(routine))
            is_trigger = routine.kind == "trigger"
            entry_points.append(EntryPoint(
                kind="message_handler" if is_trigger else "stored_procedure",
                framework="tsql",
                handler=f"{source.rel}::{routine.name}",
                file=source.rel,
                line=routine.line,
                name=f"trigger {routine.name} on {routine.table}" if is_trigger else routine.name,
                params=routine.params,
            ))
        for entry, function in _job_steps(source.rel, tokens):
            entry_points.append(entry)
            module.functions.append(function)
        return FileResult(
            module=module,
            entry_points=entry_points,
            frameworks={"tsql", *(entry.framework for entry in entry_points)},
        )
