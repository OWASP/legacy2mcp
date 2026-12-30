"""
Fortran analyzer for `legacy2mcp analyze`, built on tree-sitter. Nothing from
the scanned repo is compiled or run.

Per file it extracts `program` units, modules, external procedures, module
procedures and interface prototypes, their parameters and calls. Entry points
are `program` units and public module procedures, recorded as `cli_command`
batch entry points.

Side effects are file I/O through `open`/`read`/`write`/`close` on units and
literal paths, shell commands launched with `call system` or
`call execute_command_line` (mail and curl/wget commands become `email` and
`http_out`, other commands use the shared `process` kind), and embedded
`EXEC SQL ... END-EXEC` blocks classified with the shared SQL helper.
`print` and writes to stdout units are ignored.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_fortran
except ImportError:  # pragma: no cover - exercised only without the extra installed
    tree_sitter = None
    tree_sitter_fortran = None

_SHELL_CALLS = {"system", "execute_command_line"}
_MAIL_COMMANDS = {"sendmail", "mail", "mailx", "mutt"}
_HTTP_COMMANDS = {"curl", "wget"}
_STDOUT_UNITS = {"*", "0", "6", "output_unit", "error_unit"}
_STDIN_UNITS = {"*", "5", "input_unit"}
_WRITE_STATUS = {"replace", "new", "scratch"}
_WRITE_ACTION = {"write", "readwrite"}
_READ_ACTION = {"read"}
_FIXED_FORM_SUFFIXES = (".f", ".for")

_EXEC_SQL_BLOCK_RE = re.compile(r"EXEC\s+SQL\b(?P<body>.*?)\bEND-EXEC\b", re.IGNORECASE | re.DOTALL)
_EXEC_SQL_LINE_RE = re.compile(r"EXEC\s+SQL\b(?P<body>[^\r\n]*)", re.IGNORECASE)
_NUMBER_RE = re.compile(r"^\d+(?:_\w+)?$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_]\w*")
_DATA_WRITE_FLAGS = {
    "-d", "--data", "--data-binary", "--data-raw", "--data-urlencode",
    "-F", "--form", "-T", "--upload-file", "--json",
}
_DATA_WRITE_PREFIXES = (
    "--data=", "--data-binary=", "--data-raw=", "--data-urlencode=",
    "--form=", "--upload-file=", "--json=",
)
_SHELL_SEPARATORS = {";", "&&", "||", "|", "&"}
_WRAPPERS = {"sudo", "env", "nohup", "time", "command"}


@dataclass
class _SqlSpan:
    start: int
    end: int
    line: int
    sql: str


def _build_language():
    if tree_sitter is None or tree_sitter_fortran is None:
        return None
    try:
        return tree_sitter.Language(tree_sitter_fortran.language())
    except Exception:  # noqa: BLE001 - a broken grammar must not stop analyze
        return None


def available() -> bool:
    return _build_language() is not None


# -- small tree helpers -----------------------------------------------------


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _line(node) -> int:
    return node.start_point[0] + 1


def _end_line(node) -> int:
    return node.end_point[0] + 1


def _walk(node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.named_children))


def _first_named(node, type_name: str):
    if node is None:
        return None
    for child in node.named_children:
        if child.type == type_name:
            return child
    return None


def _unit_name(node, statement_type: str) -> str:
    statement = _first_named(node, statement_type)
    if statement is None:
        return ""
    name = statement.child_by_field_name("name") or _first_named(statement, "name")
    return _text(name).strip()


def _string_value(node) -> str | None:
    if node is None or node.type != "string_literal":
        return None
    raw = _text(node).strip()
    quote_at = next((i for i, char in enumerate(raw) if char in {"'", '"'}), -1)
    if quote_at < 0:
        return None
    quote = raw[quote_at]
    if len(raw) <= quote_at + 1 or not raw.endswith(quote):
        return None
    return raw[quote_at + 1 : -1].replace(quote + quote, quote)


def _keyword_name(node) -> str:
    name = node.child_by_field_name("name") or _first_named(node, "identifier")
    return _text(name).strip().lower()


def _keyword_args(node) -> dict[str, object]:
    args: dict[str, object] = {}
    for child in node.named_children:
        if child.type == "keyword_argument":
            args[_keyword_name(child)] = child.child_by_field_name("value")
    return args


def _number_literal(node) -> str | None:
    if node is None or node.type != "number_literal":
        return None
    raw = _text(node).strip()
    match = _NUMBER_RE.match(raw)
    return raw.split("_", 1)[0] if match else None


def _unit_expression(node) -> str:
    for child in node.named_children:
        if child.type == "unit_identifier":
            if child.named_children:
                return _text(child.named_children[0]).strip()
            return _text(child).strip()
        if child.type == "keyword_argument" and _keyword_name(child) == "unit":
            value = child.child_by_field_name("value")
            return _text(value).strip() if value is not None else ""
    return ""


def _unit_key(expression: str, constants: dict[str, str], newunit_vars: set[str]) -> str:
    expression = expression.strip()
    if _NUMBER_RE.match(expression):
        return expression.split("_", 1)[0].lower()
    key = expression.lower()
    if key in newunit_vars:
        return key
    if key in constants:
        return constants[key]
    return key


def _call_name(call) -> str:
    if call.type == "subroutine_call":
        node = call.child_by_field_name("subroutine")
    else:
        node = next((child for child in call.named_children if child.type != "argument_list"), None)
    return "".join(_text(node).split())


def _call_arguments(call) -> list:
    args = call.child_by_field_name("arguments") or _first_named(call, "argument_list")
    return list(args.named_children) if args is not None else []


def _procedure_name(node, fallback: str) -> str:
    if node.type == "program":
        name = _unit_name(node, "program_statement")
    elif node.type == "subroutine":
        name = _unit_name(node, "subroutine_statement")
    elif node.type == "function":
        name = _unit_name(node, "function_statement")
    else:
        name = ""
    return name or fallback


def _direct_internal_procedures(node) -> list:
    procedures = []
    for child in node.named_children:
        if child.type != "internal_procedures":
            continue
        procedures.extend(
            item for item in child.named_children if item.type in {"subroutine", "function"}
        )
    return procedures


def _interface_procedures(node) -> list:
    procedures = []
    for child in node.named_children:
        if child.type != "interface":
            continue
        procedures.extend(
            item for item in child.named_children if item.type in {"subroutine", "function"}
        )
    return procedures


def _parameter_names(node) -> list[str]:
    if node.type not in {"subroutine", "function"}:
        return []
    statement_type = "function_statement" if node.type == "function" else "subroutine_statement"
    statement = _first_named(node, statement_type)
    if statement is None:
        return []
    parameters = statement.child_by_field_name("parameters") or _first_named(statement, "parameters")
    if parameters is None:
        return []
    return [
        _text(child).strip()
        for child in parameters.named_children
        if child.type == "identifier" and _text(child).strip()
    ]


def _declarator_name(declarator) -> str:
    if declarator.type == "init_declarator":
        left = declarator.child_by_field_name("left")
        return _text(left).strip()
    match = _IDENTIFIER_RE.match(_text(declarator).strip())
    return match.group(0) if match else ""


def _declaration_info(node) -> tuple[dict[str, str | None], set[str], dict[str, str]]:
    """Types by declared name, optional parameter names, and simple integer constants."""
    types: dict[str, str | None] = {}
    optional: set[str] = set()
    constants: dict[str, str] = {}
    for child in node.named_children:
        if child.type != "variable_declaration":
            continue
        type_node = child.child_by_field_name("type")
        if type_node is None:
            type_node = next(
                (
                    item
                    for item in child.named_children
                    if item.type not in {"type_qualifier", "identifier", "init_declarator"}
                    and child.field_name_for_child(list(child.children).index(item))
                    not in {"attribute", "declarator"}
                ),
                None,
            )
        type_text = _text(type_node).strip() or None
        attributes = {
            _text(item).strip().lower()
            for item in child.named_children
            if item.type == "type_qualifier"
        }
        for index, item in enumerate(child.children):
            if child.field_name_for_child(index) != "declarator":
                continue
            name = _declarator_name(item)
            if not name:
                continue
            key = name.lower()
            types[key] = type_text
            if any(attr == "optional" or attr.startswith("optional") for attr in attributes):
                optional.add(key)
            if item.type == "init_declarator":
                value = _number_literal(item.child_by_field_name("right"))
                if value is not None:
                    constants[key] = value
    return types, optional, constants


# -- embedded SQL -----------------------------------------------------------


def _in_comment_or_quote(text: str, index: int, fixed_form: bool) -> bool:
    """True when `index` sits in a comment or inside a quoted string."""
    line_start = text.rfind("\n", 0, index) + 1
    prefix = text[line_start:index]
    if fixed_form and prefix[:1] in {"c", "C", "*"}:
        return True
    quote = ""
    i = 0
    while i < len(prefix):
        char = prefix[i]
        if quote:
            if char == quote:
                if i + 1 < len(prefix) and prefix[i + 1] == quote:
                    i += 1
                else:
                    quote = ""
        elif char in {"'", '"'}:
            quote = char
        elif char == "!":
            return True
        i += 1
    return bool(quote)


def _find_sql_spans(text: str, *, fixed_form: bool = False) -> list[_SqlSpan]:
    spans: list[_SqlSpan] = []
    for match in _EXEC_SQL_BLOCK_RE.finditer(text):
        if _in_comment_or_quote(text, match.start(), fixed_form):
            continue
        spans.append(
            _SqlSpan(
                start=match.start(),
                end=match.end(),
                line=text.count("\n", 0, match.start()) + 1,
                sql=match.group("body"),
            )
        )
    covered = [(span.start, span.end) for span in spans]
    for match in _EXEC_SQL_LINE_RE.finditer(text):
        if any(start <= match.start() < end for start, end in covered):
            continue
        if _in_comment_or_quote(text, match.start(), fixed_form):
            continue
        spans.append(
            _SqlSpan(
                start=match.start(),
                end=match.end(),
                line=text.count("\n", 0, match.start()) + 1,
                sql=match.group("body"),
            )
        )
    spans.sort(key=lambda span: span.start)
    return spans


def _mask_spans(text: str, spans: list[_SqlSpan]) -> str:
    chars = list(text)
    for span in spans:
        for index in range(span.start, min(span.end, len(chars))):
            if chars[index] not in {"\r", "\n"}:
                chars[index] = " "
    return "".join(chars)


def _mask_fixed_form_comments(text: str) -> str:
    lines = text.splitlines(keepends=True)
    masked = []
    for line in lines:
        body = line.rstrip("\r\n")
        ending = line[len(body) :]
        masked.append(" " * len(body) + ending if body[:1] in {"c", "C", "*"} else line)
    return "".join(masked)


# -- shell commands ---------------------------------------------------------


def _shell_segments(command: str) -> list[list[str]]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in _SHELL_SEPARATORS or set(token) <= {"&", "|", ";"}:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _segment_command(segment: list[str]) -> tuple[str, list[str]]:
    for index, token in enumerate(segment):
        base = token.rsplit("/", 1)[-1].lower()
        if base in _WRAPPERS:
            continue
        if base.startswith("-") or ("=" in base and not base.startswith("http")):
            continue
        return base, segment[index + 1 :]
    return "", []


def _shell_method(command: str, args: list[str]) -> tuple[str, str | None, bool]:
    """(HTTP method, URL, uploads data) for a curl/wget command segment."""
    method = ""
    upload = False
    upload_method = ""
    force_get = False
    url = None
    is_wget = command == "wget"
    for index, token in enumerate(args):
        if token.startswith(("http://", "https://")) and url is None:
            url = token
        if token in {"-X", "--request"} and index + 1 < len(args):
            method = args[index + 1].upper()
        elif token.startswith("-X") and len(token) > 2:
            method = token[2:].upper()
        elif token.startswith("--request="):
            method = token.split("=", 1)[1].upper()
        elif token in {"-I", "--head"}:
            method = method or "HEAD"
        elif token in {"-G", "--get"}:
            force_get = True
        if not is_wget:
            if token in {"-T", "--upload-file"} or token.startswith(("--upload-file=", "-T")):
                upload = True
                upload_method = upload_method or "PUT"
            elif token in _DATA_WRITE_FLAGS or token.startswith(_DATA_WRITE_PREFIXES):
                upload = True
                upload_method = upload_method or "POST"
            elif token.startswith(("-d", "-F")) and len(token) > 2:
                upload = True
                upload_method = upload_method or "POST"
        elif token.startswith(("--post-data", "--post-file", "--body-data", "--body-file")):
            upload = True
            upload_method = upload_method or "POST"
    if force_get:
        return "GET", url, upload
    if not method:
        method = upload_method or "GET"
    return method, url, upload


def _shell_effect(call: str, line: int, argument) -> SideEffect | None:
    if argument is None:
        return None
    literal = _string_value(argument)
    if literal is None:
        command = " ".join(_text(argument).split())
        return SideEffect(
            kind="process", op="write", call=call, line=line, detail=command, verb="dynamic"
        )
    command = literal.strip()
    segments = _shell_segments(command)
    commands = [_segment_command(segment) for segment in segments]
    for name, args in commands:
        if name in _MAIL_COMMANDS:
            return SideEffect(
                kind="email", op="write", call=call, line=line, detail=command, verb="send"
            )
    for name, args in commands:
        if name in _HTTP_COMMANDS:
            method, url, _upload = _shell_method(name, args)
            op = "read" if method in {"GET", "HEAD", "OPTIONS"} else "write"
            detail = url or command
            return SideEffect(kind="http_out", op=op, call=call, line=line, detail=detail, verb=method)
    return SideEffect(kind="process", op="write", call=call, line=line, detail=command, verb="execute")


# -- file I/O ---------------------------------------------------------------


def _open_op(status: str, action: str, position: str) -> str:
    if status in _WRITE_STATUS or action in _WRITE_ACTION or position == "append":
        return "write"
    if status == "old" or action in _READ_ACTION:
        return "read"
    return "write"


class FortranAnalyzer:
    languages = ("fortran",)

    def __init__(self) -> None:
        language = _build_language()
        if language is None:
            raise RuntimeError("tree-sitter-fortran is not installed")
        self._parser = tree_sitter.Parser(language)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        file_stem = source.rel.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        module = Module(
            path=source.rel,
            language="fortran",
            name=file_stem,
            lines=len(text.splitlines()),
        )
        result = FileResult(module=module, frameworks={"fortran"})
        fixed_form = source.rel.lower().endswith(_FIXED_FORM_SUFFIXES)
        sql_spans = _find_sql_spans(text, fixed_form=fixed_form)
        parse_text = _mask_spans(text, sql_spans)
        if fixed_form:
            parse_text = _mask_fixed_form_comments(parse_text)
        tree = self._parser.parse(parse_text.encode("utf-8", errors="replace"))
        root = tree.root_node
        if root.has_error:
            module.parse_error = "tree-sitter reported syntax errors; parsed partially"

        top_level = list(root.named_children)
        first_module = next(
            (
                _unit_name(node, "module_statement")
                for node in top_level
                if node.type == "module" and _unit_name(node, "module_statement")
            ),
            "",
        )
        if first_module:
            module.name = first_module
        module.imports.update(self._imports(root))

        ranges: list[tuple[int, int, Function]] = []

        def add_procedure(node, prefix: str = "") -> Function | None:
            name = _procedure_name(node, file_stem)
            if not name:
                return None
            qualname = f"{prefix}.{name}" if prefix else name
            function = self._function(node, qualname)
            module.functions.append(function)
            ranges.append((function.line, function.end_line, function))
            if node.type in {"subroutine", "function"}:
                for nested in _direct_internal_procedures(node):
                    add_procedure(nested, qualname)
            return function

        for unit in top_level:
            if unit.type == "module":
                module_name = _unit_name(unit, "module_statement") or module.name
                default_public, explicit_visibility = self._visibility(unit)
                for procedure in _direct_internal_procedures(unit):
                    procedure_name = _procedure_name(procedure, "")
                    function = add_procedure(procedure, module_name)
                    if function is None or not procedure_name:
                        continue
                    is_public = explicit_visibility.get(
                        procedure_name.lower(), default_public
                    )
                    if not is_public:
                        continue
                    module.exports[procedure_name] = function.qualname
                    result.entry_points.append(
                        EntryPoint(
                            kind="cli_command",
                            framework="fortran",
                            handler=f"{source.rel}::{function.qualname}",
                            file=source.rel,
                            line=function.line,
                            name=function.qualname,
                            params=list(function.params),
                        )
                    )
                for prototype in _interface_procedures(unit):
                    add_procedure(prototype)
            elif unit.type == "program":
                program_name = _procedure_name(unit, file_stem)
                function = add_procedure(unit)
                if function is not None:
                    result.entry_points.append(
                        EntryPoint(
                            kind="cli_command",
                            framework="fortran",
                            handler=f"{source.rel}::{function.qualname}",
                            file=source.rel,
                            line=function.line,
                            name=function.qualname,
                            params=list(function.params),
                        )
                    )
                for nested in _direct_internal_procedures(unit):
                    add_procedure(nested, program_name)
                for prototype in _interface_procedures(unit):
                    add_procedure(prototype)
            elif unit.type in {"subroutine", "function"}:
                add_procedure(unit)
            elif unit.type == "interface":
                for prototype in (
                    item for item in unit.named_children if item.type in {"subroutine", "function"}
                ):
                    add_procedure(prototype)

        for span in sql_spans:
            effect = self._sql_effect(span)
            target = self._innermost_function(ranges, span.line)
            if effect is not None and target is not None:
                target.side_effects.append(effect)
        for function in module.functions:
            function.side_effects.sort(key=lambda effect: effect.line)
        module.functions.sort(key=lambda function: function.line)

        return result

    def _imports(self, root) -> dict[str, str]:
        imports: dict[str, str] = {}
        for node in _walk(root):
            if node.type != "use_statement":
                continue
            module_node = _first_named(node, "module_name")
            module_name = _text(module_node).strip()
            if not module_name:
                continue
            included = _first_named(node, "included_items")
            if included is None:
                imports[module_name] = module_name
                continue
            for item in included.named_children:
                if item.type == "use_alias":
                    local_node = _first_named(item, "local_name")
                    originals = [
                        child for child in item.named_children if child.type == "identifier"
                    ]
                    local = _text(local_node).strip()
                    original = _text(originals[-1]).strip() if originals else ""
                    if local and original:
                        imports[local] = f"{module_name}.{original}"
                elif item.type == "identifier":
                    local = _text(item).strip()
                    if local:
                        imports[local] = f"{module_name}.{local}"
        return imports

    def _visibility(self, module_node) -> tuple[bool, dict[str, bool]]:
        """Default accessibility and per-name overrides in a module."""
        default_public = True
        explicit: dict[str, bool] = {}
        for child in module_node.named_children:
            if child.type not in {"private_statement", "public_statement"}:
                continue
            is_public = child.type == "public_statement"
            names = [
                _text(item).strip().lower()
                for item in child.named_children
                if item.type == "identifier" and _text(item).strip()
            ]
            if not names:
                default_public = is_public
                continue
            for name in names:
                explicit[name] = is_public
        return default_public, explicit

    def _function(self, node, qualname: str) -> Function:
        types, optional, constants = _declaration_info(node)
        params = [
            Param(
                name=name,
                type=types.get(name.lower()),
                required=name.lower() not in optional,
            )
            for name in _parameter_names(node)
        ]
        function = Function(
            qualname=qualname,
            line=_line(node),
            end_line=_end_line(node),
            params=params,
        )
        newunit_vars: set[str] = set()
        open_units: dict[str, str] = {}
        call_sites: dict[str, int] = {}
        stack = [child for child in reversed(node.named_children)]
        while stack:
            current = stack.pop()
            if current.type in {"internal_procedures", "interface"}:
                continue
            line = _line(current)
            if current.type == "assignment_statement":
                left = current.child_by_field_name("left")
                right = current.child_by_field_name("right")
                value = _number_literal(right)
                if left is not None and left.type == "identifier" and value is not None:
                    constants[_text(left).strip().lower()] = value
            elif current.type == "open_statement":
                self._open(current, line, constants, newunit_vars, open_units, function)
            elif current.type in {"read_statement", "write_statement"}:
                self._io(current, line, constants, newunit_vars, open_units, function)
            elif current.type == "close_statement":
                self._close(current, line, constants, newunit_vars, open_units, function)
            elif current.type in {"subroutine_call", "call_expression"}:
                name = _call_name(current)
                if name:
                    call_sites.setdefault(name, line)
                    if name.lower() in _SHELL_CALLS:
                        arguments = _call_arguments(current)
                        effect = _shell_effect(
                            name, line, arguments[0] if arguments else None
                        )
                        if effect is not None:
                            function.side_effects.append(effect)
            stack.extend(reversed(current.named_children))
        function.calls = sorted(call_sites)
        function.call_sites = call_sites
        return function

    def _open(
        self,
        statement,
        line: int,
        constants: dict[str, str],
        newunit_vars: set[str],
        open_units: dict[str, str],
        function: Function,
    ) -> None:
        args = _keyword_args(statement)
        newunit_node = args.get("newunit")
        unit_expression = _unit_expression(statement)
        if newunit_node is not None:
            unit_expression = _text(newunit_node).strip()
            if unit_expression:
                key = unit_expression.lower()
                newunit_vars.add(key)
                constants.pop(key, None)
        unit_key = _unit_key(unit_expression, constants, newunit_vars)
        path = _string_value(args.get("file"))
        if path is None:
            path = ""
        if unit_key:
            open_units[unit_key] = path
        status_node = args.get("status")
        action_node = args.get("action")
        position_node = args.get("position")
        status = (_string_value(status_node) or "").lower()
        action = (_string_value(action_node) or "").lower()
        position = (_string_value(position_node) or "").lower()
        op = _open_op(status, action, position)
        function.side_effects.append(
            SideEffect(kind="file", op=op, call="open", line=line, detail=path, verb="open")
        )

    def _io(
        self,
        statement,
        line: int,
        constants: dict[str, str],
        newunit_vars: set[str],
        open_units: dict[str, str],
        function: Function,
    ) -> None:
        expression = _unit_expression(statement)
        unit_key = _unit_key(expression, constants, newunit_vars)
        if statement.type == "write_statement":
            if expression == "*" or unit_key.lower() in _STDOUT_UNITS:
                return
            target = open_units.get(unit_key, "")
            function.side_effects.append(
                SideEffect(kind="file", op="write", call="write", line=line, detail=target, verb="write")
            )
            return
        if expression == "*" or unit_key.lower() in _STDIN_UNITS:
            return
        target = open_units.get(unit_key, "")
        function.side_effects.append(
            SideEffect(kind="file", op="read", call="read", line=line, detail=target, verb="read")
        )

    def _close(
        self,
        statement,
        line: int,
        constants: dict[str, str],
        newunit_vars: set[str],
        open_units: dict[str, str],
        function: Function,
    ) -> None:
        args = _keyword_args(statement)
        status = (_string_value(args.get("status")) or "").lower()
        if status != "delete":
            return
        unit_key = _unit_key(
            _unit_expression(statement), constants, newunit_vars
        )
        target = open_units.get(unit_key, "")
        open_units.pop(unit_key, None)
        function.side_effects.append(
            SideEffect(kind="file", op="write", call="close", line=line, detail=target, verb="delete")
        )

    @staticmethod
    def _sql_effect(span: _SqlSpan) -> SideEffect | None:
        if re.search(r"\bxp_cmdshell\b", span.sql, re.IGNORECASE):
            return SideEffect(
                kind="process",
                op="write",
                call="EXEC SQL",
                line=span.line,
                detail=" ".join(span.sql.split())[:120],
                verb="xp_cmdshell",
            )
        classified = sql_effect(span.sql)
        if classified is None:
            return SideEffect(
                kind="db", op="unknown", call="EXEC SQL", line=span.line, detail="", verb="EXEC SQL"
            )
        op, detail, verb = classified
        return SideEffect(kind="db", op=op, call="EXEC SQL", line=span.line, detail=detail, verb=verb)

    @staticmethod
    def _innermost_function(
        ranges: list[tuple[int, int, Function]], line: int
    ) -> Function | None:
        covering = [
            (end - start, start, function)
            for start, end, function in ranges
            if start <= line <= end
        ]
        if not covering:
            return None
        _span, _start, function = min(covering, key=lambda item: (item[0], -item[1]))
        return function
