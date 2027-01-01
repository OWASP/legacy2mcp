"""Saved Access queries that are kept as files next to the code.

`DoCmd.OpenQuery "Clear Orders"` names a query, not its SQL. If the repository
holds that query, it is a function of its own, and running it is a call.

Access writes a query in two ways (`SaveAsText`): the SQL as a property, or the
parts of the design view under an `Operation` number. Export tools also write
the plain SQL to `queries/<name>.sql`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from legacy2mcp.analysis.analyzers.vb6 import api
from legacy2mcp.analysis.analyzers.vb6.values import GAP
from legacy2mcp.analysis.model import Function, SideEffect
from legacy2mcp.analysis.vb6_detection import is_saved_query

if TYPE_CHECKING:
    from legacy2mcp.analysis.analyzers.vb6.project import Project

_OPERATIONS = {1: "SELECT", 2: "SELECT INTO", 3: "INSERT", 4: "UPDATE", 5: "DELETE", 6: "TRANSFORM"}
_READS = ("SELECT", "TRANSFORM")
DESCRIPTION = "Saved Access query"
_PROPERTY = re.compile(r'(?:db\w+[ \t]+"(?P<quoted>[^"]*)"|(?P<plain>\w+))[ \t]*=[ \t]*(?P<value>.*)', re.I)
_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"[ \t]*$')
_ESCAPE = re.compile(r"\\([0-7]{3}|.)")
_FILE_NAME_CODE = re.compile(r"%([0-9A-Fa-f]{2})")

_BRACKETED = r"\[[^\[\]]*\]"
_NAME = rf"(?:{_BRACKETED}|[^\W\d][\w$]*)"
_FULL_NAME = rf"{_NAME}(?:\s*[.!]\s*{_NAME}){{0,8}}"
_NOT_CODE = re.compile(rf"(?P<name>{_BRACKETED})|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|--[^\n]*|/\*.*?(?:\*/|\Z)|(?P<end>;)", re.S)
_FUNCTION = re.compile(rf"(?:(?<![\w.!\]$])|(?<=\w)(?=\[))({_FULL_NAME})\s*\(")
_PLAIN_CALL = re.compile(rf"(?<![\w.!\]$])[^\W\d]\w*\s*\((?:{_BRACKETED}|[^()\[\]])*\)")
_FROM = re.compile(
    r"\bfrom\b(.*?)(?=\b(?:from|select|where|group\s+by|having|order\s+by|union|pivot|set|values|with\s+owneraccess)\b|;|\Z)",
    re.I | re.S,
)
_UPDATED = re.compile(r"\A\W*update\b(.*?)\bset\b", re.I | re.S)
_SOURCE = re.compile(rf"(?:\A|,|\bjoin\b)[\s(]*({_FULL_NAME})(?:\s+as\s+({_NAME}))?", re.I)
_SET = re.compile(r"\A\W*update\b.*?\bset\b(.*?)(?:\bwhere\b|;|\Z)", re.I | re.S)
_SET_COLUMN = re.compile(rf"(?:\A|,)\s*({_FULL_NAME})\s*=")
_DELETED = re.compile(rf"\A\W*delete\s+(?:distinctrow\s+)?({_FULL_NAME})\s*\.\s*\*", re.I)
_INTO = re.compile(rf"\binto\s+({_FULL_NAME})", re.I)
_DEFINED = re.compile(rf"\A\W*(?:create|alter|drop|truncate)\s+(?:table|view|procedure|proc)\s+({_FULL_NAME})", re.I)
# Characters in `[Orders (old)]` that would end the name, and what stands for them while the SQL is read
_IN_NAME = {ord(c): 0xE000 + i for i, c in enumerate("()[],;'\".!=*")}
_OUT_OF_NAME = {placeholder: chr(c) for c, placeholder in _IN_NAME.items()}
# Words of SQL that a bracket can follow, and the functions only SQL has
_SQL_WORDS = api.words(
    "select distinct distinctrow top all any some exists in and or not xor eqv imp mod like between is as on from join inner left right"
    " outer where having by union values into set update delete insert table percent pivot transform case when then else end with"
    " sum avg min max count first last stdev stdevp var varp cast convert coalesce isnull getdate"
    " text char varchar binary varbinary numeric decimal constraint key references unique primary foreign index create alter column drop"
)
_TEXT = re.compile(rf"{_BRACKETED}|'((?:[^']|'')*)'|\"((?:[^\"]|\"\")*)\"|(?:(?<!\w)(\w+)\s*)?(\()|(\))")
_MAX_CHANGES = 8  # of one query by code, that are listed each
# What can hold a password or a path: `[ODBC;UID=sa]`, `[C:\data\old.mdb]`, `[//server/share]`
_PRIVATE = re.compile(r'[;="\\]|//|^\W*/|\.(?:mdb|mde|accd\w|xls\w?|dbf|csv|txt)\b', re.I)
_KNOWN_FUNCTIONS = _SQL_WORDS | api.SAFE_FUNCTIONS | api.DOMAIN_FUNCTIONS


@dataclass
class SavedQuery:
    """One file, until `link_vb6` has read them all."""

    path: str
    name: str
    function: Function
    operation: str = ""  # of a query kept as its parts
    targets: list[str] = field(default_factory=list)  # what such a query writes to
    sources: list[str] = field(default_factory=list)  # tables and queries it reads
    functions: list[str] = field(default_factory=list)  # called in its expressions, in lower case; `dbo.purge` if it says so
    texts: list[str] = field(default_factory=list)  # each can name a query: given to `DLookup`, or in SQL that code sets
    sql: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def function_key(self) -> str:
        return f"{self.path}::{self.function.qualname}"

    @property
    def root(self) -> str:
        """The folder of the database it belongs to: `app/queries/a.sql` is part of `app/`."""
        folder = self.path.rpartition("/")[0]
        above, _, last = folder.rpartition("/")
        folder = above if last.lower().startswith(("quer", "qry")) else folder
        return folder + "/" if folder else ""


def read_query(path: str, text: str) -> SavedQuery:
    stem = path.rpartition("/")[2].rpartition(".")[0]
    name = _FILE_NAME_CODE.sub(lambda m: chr(int(m[1], 16)), stem)  # `In%2FOut`: the name is `In/Out`
    lines = text.count("\n") + bool(text and text[-1] != "\n")
    query = SavedQuery(path, name, Function(qualname=name, line=1, end_line=max(lines, 1), docstring=DESCRIPTION))
    text = text.lstrip("\ufeff")
    if is_saved_query(text):
        _read_export(query, text)
    elif text.strip():
        query.sql.append(text)
    else:
        query.error = "line 1: the query is empty"
    for sql in query.sql:
        _use(query, sql)
    return query


def _use(query: SavedQuery, sql: str) -> None:
    query.sources += sources(sql)
    _call(query, sql)


def _call(query: SavedQuery, expression: str) -> None:
    """The functions an expression calls, also in the texts it gives to `DLookup("Purge()", "Orders")`."""
    found = _functions(expression)
    query.functions += found
    if not api.DOMAIN_FUNCTIONS.isdisjoint(found):
        depth = 0  # of the brackets inside such a call
        for m in _TEXT.finditer(expression):
            if m[4]:
                depth += bool(depth or (m[3] or "").lower() in api.DOMAIN_FUNCTIONS)
            elif m[5]:
                depth = max(depth - 1, 0)
            elif depth and (text := (m[1] or m[2] or "").replace("''", "'").replace('""', '"').strip()):
                query.texts.append(text)
                query.functions += _functions(text)


def _read_export(query: SavedQuery, text: str) -> None:
    operation, target, last = 0, "", ""
    tables: dict[str, str] = {}  # alias, or the table itself -> table
    columns: list[tuple[str, str]] = []
    complete = False  # Access writes other properties, such as "ReturnsRecords", after the query itself
    for path, name, value in _properties(query, text):
        if path == ():
            complete = complete or name not in ("operation", "option", "name", "database", "where", "having", "sql")
            if name == "operation":
                operation = int(value) if value.isdigit() else -1
            elif name == "sql":
                query.sql.append(value)
            elif name == "name":
                target = value
            elif name in ("where", "having"):
                _call(query, value)
        elif path == ("inputtables",):
            if name == "name":
                nested = bool(re.match(r"\W*select\s", value, re.I))
                if nested:
                    _use(query, value)
                else:
                    query.sources.append(value)
                tables[value.lower()] = last = value
            elif name == "alias" and tables:
                tables[value.lower()] = last
        elif len(path) == 1 and path[0]:  # not the layout of the datasheet, which has no name
            if name == "expression":
                _call(query, value)
            if path[0] == "outputcolumns":
                columns.append((name, value))
    query.operation = _OPERATIONS.get(operation, "")
    if operation and not query.operation or not operation and not query.sql:
        query.error = query.error or "line 1: no SQL and no known operation"
    if operation and not re.search(r"^\s*begin\s+inputtables\b", text, re.I | re.M):  # a new, empty query has it too
        query.error = query.error or "line 1: no list of tables"
    if not complete:
        query.error = query.error or f"line {query.function.end_line}: the file ends too early"
    if query.operation in ("SELECT INTO", "INSERT"):
        query.targets = [target]
    elif query.operation == "UPDATE":
        query.targets = _owners([value for name, value in columns if name == "name"], tables)
    elif query.operation == "DELETE":
        query.targets = _owners([value for name, value in columns if value.endswith("*")], tables)


def _owners(columns: list[str], tables: dict[str, str]) -> list[str]:
    """The tables of `Orders.Total` or `[Old Orders].*`; "" when that can't be told."""
    only = next(iter(tables.values())) if len(tables) == 1 else ""
    found = []
    for column in columns:
        owner = re.match(rf"({_FULL_NAME})\s*[.!]\s*(?:\*|{_NAME})\s*$", column)
        name = _bare(owner[1]) if owner else ""
        found.append(tables.get(name.lower(), name) or only)
    return list(dict.fromkeys(found)) or [only]


def _properties(query: SavedQuery, text: str) -> Iterator[tuple[tuple[str, ...], str, str]]:
    """(the blocks it is in, name in lower case, value) of each property."""
    blocks: list[str] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        number, line = i + 1, lines[i].strip()
        i += 1
        word, _, rest = line.partition(" ")
        if word.lower() == "begin":
            blocks.append(rest.strip().lower())
        elif word.lower() == "end":
            if not blocks:
                query.error = query.error or f"line {number}: End without Begin"
            else:
                blocks.pop()
        elif prop := _PROPERTY.match(line):
            value = prop["value"].strip()
            if value.lower() == "begin":  # `dbBinary "GUID" = Begin`, then lines of hex digits
                blocks.append("binary")
                continue
            if value.startswith('"'):
                parts = [value]
                while i < len(lines) and lines[i].strip().startswith('"'):  # a long text goes on in the next line
                    parts.append(lines[i].strip())
                    i += 1
                strings = [_STRING.match(part) for part in parts]
                if not all(strings):
                    query.error = query.error or f"line {number}: a text without its end"
                value = "".join(m[1] if m else part[1:] for m, part in zip(strings, parts, strict=True))
                value = _ESCAPE.sub(lambda m: chr(int(m[1], 8)) if len(m[1]) == 3 else m[1], value)
            yield tuple(blocks), (prop["quoted"] or prop["plain"] or "").lower(), value
        elif line and "binary" not in blocks:
            query.error = query.error or f"line {number}: not a property"
    if blocks:
        query.error = query.error or f"line {len(lines)}: Begin without End"


def _bare(name: str) -> str:
    """`[Order Details]` is `Order Details`."""
    return re.sub(r"\[([^\]]*)\]", r"\1", name).translate(_OUT_OF_NAME).strip()


def _code(sql: str) -> str:
    """The SQL without texts and comments. What is in brackets is a name and stays."""


    def shown(m: re.Match[str]) -> str:
        if m["name"]:
            return f"[{re.sub(chr(92) + 's', ' ', m['name'][1:-1]).translate(_IN_NAME)}]"
        return m["end"] or " "

    return _NOT_CODE.sub(shown, sql)


def _statements(sql: str) -> list[str]:
    """Access runs one statement, but a pass-through query can hold more."""
    ends = [m.end() for m in _NOT_CODE.finditer(sql) if m["end"]]
    parts = [sql[a:b] for a, b in zip([0, *ends], [*ends, len(sql)], strict=True)]
    return [part for part in parts if part.strip(" \t\r\n;")]


def _plain_code(sql: str) -> str:
    code = _code(sql)
    for _ in range(5):  # `ON Clean(a, b) = c`: what is in the brackets of a function isn't a table
        code, count = _PLAIN_CALL.subn(lambda m: m[0] if _word(m[0]) in _SQL_WORDS else " ", code)
        if not count:
            break
    if re.match(r"\W*parameters\s", code, re.I):  # `PARAMETERS [Which day] DateTime; DELETE ...`
        code = code.partition(";")[2]
    return code


def sources(sql: str) -> list[str]:
    """The tables and queries that a statement reads or changes the rows of."""
    return list(dict.fromkeys(_tables(_plain_code(sql)).values()))


def changed_tables(sql: str) -> list[str]:
    """Of a join, only some tables are written to: those in `SET b.Total = 1` or `DELETE b.*`.
    Nothing if the text doesn't say it that way."""
    code = _plain_code(sql)
    tables = _tables(code)
    if deleted := _DELETED.match(code):
        return [tables.get(_bare(deleted[1]).lower(), _bare(deleted[1]))]
    if changed := _SET.match(code):
        return _owners([m[1] for m in _SET_COLUMN.finditer(changed[1])], tables)
    code = _code(sql)
    into = _DEFINED.match(code) or _INTO.search(code)
    return [_bare(into[1])] if into else []


def _tables(code: str) -> dict[str, str]:
    """Alias, or the table itself, in lower case -> table."""
    parts = [m[1] for m in _FROM.finditer(code)] + [m[1] for m in _UPDATED.finditer(code)]
    found = {}
    for part in parts:
        for m in _SOURCE.finditer(part):
            if m[1].lower() not in _SQL_WORDS:
                found[_bare(m[2] or m[1]).lower()] = _bare(m[1])
    return found


def _word(call: str) -> str:
    return call.partition("(")[0].strip().lower()


def _functions(expression: str) -> list[str]:
    code = _code(expression)
    if _DEFINED.match(code) or re.match(r"\W*create\s", code, re.I):  # `CREATE TABLE Orders (Label TEXT(50))`
        return []
    code = _INTO.sub(" , ", code)  # `INSERT INTO Orders (Id)`
    return list(dict.fromkeys(re.sub(r"\s*([.!])\s*", r"\1", _bare(m[1])).lower() for m in _FUNCTION.finditer(code)))


class SavedQueries:
    """The queries of all projects in the repository. As with modules, the nearest one of a name is meant."""

    def __init__(self, project: Project, queries: Iterable[SavedQuery]):
        self.project = project
        self.all = list(queries)
        self.named: dict[str, list[SavedQuery]] = {}
        for query in self.all:
            self.named.setdefault(query.name.lower(), []).append(query)

    def find(self, name: str, path: str) -> tuple[list[SavedQuery], bool]:
        """The queries a name can mean for the file at `path`, and whether it is certain that one of them is meant.
        One from another database in the repository can be a namesake."""
        name = name.strip().rstrip(";").strip()
        if re.fullmatch(_BRACKETED, name):
            name = name[1:-1]
        found = self.named.get(name.lower(), [])
        own = [query for query in found if path.startswith(query.root)]
        if own:
            deepest = max(len(query.root) for query in own)
            return [query for query in own if len(query.root) == deepest], True
        return self.project.nearest("query", name.lower(), path, found, lambda query: query.path), False

    def set_in_code(self, names: Iterable[str], known: bool, texts: list[str], effects: list[SideEffect]) -> None:
        """`QueryDefs("a").SQL = sql`: from then on the query does something else than its file says."""
        given = SavedQuery("", "", Function(qualname="", line=1, end_line=1))
        for text in texts:
            _call(given, text)
            given.texts += sources(text)
        named = [query for name in names for query in self.named.get(name.strip().strip("[]").lower(), [])]
        # Without a name it can be any of them. The folder doesn't tell which database is meant:
        # code can be shared, or open another one
        for query in named if known else self.all:
            query.functions += [name for name in given.functions if name not in query.functions]
            query.texts += [text for text in given.texts if text not in query.texts]
            listed = query.function.side_effects
            for effect in effects:
                effect = replace(effect, detail=effect.detail or query.name) if effect.op == "unknown" else effect
                same = [e for e in listed if (e.op, e.verb) == (effect.op, effect.verb)]
                if effect not in same and (not same or len(listed) < _MAX_CHANGES):
                    listed.append(effect)


def link_queries(queries: SavedQueries, judge: Callable[[str], tuple[str, str, str]]) -> None:
    """What each query does: its own effects, and the queries and VBA functions it uses."""
    project = queries.project
    for query in queries.all:
        effects = {_key(effect): effect for effect in query.function.side_effects}
        calls: set[str] = set()

        def add(kind: str, op: str, detail: str = "", verb: str = "", call: str = query.name) -> None:
            detail = "" if _PRIVATE.search(detail) else detail
            call = "a function" if _PRIVATE.search(call) and call != query.name else call
            effect = SideEffect(kind=kind, op=op, call=call, line=1, detail=detail, verb=verb)
            effects.setdefault(_key(effect), effect)

        def judged_as(sql: str) -> tuple[str, str, str, str]:
            return sql, *judge(re.sub(r"\bdistinctrow\b", "", sql, flags=re.I).lstrip("( \t\r\n"))

        judged = []
        for whole in query.sql:
            writes = [part for part in map(judged_as, _statements(whole)) if part[1] == "write"]
            judged += writes or [judged_as(whole)]
        for sql, op, detail, verb in judged:
            tables = [name for name in changed_tables(sql) if name] if op == "write" else []
            for table in tables:
                add("db", op, table, verb)
            if op != "read" and not tables:
                add("db", op, detail or (query.name if op == "unknown" else ""), verb or "saved query")
        for target in query.targets:
            add("db", "write", target, query.operation)
        reads = all(op == "read" for _, op, _, _ in judged) and query.operation in ("", *_READS)
        for source in dict.fromkeys(query.sources):
            if GAP in source:
                continue
            found, certain = queries.find(source, query.path)
            calls.update(other.function_key for other in found if other is not query)
            if reads and not (found and certain):
                add("db", "read", source, query.operation or "SELECT")
        for text in dict.fromkeys(query.texts):
            calls.update(other.function_key for other in queries.find(text, query.path)[0] if other is not query)
        for name in dict.fromkeys(query.functions):
            owner, _, last = name.replace("!", ".").rpartition(".")
            on_server = owner not in ("", *api.LIBRARY_PREFIXES)  # `dbo.Purge(1)`
            procs = project.publics_named(last, query.path)
            calls.update(proc.key for proc in procs)
            if on_server or not procs and last not in _KNOWN_FUNCTIONS:
                add("unresolved", "unknown", call=name)
        if query.error:
            add("unresolved", "unknown", verb="parse error", call="a query that could not be read")
        query.function.side_effects = sorted(effects.values(), key=lambda e: (e.kind, e.call, e.detail, e.verb))
        query.function.calls = sorted(calls)
        query.function.call_sites = dict.fromkeys(query.function.calls, 1)


def used_only_by_queries(queries: SavedQueries, calls: dict[str, list[str]], entries: Iterable[str]) -> set[str]:
    """Functions that are part of a query's flow, and so no entry points themselves. One that no other
    entry point leads to stays one: nothing that has effects may disappear."""
    calls = calls | {query.function_key: query.function.calls for query in queries.all}
    used = {key for query in queries.all for key in query.function.calls} & set(entries)
    reached: set[str] = set()

    def follow(start: list[str]) -> None:
        reached.update(start)
        todo = list(start)
        while todo:
            for key in calls.get(todo.pop(), ()):
                if key not in reached:
                    reached.add(key)
                    todo.append(key)

    follow([key for key in entries if key not in used])
    stay = set()
    for key in sorted(used):
        if key not in reached:
            stay.add(key)
            follow([key])
    return used - stay


def _key(effect: SideEffect) -> tuple[str, str, str, str, str]:
    return effect.kind, effect.op, effect.detail, effect.verb, effect.call
