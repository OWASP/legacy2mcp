"""Language-independent helpers shared by the analyzers."""

from __future__ import annotations

import re
from collections.abc import Iterator

SQL_WRITE_VERBS = {"INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "TRUNCATE", "ALTER", "CREATE", "REPLACE", "UPSERT"}
SQL_READ_VERBS = {"SELECT", "WITH", "SHOW", "EXPLAIN"}

_SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+[\"`\[]?([A-Za-z_][\w.]*)", re.IGNORECASE
)
# `WITH name AS (`, however the name is written
_CTE_RE = re.compile(r"\bAS\s+(?:NOT\s+)?(?:MATERIALIZED\s+)?\(", re.IGNORECASE)

# EXPLAIN only plans a statement; with ANALYZE, PostgreSQL also runs it.
_EXPLAIN_RE = re.compile(r"EXPLAIN\s+(?:\(([^)]*)\)|((?:(?:ANALY[ZS]E|VERBOSE)\b\s*)+))", re.IGNORECASE)
_EXPLAIN_ANALYZE_RE = re.compile(r"\bANALY[ZS]E\b(?!\s+(?:FALSE|OFF|0)\b)", re.IGNORECASE)
_SQL_BRACKETED_RE = re.compile(r"\[((?:[^\]]|\]\])+)\]")
# One part of a name in `sql_code` output: orders, [Order Archive], archive_{year},
# %s or $(year). No character may fit in two ways, or a long text takes very long.
_SQL_PART = (
    r"(?:\[(?!\#)[^\[\]]*\]|(?!\$?\d|[@#])"
    r"(?:[\w$#@?]|(?![\w\s])[^\x00-\x7f]|\{+[^{}]*\}+|%(?:\([^()]*\))?s|\$\([^()]*\)|U&(?=Q))+)"
)
# `SELECT ... INTO backup FROM orders` creates a table. A temporary table
# (`INTO TEMP t`, `INTO #t`) and variables (`INTO @x`, `INTO a, b`) don't count.
# Between the name and FROM, Access allows `IN 'file'` and SQL Server `ON filegroup`.
# `sql_code` turns INTO"x"FROM"y" into INTOQ  FROMQ.
_SELECT_INTO_RE = re.compile(
    r"\bINTO(?:\s+|(?=\[|Q\s))(?!(?:TEMP|TEMPORARY)\s)(?:UNLOGGED\s+)?(?:TABLE(?:\s+|(?=\[|Q\s)))?"
    # the last form is for a name that is cut off or built in pieces: [orders
    rf"(?P<target>(?:OUTFILE|DUMPFILE)\b"
    rf"|(?:{_SQL_PART}(?:\s*\.[\s.]*{_SQL_PART}){{0,8}}|(?<=\s)[A-Za-z_\[{{][\w.\[\]{{}}]*)"
    r"(?:\s*\bIN\b(?:\s*Q)?(?:\s*\[[^\[\]]*\])?"
    rf"|\s*\bON(?:\s+|(?=\[))(?:\[[^\[\]]*\]|{_SQL_PART}))?\s*\bFROMQ?\b)",
    re.IGNORECASE,
)
_SQL_NAME_PART_RE = re.compile(
    r"""\[((?:[^\]]|\]\])+)\]|"((?:[^"]|"")+)"|`((?:[^`]|``)+)`|([^\s.\[\]"`]+)"""
)
_SQL_DOTS_RE = re.compile(r"\s*(\.[\s.]*)?")
# Anything else in a name, such as a connection string, stays out of the report.
_SQL_PLAIN_NAME_RE = re.compile(r"[\w $#@&'().\]\x80-\U0010ffff-]+")
# A routine's body isn't run by the statement that creates it.
_SQL_ROUTINE_RE = re.compile(
    r"\s*(?:CREATE|ALTER)\b[^;(]*?\b(?:TRIGGER|PROCEDURE|PROC|FUNCTION)\b", re.IGNORECASE
)
_SQL_NAME_RE = re.compile(r"[\"`\[]?([A-Za-z_][\w.]*)")
_SQL_DELETE_VERBS = {"DELETE", "TRUNCATE", "DROP"}
# `BEGIN` can open a block or transaction with no `;` before the first statement.
_SQL_BEGIN_RE = re.compile(
    r"BEGIN\b(?:\s+(?:TRANSACTION|TRAN|WORK|TRY|DEFERRED|IMMEDIATE|EXCLUSIVE)\b)*\s*", re.IGNORECASE
)
# A write verb is also an English word ("Failed; update your settings"), so after
# text that isn't known to be SQL the rest of the statement has to fit too.
_SQL_WRITE_RE = re.compile(
    r"(?:DELETE\s+(?:TOP\s*\([^()]*\)\s*(?:PERCENT\s+)?)?(?:FROM\b|\S+\s+(?:FROM|WHERE)\b)"
    r"|UPDATE\s.+?\bSET\b"
    r"|INSERT\s+[^\s(]+\s*(?:\([^()]*\)\s*)?\bEXEC(?:UTE)?\b"
    r"|(?:INSERT|REPLACE|UPSERT|MERGE)\s.*?\b(?:INTO|VALUES|SELECT|USING)\b"
    r"|TRUNCATE\s+\S+\s*$"
    r"|(?:CREATE|ALTER|DROP|TRUNCATE)\s+(?:(?:OR\s+REPLACE|GLOBAL|TEMP|TEMPORARY|UNLOGGED|UNIQUE|MATERIALIZED)\s+)*"
    r"(?:TABLE|VIEW|INDEX|SEQUENCE|SCHEMA|DATABASE|TRIGGER|PROCEDURE|PROC|FUNCTION)\b)",
    re.IGNORECASE | re.DOTALL,
)
# A statement keyword needs no space before `*`, a quoted name or a comment: `SELECT*FROM t`,
# `UPDATE[orders]`, `INSERT/*+ APPEND */INTO t`. A bracket or a string can also follow SELECT,
# but only counts as SQL with a FROM after it, as `select('id')` is common in other code.
_SQL_GLUED_VERB_RE = re.compile(
    r"(?:SELECT(?=\*|[(\'].*\bFROM\b)"
    r"|(?:SELECT|UPDATE|TRUNCATE|WITH)(?=[\"`\[])"
    r"|(?:SELECT|INSERT|UPDATE|DELETE|MERGE|REPLACE|UPSERT|TRUNCATE|CREATE|ALTER|DROP|WITH|EXPLAIN|SHOW)(?=/\*|--))",
    re.IGNORECASE | re.DOTALL,
)
# T-SQL needs no `;` between statements: `SET NOCOUNT ON DELETE FROM orders`. Only
# these openings are searched for one, as "Set a date, then delete from ..." is prose.
_TSQL_OPENING_RE = re.compile(
    r"(?:DECLARE\s+@|SET\s+(?:@|(?:NOCOUNT|ROWCOUNT|ARITHABORT|ARITHIGNORE|DATEFIRST|DATEFORMAT|TEXTSIZE"
    r"|TRANSACTION\s+ISOLATION|[A-Z]+_[A-Z_]+)\b))",
    re.IGNORECASE,
)
_TSQL_ROUTINE_RE = re.compile(
    r"\b(?:CREATE|ALTER)\s+(?:OR\s+ALTER\s+)?(?:TRIGGER|PROCEDURE|PROC|FUNCTION)\b", re.IGNORECASE
)
# Not the UPDATE of a cursor's `FOR UPDATE`, or part of a name such as @delete.
_TSQL_NEXT_RE = re.compile(
    r"(?<![\w@#$.\[])(?<!\bFOR\s)(?:INSERT|UPDATE|DELETE|MERGE|REPLACE|UPSERT|TRUNCATE|CREATE|ALTER|DROP|SELECT"
    r"|EXEC(?:UTE)?)\b", re.IGNORECASE
)
# After these comes a name, not a statement: `SELECT id, delete FROM rights`.
_SQL_BEFORE_NAME_RE = re.compile(r"(?:,|\b(?:SELECT|DISTINCT|ALL|AS|BY|FOR|AND|OR|NOT|WHERE)\b)(?P<gap>\s*)\Z", re.IGNORECASE)
_SQL_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
# Some analyzers pass a string as it is written in the source: "SELECT 1\nDELETE FROM t".
_SQL_ESCAPED_SPACE_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\([nrt])")
# A query that moves a sequence: NEXT VALUE FOR s, Db2's NEXTVAL FOR s, Oracle's s.NEXTVAL,
# PostgreSQL's nextval('s') and setval('s', 5), Firebird's GEN_ID(s, 1). GEN_ID(s, 0) only
# looks at the current value.
_SQL_SEQUENCE_RE = re.compile(
    r"\bNEXT\s+VALUE\s+FOR\b"
    # not a column before a locking clause: `WHERE id = nextval FOR UPDATE`
    r"|\bNEXTVAL\s+FOR\b(?!\s+(?:UPDATE|SHARE|READ|FETCH|XML|JSON)\b(?!\s*\.))"
    r"|\.\s*(?P<oracle>NEXTVAL)\b(?!\s*\()"
    r"|\b(?:NEXTVAL|SETVAL)\s*\("
    r"|(?<![\w$#.])GEN_ID\s*\((?![^(),]*,\s*[+-]?0+\s*\))",
    re.IGNORECASE,
)
_SQL_BEFORE_NEXTVAL_RE = re.compile(
    r"""(?:"([A-Za-z_][\w$#]*)"|(?<![\w$#.'"\]])([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*){0,3}))\s*\Z"""
)
_SQL_SEQUENCE_NAME_RE = re.compile(
    r"""\s*(?:'"?([A-Za-z_][\w$.]*)"?'(?=\s*(?:::|[,)]))|(?P<name>[A-Za-z_"`\[]))"""
)
_SQL_NOT_A_NAME_RE = re.compile(r"[\w.$]+(?:\s*\(|')")  # get_name('orders'), E'order_seq'
# REPLACE(name, 'a', 'b') is a function, and INNER MERGE JOIN a hint.
_SQL_NOT_A_WRITE_RE = re.compile(r"\s*(?:\(|JOIN\b)", re.IGNORECASE)
_SQL_NAME_END_RE = re.compile(r"[^\[\]\n]{0,200}\]")
# `USE shop` ends its line or has an upper-case keyword after it, unlike "Use the form to ...".
_SQL_USE_RE = re.compile(rf"USE\s+{_SQL_PART}(?=[^\S\n]*\n|\s+(?-i:[A-Z]{{2}}))", re.IGNORECASE)
# A stored procedure call, in `sql_code` output. "Call" and "execute" also start log
# messages ("Execute order 66"), so a plain name counts only after an upper-case
# keyword or with parentheses or @parameters, and what follows has to be arguments.
_SQL_PROC_NAME = rf"{_SQL_PART}(?:\s*\.+{_SQL_PART})*"
_SQL_PROC_RE = re.compile(
    # JDBC and ODBC: {call p(?)}, {? = call p}
    rf"\{{\s*(?:\?\s*=\s*)?(?P<escape>CALL)\s+(?P<escaped>{_SQL_PROC_NAME})"
    rf"|(?P<call>CALL)\s+(?:(?P<called>{_SQL_PROC_NAME})\s*\("
    rf"|(?:(?<=(?-i:CALL)\s)|(?=\S*[_.\[]))(?P<bare>{_SQL_PROC_NAME})\s*$)"
    # EXEC p, EXEC @result = dbo.p @id = 1, EXECUTE prepared(1)
    r"|(?P<exec>EXEC(?:UTE)?)(?!\s+IMMEDIATE\b)(?:\s+(?:@\w+\s*=\s*)?"
    rf"(?:(?:(?<=(?-i:EXEC)\s)|(?<=(?-i:EXECUTE)\s)|(?<==)|(?<==\s)|(?=\S*[_.\[])|(?=\S+\s+@))"
    rf"(?P<executed>{_SQL_PROC_NAME})|@\w+)"
    r"\s*(?:$|[@?:$%{(\d,-]|N\s|Q\s|(?:NULL|DEFAULT|WITH|SELECT|EXEC|EXECUTE|END|COMMIT)\b)"
    # dynamic SQL: EXEC (@sql)
    r"|\s*\([^()]*\)\s*$)",
    re.IGNORECASE,
)


def sql_code(sql: str, bracket_names: bool = False) -> str:
    """Remove SQL comments and quoted content while keeping token boundaries.

    In SQL Server and Access, brackets quote a name: [Bob's orders; old]. In
    PostgreSQL they hold an array: ARRAY[']']. The text doesn't say which it is, so
    a caller has to read it both ways. bracket_names picks the first one."""
    clean = list(sql)
    i = 0
    size = len(sql)
    while i < size:
        if sql.startswith("--", i):
            end = sql.find("\n", i + 2)
            end = size if end < 0 else end
            clean[i:end] = " " * (end - i)
            i = end
            continue
        if sql.startswith("/*", i):
            start = i
            i += 2
            depth = 1
            while i < size and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            clean[start:i] = " " * (i - start)
            continue
        if sql[i] == "'":
            start = i
            i += 1
            while i < size:
                if sql[i] == "'":
                    if i + 1 < size and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                if sql[i] == "\\" and i + 1 < size:
                    i += 2
                else:
                    i += 1
            clean[start:i] = " " * (i - start)
            continue
        if sql[i] in '"`':
            start = i
            quote = sql[i]
            i += 1
            while i < size:
                if sql[i] == quote:
                    if i + 1 < size and sql[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            clean[start:i] = "Q" + " " * (i - start - 1)
            continue
        if bracket_names and sql[i] == "[":
            name = _SQL_BRACKETED_RE.match(sql, i)
            if name:
                clean[i + 1:name.end() - 1] = re.sub(r"[^\w#{}]", "_", name.group(1))
                i = name.end()
                continue
            bracket_names = False  # no `]` in the rest
        if sql[i] == "$":
            delimiter = re.match(r"\$[A-Za-z_0-9]*\$", sql[i:])
            if delimiter:
                marker = delimiter.group(0)
                start = i
                close = sql.find(marker, i + len(marker))
                i = size if close < 0 else close + len(marker)
                clean[start:i] = " " * (i - start)
                continue
        i += 1
    return "".join(clean)


def _sql_word(code: str, position: int) -> tuple[str, int]:
    match = re.match(r"\s*([A-Za-z_][A-Za-z_0-9]*)\b", code[position:])
    if not match:
        return "", position
    return match.group(1).upper(), position + match.end()


def _sql_close_paren(code: str, position: int) -> int:
    if position >= len(code) or code[position] != "(":
        return -1
    depth = 0
    for index in range(position, len(code)):
        if code[index] == "(":
            depth += 1
        elif code[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def sql_statement_verb(code: str, position: int = 0) -> tuple[str, int]:
    """(verb, offset just past it) of a statement in `sql_code` output, walking
    WITH CTEs and their main statement. A CTE that writes wins over the main
    statement. The verb is "" when the statement can't be followed."""
    while position < len(code) and (code[position].isspace() or code[position] == "("):
        position += 1
    verb, end = _sql_word(code, position)
    if verb != "WITH":
        return verb, end

    position = end
    next_word, next_end = _sql_word(code, position)
    if next_word == "RECURSIVE":
        position = next_end

    while True:
        bracketed = re.match(r"\s*\[[^\]]+\]", code[position:])  # SQL Server: [name]
        if bracketed:
            position += bracketed.end()
        elif (name := _sql_word(code, position))[0]:
            position = name[1]
        else:
            return "", position
        while position < len(code) and code[position].isspace():
            position += 1
        if position < len(code) and code[position] == "(":
            close = _sql_close_paren(code, position)
            if close < 0:
                return "", position
            position = close + 1

        keyword, position = _sql_word(code, position)
        if keyword != "AS":
            return "", position
        keyword, keyword_end = _sql_word(code, position)
        if keyword == "NOT":
            keyword, position = _sql_word(code, keyword_end)
            if keyword != "MATERIALIZED":
                return "", position
        elif keyword == "MATERIALIZED":
            position = keyword_end

        while position < len(code) and code[position].isspace():
            position += 1
        close = _sql_close_paren(code, position)
        if close < 0:
            return "", position
        cte_verb, cte_end = sql_statement_verb(code, position + 1)
        if cte_verb in {"INSERT", "UPDATE", "DELETE", "MERGE"}:
            return cte_verb, cte_end
        position = close + 1
        while position < len(code) and code[position].isspace():
            position += 1
        if position < len(code) and code[position] == ",":
            position += 1
            continue
        return sql_statement_verb(code, position)


def _sql_outer(code: str) -> str:
    """`sql_code` output with everything inside parentheses blanked."""
    depth = 0
    outer = []
    for char in code:
        depth -= char == ")" and depth > 0
        outer.append(" " if depth else char)
        depth += char == "("
    return "".join(outer)


def sql_select_into(code: str) -> int:
    """Offset of the table or file that a SELECT in `sql_code` output writes with
    INTO, or -1. Only the outermost query can have one."""
    match = _SELECT_INTO_RE.search(_sql_outer(code))
    return match.start("target") if match else -1


def sql_sequence(code: str) -> re.Match[str] | None:
    """The first place in `sql_code` output that moves a sequence. It hands out the
    next number, which a rollback doesn't take back, so such a query is a write."""
    return _SQL_SEQUENCE_RE.search(code)


def _sql_sequence_effect(statement: str, bracket_names: bool) -> tuple[str, str, str] | None:
    code = sql_code(statement, bracket_names)
    match = sql_sequence(code)
    if not match:
        return None
    if match["oracle"]:
        found = _SQL_BEFORE_NEXTVAL_RE.search(statement[max(0, match.start() - 200):match.start()])
        name = (found.group(1) or found.group(2)) if found else ""
    else:
        found = _SQL_SEQUENCE_NAME_RE.match(statement, match.end())
        name = found.group(1) if found else ""  # nextval('order_seq')
        if found and found["name"] and not _SQL_NOT_A_NAME_RE.match(statement, found.start("name")):
            name = _sql_name(statement, code, found.start("name"))
    return "write", name or "NEXT VALUE", "NEXT VALUE"


def _sql_name(sql: str, code: str, position: int) -> str:
    """The name at position without its quotes, or as much as is safe to show.
    code is the `sql_code` of sql, where comments are blank."""
    parts, start, dots = [], position, "."
    while dots:
        position += 2 * code.startswith(("U&Q", "u&Q"), position)  # PostgreSQL: U&"orders"
        quoted = position < len(sql) and sql[position] in '["`'
        part = _SQL_NAME_PART_RE.match(sql if quoted else code, position)
        text = next(filter(None, part.groups())).replace("]]", "]") if part else ""
        if part and not quoted:
            text = re.split('["`]', sql[position:part.end()])[0]
        if not part or not _SQL_PLAIN_NAME_RE.fullmatch(text) or not text.isprintable():
            m = _SQL_NAME_RE.match(sql, start)
            return m.group(1) if m else ""
        gap = _SQL_DOTS_RE.match(code, part.end())
        dots = "".join((gap.group(1) or "").split())
        parts += [text, dots]
        position = gap.end()
    return "".join(parts)


def _sql_space_verb(statement: str) -> str:
    """The statement with a space after its first keyword, when SQL let it be left out."""
    glued = _SQL_GLUED_VERB_RE.match(statement)
    return f"{glued.group()} {statement[glued.end():]}" if glued else statement


def _select_kind(statement: str, verb: str, bracket_names: bool) -> tuple[str, str]:
    """(verb, op) of a query, which writes when it is a SELECT ... INTO or moves a sequence."""
    code = sql_code(statement, bracket_names)
    if sql_select_into(code) >= 0:
        return "SELECT INTO", "write"
    if sql_sequence(code):
        return "NEXT VALUE", "write"
    return verb, "read"


def _sql_procedure_call(statement: str, bracket_names: bool) -> tuple[str, str, str] | None:
    """The effect of a statement that runs a stored procedure. What the procedure
    does isn't in the statement, so it can't be called a read."""
    code = sql_code(statement, bracket_names)
    match = _SQL_PROC_RE.match(code)
    if not match:
        return None
    verb = (match["escape"] or match["call"] or match["exec"]).upper()
    name = next((g for g in ("escaped", "called", "bare", "executed") if match[g]), None)
    if name is None:
        return "unknown", verb, verb
    start = match.start(name)
    end = code.find("(", start)  # the arguments aren't part of the name
    end = len(code) if end < 0 else end
    return "unknown", _sql_name(statement[:end], code[:end], start) or verb, verb


def _sql_statement_effect(stripped: str, bracket_names: bool) -> tuple[str, str, str] | None:
    """`sql_effect` for one statement with no surrounding whitespace."""
    if not stripped:
        return None
    stripped = _sql_space_verb(stripped)
    verb = stripped.split(None, 1)[0].upper()
    if verb == "WITH":
        # The CTEs or the statement after them can write.
        main_verb, end = sql_statement_verb(sql_code(stripped, bracket_names))
        if main_verb in SQL_WRITE_VERBS:
            m = _SQL_TABLE_RE.search(stripped, end - len(main_verb))
            return "write", (m.group(1) if m else main_verb), main_verb
        if main_verb in {"SELECT", "VALUES", "TABLE"}:
            verb, op = _select_kind(stripped, verb, bracket_names)
        elif _CTE_RE.search(stripped):
            op = "unknown"
        else:
            return None  # prose, e.g. a log message starting with "With"
    elif verb in SQL_WRITE_VERBS:
        op = "write"
    elif verb == "SELECT":
        verb, op = _select_kind(stripped, verb, bracket_names)
    elif verb in SQL_READ_VERBS:
        explain = _EXPLAIN_RE.match(sql_code(stripped, bracket_names)) if verb == "EXPLAIN" else None
        if explain and _EXPLAIN_ANALYZE_RE.search(explain.group(0)):
            explained = _sql_statement_effect(stripped[explain.end():].strip(), bracket_names)
            if explained and explained[0] != "read":
                return explained
        op = "read"
    else:
        return _sql_procedure_call(stripped, bracket_names)
    if verb == "SELECT INTO":
        code = sql_code(stripped, bracket_names)
        return op, _sql_name(stripped, code, sql_select_into(code)) or verb, verb
    if verb == "NEXT VALUE":
        return _sql_sequence_effect(stripped, bracket_names)
    m = _SQL_TABLE_RE.search(stripped)
    return op, (m.group(1) if m else verb), verb


def _starts_statement(sql: str, code: str, match: re.Match[str]) -> bool:
    """Whether a `_TSQL_NEXT_RE` match after a query or USE begins a new statement. It has
    to begin a line or be in upper case, as "Select rows to delete from the list" is prose."""
    word, start, end = match.group().upper(), match.start(), match.end()
    line = code[max(0, start - 200):start].rpartition("\n")[2]
    if line.strip() and not match.group().isupper():
        return False
    before = _SQL_BEFORE_NAME_RE.search(code[max(0, start - 200):start])
    if before and word != "SELECT":
        # `code` leaves out strings and comments. After a string this is a statement again.
        between = sql[start - len(before["gap"]):start]
        if "'" not in _SQL_COMMENT_RE.sub("", between):
            return False
    if word not in {"SELECT", "EXEC", "EXECUTE"} and _SQL_NOT_A_WRITE_RE.match(code, end):
        return False
    if re.search(r"(?:^|\s)#\s", line):
        return False  # a MySQL comment
    # in a name: [To delete from list]
    return line.rfind("[") <= line.rfind("]") or not _SQL_NAME_END_RE.match(code, end)


def _tsql_unseparated(sql: str, code: str) -> Iterator[tuple[int, int]]:
    """(start, end) of each write, query or EXEC that follows a T-SQL SET or DECLARE, a USE
    or a query in code, the `sql_code` of sql, with only whitespace between them."""
    use = _SQL_USE_RE.match(code)
    batch = use or sql_statement_verb(code)[0] == "SELECT"
    if not batch and not _TSQL_OPENING_RE.match(code):
        return
    outer = _sql_outer(code)
    routine = _TSQL_ROUTINE_RE.search(outer)
    end = routine.end() if routine else len(code)  # its body isn't run
    found = list(_TSQL_NEXT_RE.finditer(outer, use.end() if use else 0, end))
    starts, past = [], 0
    for index, match in enumerate(found):
        if match.start() < past or (batch and not _starts_statement(sql, code, match)):
            continue
        if match.group().upper() not in {"SELECT", "EXEC", "EXECUTE"}:
            # UPDATE has its SET, and INSERT its VALUES or SELECT, before the next statement.
            # Looking further each time would take very long in a long text.
            following = index + 1 < len(found) and match.group().upper() in {"INSERT", "UPDATE", "MERGE", "REPLACE", "UPSERT"}
            write = _SQL_WRITE_RE.match(outer, match.start(), found[index + 1].end() if following else end)
            if not write:
                continue
            past = write.end()
        starts.append(match.start())
    yield from zip(starts, [*starts[1:], end])


def _sql_statements(sql: str, code: str) -> Iterator[tuple[str, str]]:
    """(statement, its `sql_code`) for each statement, without the comments or
    `BEGIN` before it. Stops at a routine, whose body has its own semicolons."""
    start = 0
    while start < len(code):
        end = code.find(";", start)
        end = len(code) if end < 0 else end
        start += len(code[start:end]) - len(code[start:end].lstrip())
        begin = _SQL_BEGIN_RE.match(code, start, end)
        if begin:
            start = begin.end()
        if start < end:
            yield sql[start:end].strip(), code[start:end].strip()
            for first, last in _tsql_unseparated(sql[start:end], code[start:end]):
                yield sql[start + first:start + last].strip(), code[start + first:start + last].strip()
        if _SQL_ROUTINE_RE.match(code, start):
            return
        start = end + 1


def sql_effect(sql: str) -> tuple[str, str, str] | None:
    """(op, detail, verb) for a literal SQL string, or None if it doesn't look like SQL.

    detail is the first table named (FROM/INTO/UPDATE/...), falling back to
    the statement verb when no table can be pulled out. When the string holds
    several statements, the most dangerous one is reported: a delete, then any
    other write, then one that can't be classified, then a read. A stored procedure
    call can't be classified; its detail is the procedure's name.

    When the first statement isn't recognised (`BEGIN`, `SET ...`), a write after
    it is still reported. A read is not, as the first statement could do anything.

    T-SQL can leave out the `;` between statements. That is followed after SET, DECLARE,
    USE and a query."""
    unescaped = _SQL_ESCAPED_SPACE_RE.sub(lambda m: m[1] + {"n": "\n", "r": "\r", "t": "\t"}[m[2]], sql)
    if unescaped != sql:
        # or it is a path in a comment, C:\new, which hides nothing
        return sql_effect(unescaped) or _sql_worst_effect(sql)
    return _sql_worst_effect(sql)


def _sql_worst_effect(sql: str) -> tuple[str, str, str] | None:
    """The worse of the two ways to read brackets, see `sql_code`."""
    effect = _sql_effect(sql, bracket_names=False)
    if "[" not in sql:
        return effect
    named = _sql_effect(sql, bracket_names=True)
    if effect is None or (named and _sql_danger(named) > _sql_danger(effect)):
        return named
    return effect


def _sql_effect(sql: str, bracket_names: bool) -> tuple[str, str, str] | None:
    """`sql_effect` for one of the two ways to read brackets, see `sql_code`."""
    stripped = sql.strip()
    code = sql_code(stripped, bracket_names)
    lead = len(code) - len(code.lstrip())
    stripped = stripped[lead:]
    code = code[lead:]
    routine = _SQL_ROUTINE_RE.match(code)
    if ";" not in code or routine:
        first = _sql_statement_effect(stripped, bracket_names)
        if first and (routine or sql_statement_verb(code)[0] != "SELECT"):
            return first
    else:
        first = _sql_statement_effect(stripped[:code.index(";")].strip(), bracket_names)
    worst = first
    for statement, statement_code in _sql_statements(stripped, code):
        effect = _sql_statement_effect(statement, bracket_names)
        if effect is None:
            continue
        if first is None:
            statement_code = _sql_space_verb(statement_code)
            verb = statement_code.split(None, 1)[0].upper()
            if effect[0] == "read" or (verb in SQL_WRITE_VERBS and not _SQL_WRITE_RE.match(statement_code)):
                continue
            if effect[2] == "SELECT INTO":
                # In a PL/SQL or T-SQL block, INTO can name a variable.
                effect = _sql_sequence_effect(statement, bracket_names) or ("unknown", effect[1], effect[2])
        if worst is None or _sql_danger(effect) > _sql_danger(worst):
            worst = effect
    return worst


def _sql_danger(effect: tuple[str, str, str]) -> int:
    op, _detail, verb = effect
    if op == "write":  # a table says more than the sequence that numbers its rows
        return 4 if verb in _SQL_DELETE_VERBS else 2 if verb == "NEXT VALUE" else 3
    return 1 if op == "unknown" else 0
