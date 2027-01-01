"""Lightweight static analysis of IBM i RPG / RPGLE / SQLRPGLE and CL source files."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

_NATIVE_READ_OPS = frozenset({"chain", "read", "reade", "readp", "readpe", "setll", "setgt"})
_NATIVE_WRITE_OPS = frozenset({"write", "update", "delete"})
_FIXED_SUPPORTED_OPS = (
    _NATIVE_READ_OPS | _NATIVE_WRITE_OPS | frozenset({"exfmt", "exsr", "call", "callb", "begsr", "endsr", "return"})
)

_DCL_PROC_RE = re.compile(r"^\s*dcl-proc\s+([a-z_@#$][a-z0-9_@#$]*)\b(.*)$", re.IGNORECASE)
_END_PROC_RE = re.compile(r"^\s*end-proc\b", re.IGNORECASE)
_DCL_PI_RE = re.compile(r"^\s*dcl-pi\b", re.IGNORECASE)
_END_PI_RE = re.compile(r"^\s*end-pi\b", re.IGNORECASE)
_DCL_PARM_RE = re.compile(r"^\s*(?:dcl-parm\s+)?([a-z_@#$][a-z0-9_@#$]*)\s+([a-z0-9_()*]+)", re.IGNORECASE)
_DCL_F_RE = re.compile(r"^\s*dcl-f\s+([a-z_@#$][a-z0-9_@#$]*)\b(.*)$", re.IGNORECASE)
_BEGSR_RE = re.compile(r"^\s*begsr\s+([a-z_@#$][a-z0-9_@#$]*)\s*;?\s*$", re.IGNORECASE)
_ENDSR_RE = re.compile(r"^\s*endsr\b", re.IGNORECASE)

_EXSR_RE = re.compile(r"^\s*exsr\s+([a-z_@#$][a-z0-9_@#$]*)\s*;?\s*$", re.IGNORECASE)
_EXFMT_RE = re.compile(r"^\s*exfmt\s+([a-z_@#$][a-z0-9_@#$]*)\b", re.IGNORECASE)
_CALLP_RE = re.compile(r"^\s*(?:callp\s+)?([a-z_@#$][a-z0-9_@#$]*)\s*\((.*)\)\s*;?\s*$", re.IGNORECASE)
_FREE_NATIVE_OP_RE = re.compile(
    r"^\s*(chain|reade|readpe|readp|read|setll|setgt|write|update|delete)\b(.*)$",
    re.IGNORECASE,
)
_FREE_CALL_RE = re.compile(r"^\s*(callb?)\s+(.+?)\s*;?\s*$", re.IGNORECASE)

_EXEC_SQL_START_RE = re.compile(r"^\s*(?:c\s*/\s*)?exec\s+sql\b(.*)$", re.IGNORECASE)
_END_EXEC_RE = re.compile(r"\b(?:c\s*/\s*)?end-exec\b", re.IGNORECASE)

_HTTP_OP_RE = re.compile(
    r"\bqsys2\.(http_(?:get|post|put|delete|patch)[a-z0-9_]*)\s*\(([^)]*)\)",
    re.IGNORECASE,
)
_URL_LITERAL_RE = re.compile(r"'((?:https?://|/)[^']*)'", re.IGNORECASE)
_QUOTED_NAME_RE = re.compile(r"^\s*'([^']+)'\s*$")
_IDENT_RE = re.compile(r"[a-z_@#$][a-z0-9_@#$]*", re.IGNORECASE)

_IFS_WRITE_CALL_RE = re.compile(r"\b(ifs_write[a-z0-9_]*|open|write|unlink)\s*\((.*)\)", re.IGNORECASE)
_IFS_WRITE_FLAGS = ("o_wronly", "o_rdwr", "o_creat", "o_append", "o_trunc")

_CL_PGM_RE = re.compile(r"^\s*pgm\b(.*)$", re.IGNORECASE)
_CL_ENDPGM_RE = re.compile(r"^\s*endpgm\b", re.IGNORECASE)
_CL_CALL_RE = re.compile(r"\bcall\s+pgm\s*\(\s*([^)]+?)\s*\)", re.IGNORECASE)
_CL_SCHED_RE = re.compile(r"\b(addjobscde|sbmjob)\b", re.IGNORECASE)
_CL_PARM_RE = re.compile(r"\bparm\s*\(\s*([^)]+)\)", re.IGNORECASE)

_FIXED_SPEC_TYPES = frozenset({"h", "f", "d", "i", "c", "o", "p"})


class _RpgParseError(ValueError):
    """Unparseable or unterminated RPG / CL construct."""


@dataclass
class _ScopeState:
    qualname: str
    line: int
    end_line: int
    is_exported: bool = False
    has_exfmt: bool = False
    params: list[Param] = field(default_factory=list)
    decorators: list[str] = field(default_factory=list)
    calls: set[str] = field(default_factory=set)
    call_sites: dict[str, int] = field(default_factory=dict)
    side_effects: list[SideEffect] = field(default_factory=list)

    def add_call(self, target: str, line: int) -> None:
        self.calls.add(target)
        self.call_sites.setdefault(target, line)

    def add_effect(self, effect: SideEffect) -> None:
        self.side_effects.append(effect)

    def to_function(self) -> Function:
        return Function(
            qualname=self.qualname,
            line=self.line,
            end_line=max(self.line, self.end_line),
            params=self.params,
            decorators=self.decorators,
            calls=sorted(self.calls),
            side_effects=self.side_effects,
            call_sites=self.call_sites,
        )


def _strip_rpg_comment(line: str) -> str:
    """Strip RPG // line comments outside single-quoted literals."""
    in_quote = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "'":
            if in_quote and i + 1 < len(line) and line[i + 1] == "'":
                i += 2
                continue
            in_quote = not in_quote
        elif not in_quote and line[i : i + 2] == "//":
            return line[:i]
        i += 1
    return line


def _strip_cl_comments(text: str) -> str:
    """Strip /* ... */ CL comments, raising _RpgParseError if unterminated."""
    out: list[str] = []
    i = 0
    in_quote = False
    while i < len(text):
        ch = text[i]
        if ch == "'":
            if in_quote and i + 1 < len(text) and text[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_quote = not in_quote
            out.append(ch)
            i += 1
        elif not in_quote and text[i : i + 2] == "/*":
            end = text.find("*/", i + 2)
            if end == -1:
                raise _RpgParseError("Unterminated CL comment")
            # Preserve newlines so line numbers stay accurate.
            out.append("\n" * text[i : end + 2].count("\n"))
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _has_semicolon_outside_quotes(text: str) -> bool:
    in_quote = False
    i = 0
    while i < len(text):
        if text[i] == "'":
            if in_quote and i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            in_quote = not in_quote
        elif not in_quote and text[i] == ";":
            return True
        i += 1
    return False


def _extract_native_target(rest: str) -> str:
    """Extract the file/record name from a free-format native file operation."""
    cleaned = rest.strip().rstrip(";").strip()
    if not cleaned:
        return ""
    # Common forms: `chain key file;` or `read file;` or `update rec %fields(...);`
    tokens = [tok for tok in re.split(r"[\s(),]+", cleaned) if tok and not tok.startswith("%")]
    if not tokens:
        return ""
    # For keyed ops (`chain key file`, `setll key file`), the file name is the last bare identifier
    # before any `%fields(...)` / BIF; for `read`/`write`/`update`/`delete`, it is the first or last.
    for tok in reversed(tokens):
        if _IDENT_RE.fullmatch(tok) and not tok.startswith("'"):
            return tok.upper()
    return tokens[-1].strip("'").upper()


def _record_http_and_ifs_from_sql(sql_body: str, line: int, scope: _ScopeState) -> bool:
    """Detect QSYS2.HTTP_* calls inside embedded SQL. Returns True if any were recorded."""
    found = False
    for match in _HTTP_OP_RE.finditer(sql_body):
        fn_name = match.group(1).lower()
        args = match.group(2)
        op = "read" if fn_name.startswith("http_get") else "write"
        url_match = _URL_LITERAL_RE.search(args)
        detail = url_match.group(1) if url_match else f"qsys2.{fn_name}"
        scope.add_effect(
            SideEffect(
                kind="http_out",
                op=op,
                call=f"QSYS2.{fn_name.upper()}",
                line=line,
                detail=detail,
                verb=fn_name,
            )
        )
        found = True
    return found


_NON_EXEC_SQL_RE = re.compile(
    r"^\s*(?:declare\b|whenever\b|include\b|begin\s+declare\s+section\b|end\s+declare\s+section\b|set\s+option\b)",
    re.IGNORECASE,
)


def _record_sql_statement(sql_body: str, line: int, scope: _ScopeState) -> None:
    cleaned = sql_body.strip().rstrip(";").strip()
    if not cleaned:
        return
    http_found = _record_http_and_ifs_from_sql(cleaned, line, scope)
    effect = sql_effect(cleaned)
    if effect is not None:
        op, detail, verb = effect
        if not http_found or op != "read":
            scope.add_effect(
                SideEffect(
                    kind="db",
                    op=op,
                    call=f"EXEC SQL {verb}",
                    line=line,
                    detail=detail,
                    verb=verb.lower(),
                )
            )
    elif not http_found and not _NON_EXEC_SQL_RE.match(cleaned):
        verb = "execute immediate" if re.match(r"^\s*execute\s+immediate\b", cleaned, re.IGNORECASE) else "dynamic sql"
        head = cleaned.split(None, 1)[0].upper()
        scope.add_effect(
            SideEffect(
                kind="db",
                op="unknown",
                call=f"EXEC SQL {head}",
                line=line,
                verb=verb,
            )
        )


def _record_call_target(op: str, raw_target: str, line: int, scope: _ScopeState) -> None:
    target = raw_target.strip().rstrip(";").strip()
    quoted = _QUOTED_NAME_RE.match(target)
    if quoted:
        prog = quoted.group(1).strip()
        if "/" in prog:
            prog = prog.rsplit("/", 1)[-1]
        scope.add_call(prog, line)
        scope.add_effect(
            SideEffect(
                kind="process",
                op="write",
                call=f"{op.upper()} '{quoted.group(1)}'",
                line=line,
                detail=prog,
                verb=op.lower(),
            )
        )
    else:
        # Dynamic CALL target (variable/expression): never read_only.
        scope.add_effect(
            SideEffect(
                kind="process",
                op="write",
                call=f"{op.upper()} {target}",
                line=line,
                detail=target,
                verb="dynamic",
            )
        )


def _parse_fixed_cspec(line: str, line_no: int, scope: _ScopeState) -> str | None:
    """Parse one fixed-format C-spec line.

    Returns ``"handled"`` if handled, ``"begsr:<name>"`` / ``"endsr"`` for
    subroutine boundaries, or ``None`` if not a fixed-format spec line.
    """
    if len(line) < 6:
        return None
    form_type = line[5].lower()
    if form_type not in _FIXED_SPEC_TYPES:
        return None
    if len(line) >= 7 and line[6] == "*":
        return "handled"
    if form_type != "c":
        # H/F/D/I/O/P fixed-format specs: track display file if WORKSTN appears on F-spec.
        return "handled"

    # Classic fixed-format C-spec columns: Factor 1 at 12-25 (0-based 11:25),
    # opcode at 26-35 (0-based 25:35), Factor 2 at 36-49 (0-based 35:49).
    body = line[7:].strip() if len(line) > 7 else ""
    if not body:
        return "handled"
    tokens = body.split()
    factor1 = line[11:25].strip() if len(line) >= 25 else ""
    opcode_raw = ""
    factor2 = ""
    if len(line) >= 36:
        col_op = line[25:35].strip()
        if col_op:
            opcode_raw = col_op
            factor2 = line[35:49].strip() if len(line) > 35 else ""
    if not opcode_raw and tokens:
        if len(tokens) >= 2 and tokens[1].split("(")[0].lower() in _FIXED_SUPPORTED_OPS:
            factor1 = factor1 or tokens[0]
            opcode_raw = tokens[1]
            factor2 = tokens[2] if len(tokens) > 2 else ""
        else:
            opcode_raw = tokens[0]
            factor2 = tokens[1] if len(tokens) > 1 else ""

    opcode = opcode_raw.split("(")[0].strip().lower()
    if opcode not in _FIXED_SUPPORTED_OPS:
        raise _RpgParseError(f"Unsupported fixed-format opcode {opcode_raw!r} at line {line_no}")

    if opcode == "begsr":
        return f"begsr:{factor1 or factor2}"
    if opcode == "endsr":
        return "endsr"
    if opcode == "return":
        return "handled"
    if opcode == "exfmt":
        scope.has_exfmt = True
        return "handled"
    if opcode == "exsr":
        if factor2:
            scope.add_call(factor2.strip(), line_no)
        return "handled"
    if opcode in {"call", "callb"}:
        _record_call_target(opcode, factor2 or body, line_no, scope)
        return "handled"
    if opcode in _NATIVE_READ_OPS:
        scope.add_effect(
            SideEffect(
                kind="db",
                op="read",
                call=f"{opcode.upper()} {factor2}".strip(),
                line=line_no,
                detail=factor2.upper(),
                verb=opcode,
            )
        )
        return "handled"
    if opcode in _NATIVE_WRITE_OPS:
        scope.add_effect(
            SideEffect(
                kind="db",
                op="write",
                call=f"{opcode.upper()} {factor2}".strip(),
                line=line_no,
                detail=factor2.upper(),
                verb=opcode,
            )
        )
        return "handled"
    return "handled"


def _analyze_cl(source: SourceFile, text: str) -> FileResult:
    """Analyze an IBM i CL (*.clle) source file."""
    lines = text.splitlines()
    program_name = Path(source.rel).stem
    try:
        stripped = _strip_cl_comments(text)
    except _RpgParseError as exc:
        return FileResult(
            module=Module(path=source.rel, language="rpg", name=program_name, lines=len(lines), parse_error=str(exc)),
        )

    scope = _ScopeState(qualname=program_name, line=1, end_line=max(1, len(lines)))
    entry_points: list[EntryPoint] = []
    frameworks: set[str] = {"ibmi_cl"}
    saw_pgm = False
    saw_endpgm = False
    has_scheduler = False
    sched_line = 1

    # Join CL '+' continuation lines while keeping the starting line number.
    logical_lines: list[tuple[int, str]] = []
    buf: list[str] = []
    start_line = 1
    for idx, raw in enumerate(stripped.splitlines(), 1):
        part = raw.strip()
        if not part:
            if buf:
                logical_lines.append((start_line, " ".join(buf)))
                buf = []
            continue
        if not buf:
            start_line = idx
        if part.endswith("+"):
            buf.append(part[:-1].strip())
        else:
            buf.append(part)
            logical_lines.append((start_line, " ".join(buf)))
            buf = []
    if buf:
        logical_lines.append((start_line, " ".join(buf)))

    for line_no, stmt in logical_lines:
        pgm_match = _CL_PGM_RE.match(stmt)
        if pgm_match:
            saw_pgm = True
            scope.line = line_no
            parm_match = _CL_PARM_RE.search(pgm_match.group(1))
            if parm_match:
                for p in parm_match.group(1).split():
                    pname = p.lstrip("&").strip()
                    if pname:
                        scope.params.append(Param(name=pname))
            continue
        if _CL_ENDPGM_RE.match(stmt):
            saw_endpgm = True
            scope.end_line = line_no
            continue
        if _CL_SCHED_RE.search(stmt):
            has_scheduler = True
            sched_line = line_no
            frameworks.add("ibmi_scheduler")
        for call_match in _CL_CALL_RE.finditer(stmt):
            raw_pgm = call_match.group(1).strip()
            target = raw_pgm.strip("'")
            if "/" in target:
                target = target.rsplit("/", 1)[-1]
            if target.startswith("&"):
                scope.add_effect(
                    SideEffect(
                        kind="process",
                        op="write",
                        call=f"CALL PGM({raw_pgm})",
                        line=line_no,
                        detail=raw_pgm,
                        verb="dynamic",
                    )
                )
            else:
                scope.add_call(target, line_no)
                scope.add_effect(
                    SideEffect(
                        kind="process",
                        op="write",
                        call=f"CALL PGM({raw_pgm})",
                        line=line_no,
                        detail=target,
                        verb="call",
                    )
                )

    parse_error = "Missing ENDPGM for PGM block" if (saw_pgm and not saw_endpgm) else None
    fn = scope.to_function()
    handler = f"{source.rel}::{fn.qualname}"
    entry_points.append(
        EntryPoint(
            kind="cli_command",
            framework="ibmi_cl",
            handler=handler,
            file=source.rel,
            line=fn.line,
            name=program_name,
            params=fn.params,
        )
    )
    if has_scheduler:
        entry_points.append(
            EntryPoint(
                kind="scheduled_job",
                framework="ibmi_scheduler",
                handler=handler,
                file=source.rel,
                line=sched_line,
                name=f"{program_name}_job",
                params=fn.params,
            )
        )

    return FileResult(
        module=Module(
            path=source.rel,
            language="rpg",
            name=program_name,
            lines=len(lines),
            functions=[fn],
            parse_error=parse_error,
        ),
        entry_points=entry_points,
        frameworks=frameworks,
    )


class RpgAnalyzer:
    """Analyzer for IBM i RPG, RPGLE, SQLRPGLE, and CL source files."""

    languages = ("rpg",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        if Path(source.rel).suffix.lower() == ".clle":
            return _analyze_cl(source, text)
        return _analyze_rpg(source, text)


def _analyze_rpg(source: SourceFile, text: str) -> FileResult:
    lines = text.splitlines()
    program_name = Path(source.rel).stem
    main_scope = _ScopeState(qualname=program_name, line=1, end_line=max(1, len(lines)))
    scopes: list[_ScopeState] = []
    current_proc: _ScopeState | None = None
    current_subr: _ScopeState | None = None
    in_pi = False
    in_sql = False
    sql_fixed = False
    sql_start_line = 0
    sql_parts: list[str] = []
    parse_error: str | None = None
    frameworks: set[str] = {"ibmi_rpg"}

    def active_scope() -> _ScopeState:
        return current_subr or current_proc or main_scope

    try:
        for line_no, raw_line in enumerate(lines, 1):
            if in_sql:
                if sql_fixed:
                    if _END_EXEC_RE.search(raw_line):
                        before = _END_EXEC_RE.split(raw_line, maxsplit=1)[0]
                        before = re.sub(r"^\s*c\+", " ", before, flags=re.IGNORECASE)
                        sql_parts.append(before)
                        _record_sql_statement(" ".join(sql_parts), sql_start_line, active_scope())
                        in_sql = False
                        sql_parts = []
                    else:
                        part = re.sub(r"^\s*c\+", " ", raw_line, flags=re.IGNORECASE)
                        sql_parts.append(part)
                else:
                    cleaned = _strip_rpg_comment(raw_line)
                    sql_parts.append(cleaned)
                    if _has_semicolon_outside_quotes(cleaned):
                        _record_sql_statement(" ".join(sql_parts), sql_start_line, active_scope())
                        in_sql = False
                        sql_parts = []
                continue

            # Fixed-format RPG lines (skip **FREE marker)
            if not raw_line.lstrip().lower().startswith("**free"):
                stripped_check = raw_line.lstrip()
                if (
                    len(raw_line) >= 6
                    and raw_line[5].lower() in _FIXED_SPEC_TYPES
                    and raw_line[:5].isspace()
                    and not stripped_check.lower().startswith(("dcl-", "end-", "begsr", "endsr", "exec "))
                ):
                    if _EXEC_SQL_START_RE.match(raw_line):
                        in_sql = True
                        sql_fixed = True
                        sql_start_line = line_no
                        rest_sql = _EXEC_SQL_START_RE.match(raw_line).group(1)
                        if _END_EXEC_RE.search(rest_sql):
                            _record_sql_statement(_END_EXEC_RE.split(rest_sql, maxsplit=1)[0], line_no, active_scope())
                            in_sql = False
                        else:
                            sql_parts = [rest_sql]
                        continue
                    fixed_status = _parse_fixed_cspec(raw_line, line_no, active_scope())
                    if fixed_status is not None:
                        if fixed_status.startswith("begsr:"):
                            if current_subr is not None:
                                raise _RpgParseError(f"Nested begsr at line {line_no}")
                            sub_name = fixed_status.split(":", 1)[1]
                            current_subr = _ScopeState(qualname=sub_name, line=line_no, end_line=line_no)
                        elif fixed_status == "endsr":
                            if current_subr is None:
                                raise _RpgParseError(f"Unexpected endsr at line {line_no}")
                            current_subr.end_line = line_no
                            scopes.append(current_subr)
                            current_subr = None
                        continue

            line = _strip_rpg_comment(raw_line).strip()
            if not line or line.lower().startswith("**free") or line.lower().startswith("ctl-opt"):
                continue

            sql_start = _EXEC_SQL_START_RE.match(line)
            if sql_start:
                rest_sql = sql_start.group(1)
                if _END_EXEC_RE.search(rest_sql):
                    _record_sql_statement(_END_EXEC_RE.split(rest_sql, maxsplit=1)[0], line_no, active_scope())
                elif _has_semicolon_outside_quotes(rest_sql):
                    _record_sql_statement(rest_sql, line_no, active_scope())
                else:
                    in_sql = True
                    sql_fixed = "c/" in line.lower()
                    sql_start_line = line_no
                    sql_parts = [rest_sql]
                continue

            proc_match = _DCL_PROC_RE.match(line)
            if proc_match:
                if current_proc is not None:
                    raise _RpgParseError(f"Nested dcl-proc at line {line_no}")
                is_export = bool(re.search(r"\bexport\b", proc_match.group(2), re.IGNORECASE))
                current_proc = _ScopeState(
                    qualname=proc_match.group(1),
                    line=line_no,
                    end_line=line_no,
                    is_exported=is_export,
                    decorators=["export"] if is_export else [],
                )
                continue

            if _END_PROC_RE.match(line):
                if current_proc is None:
                    raise _RpgParseError(f"Unexpected end-proc at line {line_no}")
                current_proc.end_line = line_no
                scopes.append(current_proc)
                current_proc = None
                in_pi = False
                continue

            if _DCL_PI_RE.match(line):
                in_pi = True
                continue
            if _END_PI_RE.match(line):
                in_pi = False
                continue
            if in_pi:
                parm = _DCL_PARM_RE.match(line)
                if parm:
                    active_scope().params.append(Param(name=parm.group(1), type=parm.group(2).rstrip(";")))
                continue

            if _DCL_F_RE.match(line):
                if re.search(r"\bworkstn\b", line, re.IGNORECASE):
                    frameworks.add("ibmi_dspf")
                continue

            begsr_match = _BEGSR_RE.match(line)
            if begsr_match:
                if current_subr is not None:
                    raise _RpgParseError(f"Nested begsr at line {line_no}")
                current_subr = _ScopeState(qualname=begsr_match.group(1), line=line_no, end_line=line_no)
                continue

            if _ENDSR_RE.match(line):
                if current_subr is None:
                    raise _RpgParseError(f"Unexpected endsr at line {line_no}")
                current_subr.end_line = line_no
                scopes.append(current_subr)
                current_subr = None
                continue

            scope = active_scope()
            scope.end_line = line_no

            if _EXFMT_RE.match(line):
                scope.has_exfmt = True
                frameworks.add("ibmi_dspf")
                continue

            exsr_match = _EXSR_RE.match(line)
            if exsr_match:
                scope.add_call(exsr_match.group(1), line_no)
                continue

            native_match = _FREE_NATIVE_OP_RE.match(line)
            if native_match:
                op = native_match.group(1).lower()
                target = _extract_native_target(native_match.group(2))
                kind_op = "read" if op in _NATIVE_READ_OPS else "write"
                scope.add_effect(
                    SideEffect(
                        kind="db",
                        op=kind_op,
                        call=f"{op.upper()} {target}".strip(),
                        line=line_no,
                        detail=target,
                        verb=op,
                    )
                )
                continue

            free_call = _FREE_CALL_RE.match(line)
            if free_call:
                _record_call_target(free_call.group(1), free_call.group(2), line_no, scope)
                continue

            ifs_match = _IFS_WRITE_CALL_RE.search(line)
            if ifs_match:
                fn_low = ifs_match.group(1).lower()
                args = ifs_match.group(2).lower()
                if fn_low != "open" or any(flag in args for flag in _IFS_WRITE_FLAGS):
                    scope.add_effect(
                        SideEffect(
                            kind="file",
                            op="write",
                            call=f"{ifs_match.group(1)}(...)",
                            line=line_no,
                            verb="delete" if fn_low == "unlink" else "write",
                        )
                    )
                    continue

            callp_match = _CALLP_RE.match(line)
            if callp_match:
                callee = callp_match.group(1)
                if callee.lower() not in {"if", "else", "elseif", "dow", "dou", "for", "select", "when", "return"}:
                    scope.add_call(callee, line_no)

        if in_sql:
            raise _RpgParseError("Unterminated EXEC SQL block")
        if current_proc is not None:
            scopes.append(current_proc)
            raise _RpgParseError(f"Missing end-proc for {current_proc.qualname}")
        if current_subr is not None:
            scopes.append(current_subr)
            raise _RpgParseError(f"Missing endsr for {current_subr.qualname}")
    except _RpgParseError as exc:
        parse_error = str(exc)

    all_scopes: list[_ScopeState] = []
    if main_scope.calls or main_scope.side_effects or main_scope.has_exfmt or not scopes:
        all_scopes.append(main_scope)
    all_scopes.extend(scopes)

    functions = [s.to_function() for s in all_scopes]
    entry_points: list[EntryPoint] = []
    for s in all_scopes:
        handler = f"{source.rel}::{s.qualname}"
        if s.is_exported:
            entry_points.append(
                EntryPoint(
                    kind="stored_procedure",
                    framework="ibmi_rpg",
                    handler=handler,
                    file=source.rel,
                    line=s.line,
                    name=s.qualname,
                    params=s.params,
                )
            )
        elif s.has_exfmt or (s is main_scope and not any(sc.is_exported for sc in all_scopes)):
            entry_points.append(
                EntryPoint(
                    kind="cli_command",
                    framework="ibmi_dspf" if s.has_exfmt else "ibmi_rpg",
                    handler=handler,
                    file=source.rel,
                    line=s.line,
                    name=s.qualname,
                    params=s.params,
                )
            )

    return FileResult(
        module=Module(
            path=source.rel,
            language="rpg",
            name=program_name,
            lines=len(lines),
            functions=functions,
            parse_error=parse_error,
        ),
        entry_points=entry_points,
        frameworks=frameworks,
    )
