"""
C++ analyzer for `legacy2mcp analyze`, built on tree-sitter. Nothing from
the scanned repo is compiled, loaded or run.

Per file it extracts namespaces, classes and their bases, free functions and
methods, params and doc comments, each function's calls and side effects (db,
outbound HTTP, file, auth, process) and HTTP entry points:

- Crow: `CROW_ROUTE(app, "/x")`, with optional `.methods("POST"_method, ...)`
  and a lambda or named handler. GET is the default when `.methods` is absent.
- Drogon: `ADD_METHOD_TO`/`METHOD_ADD` inside `METHOD_LIST_BEGIN..END`, and
  `PATH_ADD` inside `PATH_LIST_BEGIN..END` on an `HttpSimpleController`.
  The routing macros are rewritten to ordinary C++ in a reservation of the
  same line count so the parser sees clean call expressions for them.
- Pistache: `router->get/post/put/patch/del/...`, `Routes::Get(...)` and
  `router->addRoute(Http::Method::..., ...)`.
- cpprestsdk: `http_listener` variables and `.support(methods::..., handler)`
  calls, with the listener URI read from its declaration in the same file.
- Boost.Beast: best-effort handlers taking a `beast::http::request`; routes
  come from literal `target()` comparisons and `method()`/`verb` comparisons.

Inline handler lambdas become synthetic functions (like the JS analyzer)
holding that route's own body. Writer effects are classified conservatively:
SQL that can't be read as a literal statement stays `db`/`unknown`; libcurl
and cpprest outbound calls are reads for GET/HEAD/OPTIONS and writes or
unknown otherwise; `system`/`popen`/SQL `xp_cmdshell` are the shared
`process` kind, low-risk for a literal command and high-risk when the command
is dynamic or dangerous.

A file the parser cannot read cleanly is flagged with `parse_error` and
still contributes whatever it could parse.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import (
    Class,
    EntryPoint,
    Function,
    MethodBranch,
    Module,
    Param,
    SideEffect,
)
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_cpp
except ImportError:  # pragma: no cover - exercised only without the extra installed
    tree_sitter = None

HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
_DROGON_METHODS = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
    "head": "HEAD",
    "options": "OPTIONS",
}
_PISTACHE_VERBS = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "del": "DELETE",
    "delete": "DELETE",
    "head": "HEAD",
    "options": "OPTIONS",
}
_PISTACHE_ROUTES = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
    "head": "HEAD",
    "options": "OPTIONS",
}
_CURL_METHOD_OPTIONS = {
    "CURLOPT_POST": "POST",
    "CURLOPT_POSTFIELDS": "POST",
    "CURLOPT_HTTPGET": "GET",
    "CURLOPT_NOBODY": "HEAD",
    "CURLOPT_UPLOAD": "PUT",
    "CURLOPT_PUT": "PUT",
}
_PROCESS_FUNCS = {
    "system",
    "_wsystem",
    "popen",
    "_popen",
    "_wpopen",
    "ShellExecute",
    "ShellExecuteA",
    "ShellExecuteW",
    "ShellExecuteEx",
    "ShellExecuteExA",
    "ShellExecuteExW",
    "WinExec",
    "CreateProcess",
    "CreateProcessA",
    "CreateProcessW",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "execl",
    "execle",
    "execlp",
    "posix_spawn",
    "posix_spawnp",
}
_DB_EXEC_FUNCS = {
    "SQLExecDirect": 1,
    "SQLExecDirectA": 1,
    "SQLExecDirectW": 1,
    "SQLPrepare": 1,
    "SQLPrepareA": 1,
    "SQLPrepareW": 1,
    "PQexec": 1,
    "PQexecParams": 1,
    "PQsendQuery": 1,
    "PQprepare": 2,
    "mysql_query": 1,
    "mysql_real_query": 1,
    "sqlite3_exec": 1,
    "sqlite3_prepare_v2": 1,
    "sqlite3_prepare": 1,
}
_PQXX_METHODS = {
    "exec",
    "exec0",
    "exec1",
    "exec2",
    "exec_params",
    "exec_params0",
    "exec_params1",
    "exec_params2",
    "exec_prepared",
    "exec_prepared0",
    "exec_prepared1",
    "exec_prepared2",
    "query",
    "query0",
    "query1",
    "prepare",
}
_STRING_WRAPPERS = {"U", "_T", "QStringLiteral", "QString", "string", "wstring", "string_view", "to_string"}
_CAST_CALLS = {"reinterpret_cast", "static_cast", "const_cast", "dynamic_cast"}
_AUTH_WRITE_NAMES = {
    "login",
    "logout",
    "signin",
    "sign_in",
    "sign_in_user",
    "issue_token",
    "generate_token",
    "create_token",
    "create_session",
    "set_password",
    "change_password",
    "reset_password",
    "revoke_token",
    "refresh_token",
}
_AUTH_READ_NAMES = {
    "authenticate",
    "authorize",
    "verify_token",
    "verify_jwt",
    "validate_token",
    "check_token",
    "decode_token",
    "decode_jwt",
    "verify_signature",
    "require_auth",
    "require_login",
    "check_auth",
    "is_authenticated",
    "get_current_user",
    "current_user",
}
_AUTH_READ_RE = re.compile(r"^(?:verify|check|validate|require)[A-Z_]*(?:token|jwt|auth|session|signature|api_?key)", re.I)
_PROCESS_XP_CMDSHELL_RE = re.compile(r"\bxp_cmdshell\b", re.I)
_SQL_START_RE = re.compile(
    r"\s*(?:SELECT|WITH|SHOW|EXPLAIN|INSERT|UPDATE|DELETE|MERGE|DROP|TRUNCATE|ALTER|CREATE|REPLACE|UPSERT|EXEC)\b",
    re.I,
)
_METHOD_EXPR_RE = re.compile(r"(?:\.|->)\s*(?:method\s*\(\)|getMethod\s*\(\)|method\b)")
_TARGET_EXPR_RE = re.compile(r"(?:\.|->)\s*target\s*\(\)|(?<![\w.])target\b")
_LAMBDA_ROUTE_MARKER = "__l2m_drogon_routes__"
_DROGON_MACRO_RE = re.compile(
    r"(?m)^([ \t]*)(METHOD_LIST_BEGIN|METHOD_LIST_END|PATH_LIST_BEGIN|PATH_LIST_END)[ \t]*\r?$"
)
_CROW_PARAM_RE = re.compile(r"<[^<>:]+:([A-Za-z_]\w*)>")
_PISTACHE_PARAM_RE = re.compile(r"(?<=/):([A-Za-z_]\w*)")
_PATH_BRACE_RE = re.compile(r"\{(\w+)\}")


@dataclass
class _FuncInfo:
    qualname: str
    line: int
    end_line: int
    params: list[Param]
    body: object | None
    node: object
    ns: str
    class_qual: str | None
    doc: str
    is_definition: bool
    synthetic: bool = False
    raw_ref: str = ""


@dataclass
class _ClassInfo:
    qualname: str
    name: str
    line: int
    bases: list[str]
    methods: list[str] = field(default_factory=list)
    doc: str = ""


@dataclass
class _RouteSpec:
    framework: str
    handler_qual: str | None
    handler_key: str | None
    handler_node: object | None
    raw_ref: str
    line: int
    method: str
    path: str
    middleware: list[str] = field(default_factory=list)


def available() -> bool:
    return tree_sitter is not None and tree_sitter_cpp is not None


def _text(node) -> str:
    if node is None:
        return ""
    return node.text.decode("utf-8", "replace")


def _line(node) -> int:
    return node.start_point[0] + 1 if node is not None else 0


def _end_line(node) -> int:
    return node.end_point[0] + 1 if node is not None else 0


def _walk(node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.named_children))


def _args(call) -> list:
    if call is None or call.type != "call_expression":
        return []
    arg_node = call.child_by_field_name("arguments")
    if arg_node is None:
        return []
    return list(arg_node.named_children)


def _normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _unescape_cpp(raw: str) -> str:
    out: list[str] = []
    i = 0
    simple = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "\\": "\\",
        '"': '"',
        "'": "'",
        "0": "\0",
        "a": "\a",
        "b": "\b",
        "f": "\f",
        "v": "\v",
        "?": "?",
    }
    while i < len(raw):
        ch = raw[i]
        if ch != "\\" or i + 1 >= len(raw):
            out.append(ch)
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in simple:
            out.append(simple[nxt])
            i += 2
            continue
        if nxt == "x":
            j = i + 2
            while j < len(raw) and raw[j] in "0123456789abcdefABCDEF":
                j += 1
            if j > i + 2:
                try:
                    out.append(chr(int(raw[i + 2 : j], 16) & 0xFF))
                except ValueError:
                    pass
                i = j
                continue
        if nxt in "uU":
            width = 4 if nxt == "u" else 8
            digits = raw[i + 2 : i + 2 + width]
            if len(digits) == width and all(c in "0123456789abcdefABCDEF" for c in digits):
                try:
                    out.append(chr(int(digits, 16)))
                except ValueError:
                    pass
                i += 2 + width
                continue
        if nxt in "01234567":
            j = i + 1
            while j < len(raw) and j < i + 4 and raw[j] in "01234567":
                j += 1
            try:
                out.append(chr(int(raw[i + 1 : j], 8) & 0xFF))
            except ValueError:
                pass
            i = j
            continue
        out.append(nxt)
        i += 2
    return "".join(out)


def _literal_string(node) -> str | None:
    if node is None:
        return None
    kind = node.type
    if kind in ("string_literal", "char_literal"):
        raw = _text(node)
        quote = raw.find('"')
        if quote < 0:
            quote = raw.find("'")
        if quote < 0:
            return None
        end_quote = '"' if raw[quote] == '"' else "'"
        body = raw[quote + 1 :]
        if body.endswith(end_quote):
            body = body[:-1]
        return _unescape_cpp(body)
    if kind == "raw_string_literal":
        raw = _text(node)
        match = re.match(r'^[A-Za-z0-9_]*R"([^()\s]*)\((.*)\)\1"$', raw, re.S)
        if match:
            return match.group(2)
        quote = raw.find('"')
        if quote >= 0 and raw.endswith('"'):
            inner = raw[quote + 1 : -1]
            paren = inner.find("(")
            if paren >= 0:
                delim = inner[:paren]
                suffix = ")" + delim
                return inner[paren + 1 : -len(suffix)] if inner.endswith(suffix) else inner[paren + 1 :]
        return None
    if kind == "concatenated_string":
        parts = []
        for child in node.named_children:
            value = _literal_string(child)
            if value is None:
                return None
            parts.append(value)
        return "".join(parts)
    if kind == "user_defined_literal":
        for child in node.named_children:
            value = _literal_string(child)
            if value is not None:
                return value
        return None
    return None


def _user_literal_suffix(node) -> str:
    if node is None or node.type != "user_defined_literal":
        return ""
    raw = _text(node).strip()
    match = re.search(r'"\s*([A-Za-z_]\w*)\s*$', raw)
    return match.group(1) if match else ""


def _unwrap_declarator(node):
    current = node
    while current is not None and current.type in (
        "pointer_declarator",
        "reference_declarator",
        "array_declarator",
        "parenthesized_declarator",
        "attributed_declarator",
    ):
        child = current.child_by_field_name("declarator")
        if child is None:
            child = next(
                (
                    c
                    for c in current.named_children
                    if c.type
                    in (
                        "identifier",
                        "field_identifier",
                        "qualified_identifier",
                        "destructor_name",
                        "operator_name",
                        "function_declarator",
                    )
                ),
                None,
            )
        if child is None:
            break
        current = child
    return current


def _declarator_identifier(node) -> str:
    current = node
    depth = 0
    while current is not None and depth < 12:
        depth += 1
        if current.type == "init_declarator":
            child = current.child_by_field_name("declarator")
            if child is None:
                break
            current = child
            continue
        break
    unwrapped = _unwrap_declarator(current)
    if unwrapped is None:
        return ""
    if unwrapped.type in ("identifier", "field_identifier", "type_identifier"):
        return _text(unwrapped)
    if unwrapped.type in ("qualified_identifier", "template_function"):
        return _text(unwrapped).split("<", 1)[0].split("::")[-1]
    if unwrapped.type == "function_declarator":
        return _declarator_identifier(unwrapped.child_by_field_name("declarator"))
    return ""


def _function_declarator(node):
    if node is None:
        return None
    if node.type == "function_declarator":
        return node
    declarator = node.child_by_field_name("declarator")
    current = declarator
    depth = 0
    while current is not None and depth < 12:
        depth += 1
        if current.type == "function_declarator":
            return current
        if current.type in ("pointer_declarator", "reference_declarator", "parenthesized_declarator"):
            nxt = current.child_by_field_name("declarator")
            if nxt is None:
                nxt = next(
                    (c for c in current.named_children if c.type == "function_declarator"),
                    None,
                )
            current = nxt
        else:
            break
    return None


def _parse_parameters(param_list) -> list[Param]:
    if param_list is None:
        return []
    params: list[Param] = []
    for child in param_list.named_children:
        if child.type not in (
            "parameter_declaration",
            "optional_parameter_declaration",
            "variadic_parameter_declaration",
        ):
            continue
        type_node = child.child_by_field_name("type")
        type_text = _normalize_space(_text(type_node)) if type_node is not None else None
        if child.type == "variadic_parameter_declaration":
            params.append(Param(name="...", type="...", required=True))
            continue
        declarator = child.child_by_field_name("declarator")
        name = _declarator_identifier(declarator)
        if not name:
            # e.g. `void f(int)` has a type with no name
            if type_text == "void":
                continue
            fallback = next(
                (c for c in reversed(child.named_children) if c.type in ("identifier", "field_identifier")),
                None,
            )
            name = _declarator_identifier(fallback)
        if not name:
            continue
        if type_text is None:
            whole = _normalize_space(_text(child))
            if declarator is not None:
                decl_text = _text(declarator)
                if decl_text and decl_text in whole:
                    type_text = whole[: whole.rfind(decl_text)].strip() or None
        params.append(
            Param(
                name=name,
                type=type_text,
                required=child.type != "optional_parameter_declaration",
            )
        )
    return params


def _doc_comment(node) -> str:
    prev = getattr(node, "prev_named_sibling", None)
    if prev is None or prev.type != "comment":
        return ""
    raw = _text(prev).strip()
    if raw.startswith("//!"):
        raw = raw[3:]
    elif raw.startswith("///"):
        raw = raw[3:]
    elif raw.startswith("//"):
        raw = raw[2:]
    elif raw.startswith("/**"):
        raw = raw[3:]
    elif raw.startswith("/*"):
        raw = raw[2:]
    if raw.endswith("*/"):
        raw = raw[:-2]
    for line in raw.splitlines():
        cleaned = line.strip().lstrip("*").strip()
        if cleaned and not cleaned.startswith("@"):
            return cleaned[:240]
    return ""


def _normalize_cpp_path(raw: str) -> str:
    path = (raw or "").strip()
    if not path:
        return "/"
    path = _CROW_PARAM_RE.sub(r"{\1}", path)
    path = _PISTACHE_PARAM_RE.sub(r"{\1}", path)
    if not path.startswith("/"):
        path = "/" + path
    return path or "/"


def _join_ns(ns: str, name: str) -> str:
    name = name.strip(": ")
    if not name:
        return ns
    if not ns:
        return name
    if name.startswith(ns + "::") or name == ns:
        return name
    return f"{ns}::{name}"


def _skill_like_name(node) -> str:
    return _text(node).split("::")[-1]


def _parse_verb_text(text: str) -> str | None:
    raw = text.strip()
    if not raw:
        return None
    literal = re.search(r'"((?:[^"\\]|\\.)*)"', raw)
    if literal and ("_method" in raw or "methods::" not in raw and "Method" not in raw and "verb::" not in raw):
        verb = _literal_string_from_text(literal.group(0))
        if verb:
            upper = verb.upper()
            if upper in HTTP_METHODS or upper == "DEL":
                return "DELETE" if upper == "DEL" else upper
    token = None
    match = re.search(
        r"(?:HTTPMethod|HttpMethod|Http::Method|Method|methods|verb)\s*::\s*([A-Za-z_]\w*)",
        raw,
    )
    if match:
        token = match.group(1)
    else:
        match = re.search(r"\b(Get|Post|Put|Patch|Delete|Head|Options|GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", raw)
        if match:
            token = match.group(1)
    if not token:
        return None
    lowered = token.lower().rstrip("_")
    if lowered == "del":
        return "DELETE"
    mapping = {
        "get": "GET",
        "post": "POST",
        "put": "PUT",
        "patch": "PATCH",
        "delete": "DELETE",
        "head": "HEAD",
        "options": "OPTIONS",
    }
    return mapping.get(lowered)


def _literal_string_from_text(raw: str) -> str | None:
    quote = raw.find('"')
    if quote < 0:
        return None
    end = raw.rfind('"')
    if end <= quote:
        return None
    return _unescape_cpp(raw[quote + 1 : end])


def _methods_from_text(text: str) -> list[str]:
    found: list[str] = []
    for match in re.finditer(
        r"(?:HTTPMethod|HttpMethod|Http::Method|Method|methods|verb)\s*::\s*([A-Za-z_]\w*)", text
    ):
        verb = _parse_verb_text(match.group(0))
        if verb and verb not in found:
            found.append(verb)
    for match in re.finditer(r'"([A-Za-z]+)"_method', text):
        verb = match.group(1).upper()
        if verb == "DEL":
            verb = "DELETE"
        if verb in HTTP_METHODS and verb not in found:
            found.append(verb)
    if not found:
        for match in re.finditer(r"\b(Get|Post|Put|Patch|Delete|Head|Options)\b", text):
            verb = _parse_verb_text(match.group(1))
            if verb and verb not in found:
                found.append(verb)
    return found


class _FuncScanner:
    """Body scanner for one function or synthetic route handler."""

    def __init__(
        self,
        analyzer: "CppAnalyzer",
        info: _FuncInfo,
        funcs_by_qual: dict[str, _FuncInfo],
        ref_map: dict[str, str],
        class_names: set[str],
        global_http_clients: dict[str, str],
        path_param_names: set[str],
        skip_lambda_ranges: set[tuple[int, int]],
    ) -> None:
        self.analyzer = analyzer
        self.info = info
        self.funcs_by_qual = funcs_by_qual
        self.ref_map = ref_map
        self.class_names = class_names
        self.path_param_names = set(path_param_names)
        self.skip_lambda_ranges = skip_lambda_ranges
        self.rel = analyzer._current_rel
        self.scope_ns = info.ns
        self.scope_class = info.class_qual
        self.var_types: dict[str, str] = {}
        self.env: dict[str, tuple[str | None, bool]] = {}
        self.tainted: set[str] = set()
        self.request_vars: set[str] = set()
        self.calls: list[str] = []
        self.call_sites: dict[str, int] = {}
        self.effects: list[SideEffect] = []
        self.discovered_params: list[Param] = []
        self.method_branches: list[MethodBranch] = []
        self.http_methods: list[str] = []
        self.curl: dict[str, dict[str, str | None]] = {}
        self.prepared: dict[str, tuple[str, str, str] | None] = {}
        self.http_clients: dict[str, str] = dict(global_http_clients)
        self._branch_keys: set[tuple[str, int]] = set()
        self._beast_targets: list[tuple[str, int]] = []
        self._beast_route_pairs: list[tuple[str, str, int]] = []
        self._beast_seen_conditions: set[tuple[int, int]] = set()

        for param in info.params:
            if param.type:
                self.var_types[param.name] = param.type
            self._register_param_input(param)

    def _register_param_input(self, param: Param) -> None:
        ptype = (param.type or "").lower()
        pname = param.name.lower()
        if "request" in ptype or pname in ("req", "request"):
            self.request_vars.add(param.name)
            self.tainted.add(param.name)

    def add_effect(self, effect: SideEffect | None) -> None:
        if effect is not None:
            self.effects.append(effect)

    def add_param(self, name: str, location: str) -> None:
        name = (name or "").strip().lstrip(":*")
        if not name or not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", name):
            return
        for existing in self.discovered_params:
            if existing.name == name and existing.location == location:
                return
        for existing in self.info.params:
            if existing.name == name:
                return
        if name in self.path_param_names and location != "path":
            return
        self.discovered_params.append(Param(name=name, location=location, required=True))

    # -- expression helpers -------------------------------------------------

    def template(self, node) -> tuple[str | None, bool]:
        if node is None:
            return None, True
        kind = node.type
        if kind in ("string_literal", "raw_string_literal", "concatenated_string", "char_literal"):
            value = _literal_string(node)
            return (value, False) if value is not None else (None, True)
        if kind == "user_defined_literal":
            for child in node.named_children:
                if child.type in ("string_literal", "raw_string_literal"):
                    value = _literal_string(child)
                    return (value, False) if value is not None else (None, True)
            return None, True
        if kind in ("parenthesized_expression", "cast_expression"):
            inner = node.child_by_field_name("value")
            if inner is None:
                inner = next(iter(node.named_children), None)
            return self.template(inner)
        if kind == "identifier":
            name = _text(node)
            if name in self.env:
                return self.env[name]
            return None, True
        if kind == "binary_expression":
            operator = _text(node.child_by_field_name("operator"))
            if operator == "+":
                left_node = node.child_by_field_name("left")
                right_node = node.child_by_field_name("right")
                left, left_dynamic = self.template(left_node)
                right, right_dynamic = self.template(right_node)
                if left is None and right is None:
                    return None, True
                return (left if left is not None else "?") + (right if right is not None else "?"), (
                    left_dynamic or right_dynamic
                )
            return None, True
        if kind == "call_expression":
            callee = node.child_by_field_name("function")
            name = _callee_last_name(callee)
            args = _args(node)
            if name in _CAST_CALLS and args:
                return self.template(args[0])
            if name in _STRING_WRAPPERS and args:
                return self.template(args[0])
            if name in ("c_str", "str", "data", "toStdString", "to_string"):
                receiver = _call_receiver(callee)
                if receiver is not None:
                    return self.template(receiver)
                if args:
                    return self.template(args[0])
            if callee is not None and callee.type in ("qualified_identifier", "identifier"):
                text = _text(callee)
                if text in ("std::string", "std::string_view", "std::to_string"):
                    if args:
                        return self.template(args[0])
                    return None, True
            return None, True
        if kind == "field_expression":
            # A direct field that holds a string is not usually a template; treat as unknown.
            return None, True
        if kind == "concatenated_string":
            parts = [_literal_string(c) for c in node.named_children]
            if any(p is None for p in parts):
                return None, True
            return "".join(p for p in parts if p is not None), False
        return None, True

    def template_from_args(self, args: list) -> tuple[str | None, bool]:
        """First readable string template from a constructor argument list."""
        for arg in args:
            text, dynamic = self.template(arg)
            if text is not None:
                return text, dynamic
        return None, True

    def is_request_expr(self, node) -> bool:
        if node is None:
            return False
        root = _root_identifier(node)
        if root and root in self.request_vars:
            return True
        for child in _walk(node):
            if child.type == "identifier" and _text(child) in self.request_vars:
                return True
        return False

    def expr_tainted(self, node) -> bool:
        if node is None:
            return False
        for child in _walk(node):
            if child.type == "identifier" and _text(child) in self.tainted:
                return True
        return False

    # -- call name / resolution helpers ------------------------------------

    def call_target(self, callee, name: str, receiver_text: str, receiver_node, line: int) -> str:
        raw = _normalize_space(_text(callee))
        if receiver_text:
            base = _root_identifier(receiver_node)
            receiver_type = self.var_types.get(base or "")
            if receiver_text in ("this", "self") or raw.startswith("this->"):
                candidate = f"{self.scope_class}.{name}" if self.scope_class else ""
                if candidate and candidate in self.funcs_by_qual:
                    return f"{self.rel}::{candidate}"
            if receiver_type:
                cls = self._find_class_for_type(receiver_type)
                if cls:
                    candidate = f"{cls}.{name}"
                    if candidate in self.funcs_by_qual:
                        return f"{self.rel}::{candidate}"
            ref = self.ref_map.get(_normalize_ref(f"{receiver_text}::{name}"))
            if ref is not None:
                return f"{self.rel}::{ref}"
            return raw
        # Bare or qualified callee
        if self.scope_class:
            candidate = f"{self.scope_class}.{name}"
            if candidate in self.funcs_by_qual:
                return f"{self.rel}::{candidate}"
        simple = name
        if self.scope_ns:
            candidate = f"{self.scope_ns}::{simple}"
            if candidate in self.funcs_by_qual:
                return f"{self.rel}::{candidate}"
        if simple in self.funcs_by_qual:
            return simple
        ref = self.ref_map.get(_normalize_ref(raw))
        if ref is not None:
            return f"{self.rel}::{ref}"
        if "::" in raw:
            parts = raw.split("::")
            if self.scope_ns:
                candidate = f"{self.scope_ns}::{raw}"
                if candidate in self.funcs_by_qual:
                    return f"{self.rel}::{candidate}"
            for start in range(1, len(parts)):
                suffix = "::".join(parts[start:])
                candidate = self.ref_map.get(suffix)
                if candidate:
                    return f"{self.rel}::{candidate}"
        return raw

    def _find_class_for_type(self, type_text: str) -> str | None:
        cleaned = re.sub(r"\b(const|volatile|mutable|static|struct|class|typename)\b", " ", type_text)
        cleaned = cleaned.replace("&", " ").replace("*", " ").replace("std::", " ").strip()
        cleaned = cleaned.split("<", 1)[0].strip()
        if not cleaned:
            return None
        cleaned = cleaned.replace("::", ".")
        candidates = [cls for cls in self.class_names if cls == cleaned or cls.endswith("::" + cleaned) or cls.endswith("." + cleaned)]
        if len(candidates) == 1:
            return candidates[0]
        return None

    # -- scanning -----------------------------------------------------------

    def run(self) -> tuple[list[Param], list[str], dict[str, int], list[SideEffect], list[MethodBranch], list[str]]:
        body = self.info.body
        if body is not None:
            self._scan_node(body)
        params = list(self.info.params)
        for param in params:
            if param.location is None and param.name in self.path_param_names:
                param.location = "path"
                param.required = True
        for extra in self.discovered_params:
            if not any(p.name == extra.name for p in params):
                params.append(extra)
        return (
            params,
            sorted(set(self.calls)),
            dict(sorted(self.call_sites.items())),
            self.effects,
            self.method_branches,
            sorted(set(self.http_methods)),
        )

    def _child_nodes(self, node):
        return list(node.named_children)

    def _scan_node(self, root) -> None:
        stack: list[object] = [root]
        while stack:
            node = stack.pop()
            if node is None:
                continue
            kind = node.type
            if kind == "lambda_expression" and (node.start_byte, node.end_byte) in self.skip_lambda_ranges:
                continue
            if kind == "declaration":
                self._handle_declaration(node)
            elif kind == "assignment_expression":
                self._handle_assignment(node)
            elif kind == "binary_expression":
                self._handle_binary(node)
            elif kind == "case_statement":
                self._handle_case(node)
            elif kind == "call_expression":
                self._handle_call(node)
            elif kind == "subscript_expression":
                self._handle_subscript(node)
            children = list(node.named_children)
            # Keep source order: push in reverse.
            stack.extend(reversed(children))

    def _handle_declaration(self, node) -> None:
        type_node = node.child_by_field_name("type")
        type_text = _normalize_space(_text(type_node)) if type_node is not None else ""
        if not type_text:
            first = next((c for c in node.named_children if c.type in ("primitive_type", "type_identifier", "qualified_identifier", "placeholder_type_specifier", "template_type")), None)
            type_text = _normalize_space(_text(first)) if first is not None else ""
        declarator = node.child_by_field_name("declarator")
        declarators: list = []
        if declarator is not None:
            declarators.append(declarator)
        else:
            for child in node.named_children:
                if child.type in (
                    "init_declarator",
                    "identifier",
                    "pointer_declarator",
                    "reference_declarator",
                    "function_declarator",
                ):
                    declarators.append(child)
        # ignore function prototypes inside bodies? handled only when declarations have no init and type is not var-like
        for decl in declarators:
            self._process_declarator(decl, type_text, _line(node))

    def _process_declarator(self, decl, type_text: str, line: int) -> None:
        name = ""
        init_expr = None
        init_args: list = []
        direct_init = False
        if decl.type == "init_declarator":
            name = _declarator_identifier(decl.child_by_field_name("declarator"))
            value = decl.child_by_field_name("value")
            if value is not None and value.type == "argument_list":
                init_args = list(value.named_children)
                direct_init = True
            elif value is not None and value.type == "initializer_list":
                init_args = list(value.named_children)
                direct_init = True
            else:
                init_expr = value
        elif decl.type == "function_declarator":
            # Direct-initialized variable such as `pqxx::work txn(conn);`
            name = _declarator_identifier(decl.child_by_field_name("declarator"))
            params = decl.child_by_field_name("parameters")
            if params is not None:
                init_args = list(params.named_children)
            direct_init = True
        else:
            name = _declarator_identifier(decl)
        if not name:
            return
        if name == _LAMBDA_ROUTE_MARKER or type_text in ("void",):
            return
        if type_text:
            self.var_types[name] = type_text
        # template / taint environment
        init_template_node = init_expr
        if direct_init and init_args:
            init_template_node = init_args[0]
        if init_template_node is not None:
            text, dynamic = self.template(init_template_node)
            if text is not None or dynamic:
                # only carry string-like bindings; numeric values don't matter as SQL/command text
                if self._looks_stringish(type_text, init_template_node):
                    self.env[name] = (text, dynamic)
            if self.expr_tainted(init_template_node):
                self.tainted.add(name)
        elif init_expr is None and direct_init and not init_args:
            pass

        lower_type = type_text.lower()
        # file streams: a default-constructed ofstream is not a write until
        # `open()` is called; a constructor with a path already opens it.
        stream_kind = _stream_kind(lower_type)
        has_ctor_arg = bool(init_args) or init_expr is not None
        if stream_kind == "ofstream" and has_ctor_arg:
            filename = self._constructor_string(init_expr, init_args)
            self.add_effect(SideEffect(kind="file", op="write", call="ofstream", line=line, detail=filename or "", verb="open"))
        elif stream_kind == "fstream" and has_ctor_arg:
            mode_text = _text(init_args[1]) if len(init_args) > 1 else ""
            if not mode_text:
                mode_text = _text(init_expr) if init_expr is not None else ""
            if not mode_text or _mode_is_write(mode_text):
                filename = self._constructor_string(init_expr, init_args, 0)
                self.add_effect(SideEffect(kind="file", op="write", call="fstream", line=line, detail=filename or "", verb="open"))
        # Qt SQL query constructor
        if "qsqlquery" in lower_type:
            arg = init_args[0] if init_args else init_expr
            template, _dynamic = self.template(arg)
            self._add_sql_effect(template, "QSqlQuery", line, fallback_unknown=template is not None)
        # OTL stream constructor
        if "otl_stream" in lower_type:
            args = init_args if direct_init else ([init_expr] if init_expr is not None else [])
            sql_arg = None
            sql_template = None
            for candidate in args:
                text, _dynamic = self.template(candidate)
                if text and (_SQL_START_RE.match(text) or "xp_cmdshell" in text.lower()):
                    sql_arg = candidate
                    sql_template = text
                    break
            if sql_arg is None:
                for candidate in args:
                    text, _dynamic = self.template(candidate)
                    if text is not None:
                        sql_arg = candidate
                        sql_template = text
                        break
            self._add_sql_effect(sql_template, "otl_stream", line, fallback_unknown=True)
        # cpprest HTTP client
        if "http_client" in lower_type:
            arg = init_args[0] if init_args else init_expr
            url, _dynamic = self.template(arg)
            if url:
                self.http_clients[name] = url

    @staticmethod
    def _looks_stringish(type_text: str, init_node) -> bool:
        if init_node is not None and init_node.type in (
            "string_literal",
            "raw_string_literal",
            "concatenated_string",
            "user_defined_literal",
        ):
            return True
        lower = type_text.lower()
        return any(k in lower for k in ("string", "char", "auto", "wstring", "qstring", "string_view"))

    def _constructor_string(self, init_expr, init_args: list, index: int = 0) -> str | None:
        candidate = None
        if init_args and len(init_args) > index:
            candidate = init_args[index]
        elif init_expr is not None:
            candidate = init_expr
        text, _dynamic = self.template(candidate)
        return text

    def _handle_assignment(self, node) -> None:
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        operator = _text(node.child_by_field_name("operator"))
        if left is None or left.type != "identifier":
            return
        name = _text(left)
        text, dynamic = self.template(right)
        if operator == "+=":
            prior_text, prior_dynamic = self.env.get(name, (None, True))
            self.env[name] = (
                None if prior_text is None and text is None else (prior_text or "?") + (text or "?"),
                prior_dynamic or dynamic or self.expr_tainted(right),
            )
        else:
            if text is not None or dynamic:
                self.env[name] = (text, dynamic)
        if self.expr_tainted(right):
            self.tainted.add(name)

    def _handle_binary(self, node) -> None:
        operator = _text(node.child_by_field_name("operator"))
        if operator == "<<":
            parent = node.parent
            if parent is not None and parent.type == "binary_expression" and _text(parent.child_by_field_name("operator")) == "<<":
                return
            self._handle_soci_stream(node)
            return
        if operator in ("==", "!="):
            self._handle_comparison(node, operator)

    def _handle_soci_stream(self, node) -> None:
        operands = _flatten_stream(node)
        if not operands:
            return
        first_text = _normalize_space(_text(operands[0]))
        chain_text = _normalize_space(_text(node))
        sqlish_root = bool(
            re.search(r"(^|::|\b)(?:sql|db|conn|connection|session|soci|txn|transaction)(?:\b|\.)", first_text, re.I)
        )
        has_prepare = ".prepare" in chain_text or ").prepare" in chain_text or "prepare <<" in chain_text or "prepare<<" in chain_text
        has_soci_use = "soci::use" in chain_text or "soci::into" in chain_text
        root_id = _root_identifier(operands[0])
        root_type = self.var_types.get(root_id or "", "").lower()
        type_sqlish = "soci" in root_type
        if not (sqlish_root or has_prepare or has_soci_use or type_sqlish):
            return
        pieces: list[str] = []
        dynamic = False
        for index, operand in enumerate(operands[1:], start=1):
            text, is_dynamic = self.template(operand)
            if text is not None:
                pieces.append(text)
                dynamic = dynamic or is_dynamic
            elif _text(operand).strip():
                # Streamed parameter/expression between SQL literals.
                pieces.append("?")
                dynamic = True
        template = "".join(pieces) if pieces else None
        if template is None:
            return
        self._add_sql_effect(template, "soci", _line(node), fallback_unknown=True)

    def _handle_comparison(self, node, operator: str) -> None:
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None:
            return
        left_text = _text(left)
        right_text = _text(right)
        method_side = None
        other_side = None
        if _METHOD_EXPR_RE.search(left_text):
            method_side, other_side = left, right
        elif _METHOD_EXPR_RE.search(right_text):
            method_side, other_side = right, left
        if other_side is not None:
            verb = _parse_verb_text(_text(other_side))
            if verb and operator == "==":
                if verb not in self.http_methods:
                    self.http_methods.append(verb)
                if method_side is not None:
                    self._record_method_branch(node, verb)
        # Beast route target literal comparisons
        target_node = None
        literal_node = None
        if _TARGET_EXPR_RE.search(left_text):
            target_node, literal_node = left, right
        elif _TARGET_EXPR_RE.search(right_text):
            target_node, literal_node = right, left
        if target_node is not None and literal_node is not None and operator == "==":
            path_literal = _extract_string_literal(literal_node)
            if path_literal is not None and path_literal.startswith("/"):
                if path_literal not in [p for p, _line_no in self._beast_targets]:
                    self._beast_targets.append((path_literal, _line(node)))
        if other_side is not None or target_node is not None:
            self._record_beast_condition(node)

    def _record_beast_condition(self, node) -> None:
        """Pair literal target() comparisons with the method comparisons in the
        same if/ternary condition, so a GET-only target doesn't inherit a POST
        method from a sibling branch."""
        ancestor = node.parent
        condition = None
        depth = 0
        while ancestor is not None and depth < 10:
            depth += 1
            if ancestor.type in ("if_statement", "conditional_expression"):
                candidate = ancestor.child_by_field_name("condition")
                if candidate is not None and candidate.start_byte <= node.start_byte <= candidate.end_byte:
                    condition = candidate
                    break
            ancestor = ancestor.parent
        if condition is None or ancestor is None:
            return
        key = (condition.start_byte, condition.end_byte)
        if key in self._beast_seen_conditions:
            return
        self._beast_seen_conditions.add(key)
        methods: list[str] = []
        paths: list[str] = []
        for sub in _walk(condition):
            if sub.type != "binary_expression":
                continue
            op = _text(sub.child_by_field_name("operator"))
            if op not in ("==", "!="):
                continue
            left = sub.child_by_field_name("left")
            right = sub.child_by_field_name("right")
            if left is None or right is None:
                continue
            left_text = _text(left)
            right_text = _text(right)
            if _METHOD_EXPR_RE.search(left_text):
                verb = _parse_verb_text(right_text)
            elif _METHOD_EXPR_RE.search(right_text):
                verb = _parse_verb_text(left_text)
            else:
                verb = None
            if verb and op == "==" and verb not in methods:
                methods.append(verb)
            literal = None
            if _TARGET_EXPR_RE.search(left_text):
                literal = _extract_string_literal(right)
            elif _TARGET_EXPR_RE.search(right_text):
                literal = _extract_string_literal(left)
            if literal is not None and literal.startswith("/") and literal not in paths:
                paths.append(literal)
        if not paths:
            return
        branch_line = _line(ancestor)
        for raw_path in paths:
            for method in methods or ["GET"]:
                pair = (raw_path, method, branch_line)
                if pair not in self._beast_route_pairs:
                    self._beast_route_pairs.append(pair)

    def _record_method_branch(self, comparison_node, method: str) -> None:
        ancestor = comparison_node.parent
        depth = 0
        while ancestor is not None and depth < 8:
            if ancestor.type == "if_statement":
                consequence = ancestor.child_by_field_name("consequence")
                if consequence is not None:
                    key = (method, ancestor.start_byte)
                    if key not in self._branch_keys:
                        self._branch_keys.add(key)
                        self.method_branches.append(
                            MethodBranch(
                                method=method,
                                start=_line(consequence),
                                end=_end_line(consequence),
                            )
                        )
                return
            ancestor = ancestor.parent
            depth += 1

    def _handle_case(self, node) -> None:
        value = node.child_by_field_name("value")
        if value is None:
            first = next((c for c in node.named_children if c.type not in ("compound_statement",)), None)
            value = first
        if value is None:
            return
        verb = _parse_verb_text(_text(value))
        if not verb:
            return
        ancestor = node.parent
        while ancestor is not None and ancestor.type not in ("switch_statement", "function_definition", "lambda_expression"):
            ancestor = ancestor.parent
        if ancestor is None or ancestor.type != "switch_statement":
            return
        condition = ancestor.child_by_field_name("condition")
        if condition is None or not _METHOD_EXPR_RE.search(_text(condition)):
            return
        if verb not in self.http_methods:
            self.http_methods.append(verb)
        key = (verb, node.start_byte)
        if key not in self._branch_keys:
            self._branch_keys.add(key)
            self.method_branches.append(MethodBranch(method=verb, start=_line(node), end=_end_line(node)))

    def _handle_subscript(self, node) -> None:
        arg = node.child_by_field_name("argument")
        index = node.child_by_field_name("index")
        if arg is None or index is None:
            return
        if not self.is_request_expr(arg):
            return
        name = _literal_string(index)
        if name:
            self.add_param(name, "header")

    # -- calls --------------------------------------------------------------

    def _handle_call(self, node) -> None:
        callee = node.child_by_field_name("function")
        if callee is None:
            return
        args = _args(node)
        name, receiver_node, receiver_text, display = _call_parts(callee)
        line = _line(node)
        if not name:
            return
        # Record request inputs first.
        self._collect_request_input(callee, name, receiver_text, receiver_node, args)
        # Calls list and resolution (skip C++ cast helpers and URI/string wrappers).
        if name not in _CAST_CALLS and name not in _STRING_WRAPPERS:
            target = self.call_target(callee, name, receiver_text, receiver_node, line)
            self.calls.append(target)
            self.call_sites.setdefault(target, line)
        # SQL functions
        if self._classify_sql_call(name, receiver_text, receiver_node, args, display, line):
            return
        if self._classify_process_call(name, receiver_text, args, display, line):
            return
        if self._classify_file_call(name, receiver_text, receiver_node, args, display, line):
            return
        if self._classify_curl_call(name, args, display, line):
            return
        if self._classify_http_client_call(name, receiver_text, receiver_node, args, display, line):
            return
        if self._classify_otl_call(name, args, display, line):
            return
        if self._classify_auth_call(name, display, line):
            return
        if self._classify_constructors(name, args, display, line):
            return

    def _collect_request_input(self, callee, name: str, receiver_text: str, receiver_node, args: list) -> None:
        if not args:
            return
        literal = _extract_string_literal(args[0])
        if not literal:
            return
        recv = receiver_text or ""
        root = _root_identifier(receiver_node)
        if not (root and (root in self.request_vars or root in self.tainted)):
            return
        if name in ("getParameter", "getParameterValue"):
            self.add_param(literal, "query")
        elif name in ("getHeader", "getHeaderValue", "get_header_value", "header"):
            self.add_param(literal, "header")
        elif name in ("getCookie", "get_cookie", "get_cookie_value", "cookie"):
            self.add_param(literal, "cookie")
        elif name == "param":
            self.add_param(literal, "path")
        elif name in ("get", "find", "at"):
            lowered_recv = recv.lower()
            if "url_params" in lowered_recv or "query" in lowered_recv:
                self.add_param(literal, "query")
            elif "header" in lowered_recv:
                self.add_param(literal, "header")
            elif "cookie" in lowered_recv:
                self.add_param(literal, "cookie")

    def _add_sql_effect(
        self,
        template: str | None,
        display: str,
        line: int,
        *,
        fallback_unknown: bool,
    ) -> None:
        if template is not None and _PROCESS_XP_CMDSHELL_RE.search(template):
            self.add_effect(
                SideEffect(
                    kind="process",
                    op="write",
                    call=display,
                    line=line,
                    detail=template[:240],
                    verb="xp_cmdshell",
                )
            )
            return
        parsed = sql_effect(template) if template is not None else None
        if parsed is not None:
            op, detail, verb = parsed
            self.add_effect(SideEffect(kind="db", op=op, call=display, line=line, detail=detail, verb=verb))
            return
        if fallback_unknown:
            self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb=display.split(".")[-1]))

    def _classify_sql_call(self, name, receiver_text, receiver_node, args, display, line) -> bool:
        # Direct C DB APIs with SQL as a positional argument.
        if name in _DB_EXEC_FUNCS:
            index = _DB_EXEC_FUNCS[name]
            if len(args) > index:
                template, _dynamic = self.template(args[index])
                self._add_sql_effect(template, display, line, fallback_unknown=True)
            else:
                self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb=name))
            return True
        if name in ("SQLExecute", "SQLExecDirect"):
            return True
        root = _root_identifier(receiver_node) or ""
        receiver_type = (self.var_types.get(root, "") or "").lower()
        is_pqxx = (
            "pqxx" in receiver_type
            or name in ("exec_prepared", "exec_prepared0", "exec_prepared1", "exec_prepared2")
            or (root and re.search(r"^(txn|tx|work|conn|connection|transaction)$", root, re.I) is not None)
        )
        if is_pqxx and name in _PQXX_METHODS:
            if name == "prepare" and len(args) >= 2:
                stmt_name = _literal_string(args[0])
                sql_template, _dyn = self.template(args[1])
                if stmt_name:
                    parsed = sql_effect(sql_template) if sql_template else None
                    self.prepared[stmt_name] = parsed
                return True
            if name.startswith("exec_prepared"):
                stmt_name = _literal_string(args[0]) if args else None
                if stmt_name and stmt_name in self.prepared:
                    parsed = self.prepared[stmt_name]
                    if parsed is not None:
                        op, detail, verb = parsed
                        self.add_effect(SideEffect(kind="db", op=op, call=display, line=line, detail=detail, verb=verb))
                    else:
                        self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb=name))
                else:
                    self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb=name))
                return True
            if name == "prepare":
                return True
            if args:
                template, _dynamic = self.template(args[0])
                self._add_sql_effect(template, display, line, fallback_unknown=True)
            else:
                self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb=name))
            return True
        # Drogon DbClient methods (execSqlSync, execSqlAsync, execSqlCoro, ...).
        if name.startswith("execSql") or name in ("execSqlSyncFuture", "execSqlAsyncFuture"):
            if args:
                template, _dynamic = self.template(args[0])
                self._add_sql_effect(template, display, line, fallback_unknown=True)
            else:
                self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb=name))
            return True
        # Qt SQL query methods
        if "qsqlquery" in receiver_type and name in ("exec", "prepare", "execBatch"):
            if args:
                template, _dynamic = self.template(args[0])
                if template is not None:
                    self._add_sql_effect(template, display, line, fallback_unknown=True)
                    return True
            self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb=name))
            return True
        # Generic `db.exec(sql)` fallback.
        if name in ("exec", "execute") and root and re.search(r"(sql|db|conn|database|session)$", root, re.I):
            if args:
                template, _dynamic = self.template(args[0])
                if template is not None:
                    self._add_sql_effect(template, display, line, fallback_unknown=True)
                    return True
            self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb=name))
            return True
        return False

    def _classify_process_call(self, name, receiver_text, args, display, line) -> bool:
        if name not in _PROCESS_FUNCS:
            return False
        if receiver_text and receiver_text not in ("std", "::"):
            return False
        command_template: str | None = None
        dynamic = True
        fallback_arg = args[0] if args else None
        if name in ("ShellExecute", "ShellExecuteA", "ShellExecuteW", "ShellExecuteEx", "ShellExecuteExA", "ShellExecuteExW"):
            parts: list[str] = []
            dynamic = False
            fallback_arg = args[2] if len(args) > 2 else None
            for idx in (2, 3):
                if len(args) > idx:
                    arg = args[idx]
                    raw_arg = _normalize_space(_text(arg))
                    if raw_arg in ("nullptr", "NULL", "0") or not raw_arg:
                        continue
                    text, is_dynamic = self.template(arg)
                    if text is not None:
                        if text:
                            parts.append(text)
                    elif is_dynamic:
                        dynamic = True
                        if fallback_arg is args[2] or idx == 2:
                            fallback_arg = arg
                        break
                    dynamic = dynamic or self.expr_tainted(arg)
            if parts:
                command_template = " ".join(parts).strip()
        elif name in ("CreateProcess", "CreateProcessA", "CreateProcessW"):
            arg_index = 1
            if len(args) > arg_index:
                fallback_arg = args[arg_index]
                command_template, dynamic = self.template(args[arg_index])
                dynamic = dynamic or self.expr_tainted(args[arg_index])
        elif name.startswith("exec") or name.startswith("posix_spawn"):
            arg_index = 1 if name.startswith("posix_spawn") else 0
            if len(args) > arg_index:
                fallback_arg = args[arg_index]
                command_template, dynamic = self.template(args[arg_index])
                dynamic = dynamic or self.expr_tainted(args[arg_index])
        elif args:
            command_template, dynamic = self.template(args[0])
            dynamic = dynamic or self.expr_tainted(args[0])
            if len(args) > 1 and name in ("system", "_wsystem"):
                dynamic = True
        if len(args) == 0:
            command_template, dynamic = None, True
        detail = (
            command_template
            if command_template is not None
            else _normalize_space(_text(fallback_arg))[:120]
            if fallback_arg is not None
            else ""
        )
        verb = "dynamic" if (dynamic or command_template is None) else name
        self.add_effect(SideEffect(kind="process", op="write", call=display, line=line, detail=detail, verb=verb))
        return True

    def _classify_file_call(self, name, receiver_text, receiver_node, args, display, line) -> bool:
        if name in ("fopen", "_wfopen", "freopen", "_wfreopen"):
            path_template, _dyn = self.template(args[0]) if args else (None, True)
            mode = _literal_string(args[1]) if len(args) > 1 else None
            if mode is None and len(args) > 1:
                mode_text, _ = self.template(args[1])
                mode = mode_text
            if mode and _mode_is_write(mode):
                self.add_effect(SideEffect(kind="file", op="write", call=display, line=line, detail=path_template or "", verb="fopen"))
            return True
        if name == "open" and receiver_node is not None:
            root = _root_identifier(receiver_node) or ""
            rtype = self.var_types.get(root, "") or ""
            stream_kind = _stream_kind(rtype)
            if stream_kind == "ifstream":
                return True
            if stream_kind in ("ofstream", "fstream"):
                filename, _dyn = self.template(args[0]) if args else (None, True)
                mode = None
                if len(args) > 1:
                    mode_text, _ = self.template(args[1])
                    mode = mode_text or _normalize_space(_text(args[1]))
                if stream_kind == "fstream" and mode and not _mode_is_write(mode):
                    return True
                self.add_effect(SideEffect(kind="file", op="write", call=display, line=line, detail=filename or "", verb="open"))
                return True
        if name in ("remove", "unlink", "rename", "renameat", "std::filesystem::remove", "filesystem::remove"):
            if receiver_text and receiver_text not in ("std", "std::filesystem", "filesystem"):
                return False
            path_template, _dyn = self.template(args[0]) if args else (None, True)
            verb = "remove" if name in ("remove", "unlink", "rename", "renameat") else "remove"
            self.add_effect(SideEffect(kind="file", op="write", call=display, line=line, detail=path_template or "", verb=verb))
            return True
        return False

    def _classify_curl_call(self, name, args, display, line) -> bool:
        if name == "curl_easy_setopt":
            if not args:
                return True
            handle = _normalize_space(_text(args[0])) or "curl"
            state = self.curl.setdefault(handle, {"url": None, "method": None})
            if len(args) >= 2:
                option = _text(args[1])
                for token, method in _CURL_METHOD_OPTIONS.items():
                    if token in option:
                        if method in ("POST",) and state.get("method") in ("PUT",):
                            break
                        state["method"] = method
                        break
                if "CURLOPT_CUSTOMREQUEST" in option and len(args) >= 3:
                    value = _literal_string(args[2])
                    if value is None:
                        value, _ = self.template(args[2])
                    if value:
                        state["method"] = value.strip().upper()
                if "CURLOPT_URL" in option and len(args) >= 3:
                    url, _ = self.template(args[2])
                    if url is not None:
                        state["url"] = url
            return True
        if name in ("curl_easy_perform", "curl_multi_perform"):
            handle = _normalize_space(_text(args[0])) if args else "curl"
            if name == "curl_multi_perform":
                return True
            state = self.curl.get(handle, {})
            method = state.get("method")
            url = state.get("url") or ""
            if method in ("GET", "HEAD", "OPTIONS"):
                op = "read"
            elif method in ("POST", "PUT", "PATCH", "DELETE"):
                op = "write"
            else:
                op = "unknown"
            verb = method.lower() if method else "perform"
            self.add_effect(SideEffect(kind="http_out", op=op, call=display, line=line, detail=url, verb=verb))
            return True
        return False

    def _classify_http_client_call(self, name, receiver_text, receiver_node, args, display, line) -> bool:
        if name != "request":
            return False
        root = _root_identifier(receiver_node) or ""
        receiver_type = (self.var_types.get(root, "") or "").lower()
        base_url = self.http_clients.get(root)
        if base_url is None and "http_client" not in receiver_type and "http_client" not in receiver_text:
            return False
        if not args:
            return False
        method_text = _text(args[0])
        method = None
        match = re.search(r"(?:methods|method)::([A-Za-z_]+)", method_text)
        if match:
            method = match.group(1).upper()
            if method == "DEL":
                method = "DELETE"
        else:
            verb = _parse_verb_text(method_text)
            method = verb
        if method in ("GET", "HEAD", "OPTIONS"):
            op = "read"
        elif method in ("POST", "PUT", "PATCH", "DELETE"):
            op = "write"
        else:
            op = "unknown"
        relative = ""
        if len(args) > 1:
            relative, _ = self.template(args[1]) or (None, True)
            relative = relative or ""
        if relative.startswith("http://") or relative.startswith("https://"):
            detail = relative
        elif base_url:
            detail = base_url.rstrip("/") + ("/" + relative.lstrip("/") if relative else "")
        else:
            detail = relative
        verb = (method or "request").lower()
        self.add_effect(SideEffect(kind="http_out", op=op, call=display, line=line, detail=detail, verb=verb))
        return True

    def _classify_otl_call(self, name, args, display, line) -> bool:
        if name == "otl_stream" and args:
            for arg in args:
                text, _ = self.template(arg)
                if text and (_SQL_START_RE.match(text) or "xp_cmdshell" in text.lower()):
                    self._add_sql_effect(text, display, line, fallback_unknown=True)
                    return True
            self.add_effect(SideEffect(kind="db", op="unknown", call=display, line=line, detail="", verb="otl_stream"))
            return True
        return False

    def _classify_constructors(self, name, args, display, line) -> bool:
        if name == "QSqlQuery":
            template, _ = self.template(args[0]) if args else (None, True)
            if args:
                self._add_sql_effect(template, display, line, fallback_unknown=True)
            return True
        return False

    def _classify_auth_call(self, name, display, line) -> bool:
        lname = name.lower()
        if lname in _AUTH_WRITE_NAMES or lname in _AUTH_READ_NAMES or _AUTH_READ_RE.match(name):
            if lname in _AUTH_READ_NAMES or _AUTH_READ_RE.match(name):
                self.add_effect(SideEffect(kind="auth", op="read", call=display, line=line, detail="", verb=name))
            else:
                self.add_effect(SideEffect(kind="auth", op="write", call=display, line=line, detail="", verb=name))
            return True
        return False


def _root_identifier(node) -> str | None:
    if node is None:
        return None
    if node.type == "identifier":
        return _text(node)
    if node.type == "field_expression":
        arg = node.child_by_field_name("argument")
        return _root_identifier(arg)
    if node.type == "parenthesized_expression":
        inner = next(iter(node.named_children), None)
        return _root_identifier(inner)
    if node.type == "call_expression":
        callee = node.child_by_field_name("function")
        if callee is not None and callee.type == "field_expression":
            receiver = callee.child_by_field_name("argument")
            return _root_identifier(receiver)
        return _root_identifier(callee)
    if node.type == "qualified_identifier":
        scope = node.child_by_field_name("scope")
        if scope is not None:
            return _root_identifier(scope)
        name = node.child_by_field_name("name")
        return _root_identifier(name)
    return None


def _callee_last_name(callee) -> str:
    if callee is None:
        return ""
    if callee.type == "field_expression":
        return _text(callee.child_by_field_name("field"))
    if callee.type == "qualified_identifier":
        return _text(callee).split("::")[-1]
    if callee.type == "template_function":
        name_node = callee.child_by_field_name("name")
        return _callee_last_name(name_node) if name_node is not None else _text(callee).split("<", 1)[0].split("::")[-1]
    return _text(callee).split("::")[-1].split("<", 1)[0].strip()


def _call_receiver(callee):
    if callee is not None and callee.type == "field_expression":
        return callee.child_by_field_name("argument")
    return None


def _call_parts(callee) -> tuple[str, object | None, str, str]:
    display = _normalize_space(_text(callee))
    if callee is not None and callee.type == "field_expression":
        receiver = callee.child_by_field_name("argument")
        field = callee.child_by_field_name("field")
        return _text(field), receiver, _normalize_space(_text(receiver)), display
    name = _callee_last_name(callee)
    receiver_text = ""
    if callee is not None and callee.type == "qualified_identifier":
        text = _text(callee)
        if "::" in text:
            receiver_text = text.rsplit("::", 1)[0]
    elif callee is not None and callee.type == "template_function":
        text = _text(callee).split("<", 1)[0]
        if "::" in text:
            receiver_text = text.rsplit("::", 1)[0]
    return name, None, receiver_text, display


def _stream_kind(type_text: str) -> str | None:
    """Classify a C++ fstream type without matching ifstream as fstream."""
    lowered = (type_text or "").lower()
    if "ifstream" in lowered or "basic_ifstream" in lowered:
        return "ifstream"
    if "ofstream" in lowered or "basic_ofstream" in lowered:
        return "ofstream"
    if "fstream" in lowered or "basic_fstream" in lowered:
        return "fstream"
    return None


def _mode_is_write(mode: str) -> bool:
    mode = mode.strip().strip('"')
    lowered = mode.lower()
    if "std::ios::" in mode or "ios::" in mode or "ios_base::" in mode:
        return bool(re.search(r"(?:ios|ios_base)::(?:out|app|trunc|ate)\b", mode))
    if lowered == "in":
        return False
    return any(ch in lowered for ch in "wa+") or "out" in lowered


def _flatten_stream(node) -> list:
    if node is None:
        return []
    if node.type == "parenthesized_expression":
        inner = next(iter(node.named_children), None)
        return _flatten_stream(inner)
    if node.type == "binary_expression" and _text(node.child_by_field_name("operator")) == "<<":
        return _flatten_stream(node.child_by_field_name("left")) + _flatten_stream(node.child_by_field_name("right"))
    return [node]


def _extract_string_literal(node) -> str | None:
    if node is None:
        return None
    direct = _literal_string(node)
    if direct is not None:
        return direct
    if node.type == "call_expression":
        args = _args(node)
        if args and _callee_last_name(node.child_by_field_name("function")) in ("string_view", "string", "U", "_T"):
            return _extract_string_literal(args[0])
    if node.type == "parenthesized_expression":
        inner = next(iter(node.named_children), None)
        return _extract_string_literal(inner)
    return None


def _normalize_ref(ref: str) -> str:
    ref = _normalize_space(ref)
    ref = ref.replace(" ", "")
    ref = re.sub(r"::+", "::", ref)
    return ref


def _class_ref(qual: str) -> str:
    # Class namespace parts use ::, class-to-method separator uses .
    if "." in qual:
        class_part, method = qual.rsplit(".", 1)
        return f"{class_part.replace('.', '::')}::{method}"
    return qual.replace(".", "::")


class CppAnalyzer:
    languages = ("cpp",)

    def __init__(self) -> None:
        if tree_sitter is None or tree_sitter_cpp is None:
            raise RuntimeError("tree-sitter-cpp is not installed")
        self._parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_cpp.language()))
        self._current_rel = ""

    def parse(self, text: str):
        sanitized = self._sanitize_drogon_macros(text)
        return self._parser.parse(sanitized.encode("utf-8"))

    @staticmethod
    def _sanitize_drogon_macros(text: str) -> str:
        def repl(match: re.Match[str]) -> str:
            indent, macro = match.group(1), match.group(2)
            if macro in ("METHOD_LIST_BEGIN", "PATH_LIST_BEGIN"):
                return f"{indent}static void {_LAMBDA_ROUTE_MARKER}() {{"
            return f"{indent}}}"

        return _DROGON_MACRO_RE.sub(repl, text)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        rel = source.rel
        self._current_rel = rel
        fallback_name = rel.rsplit(".", 1)[0] if "." in rel.rsplit("/", 1)[-1] else rel
        module = Module(
            path=rel,
            language="cpp",
            name=fallback_name,
            lines=text.count("\n") + (0 if text.endswith("\n") or not text else 1),
        )
        result = FileResult(module=module)
        tree = self.parse(text)
        root = tree.root_node
        if root.has_error:
            module.parse_error = "tree-sitter reported syntax errors; parsed partially"

        class_infos_by_key: dict[tuple[int, int], _ClassInfo] = {}
        class_infos: list[_ClassInfo] = []
        class_names: set[str] = set()
        self._collect_classes(root, "", None, class_infos_by_key, class_infos, class_names)

        descriptors: list[_FuncInfo] = []
        funcs_by_qual: dict[str, _FuncInfo] = {}
        self._collect_functions(root, "", None, False, descriptors, funcs_by_qual, class_infos_by_key, class_infos, class_names)
        ref_map = self._build_ref_map(descriptors)

        listener_uris = self._collect_listener_uris(root)
        global_http_clients = self._collect_global_http_clients(root)

        route_specs: list[_RouteSpec] = []
        synthetic_infos: list[_FuncInfo] = []
        synthetic_by_label: dict[str, _FuncInfo] = {}
        self._collect_routes(
            root,
            rel,
            "",
            None,
            class_infos_by_key,
            descriptors,
            funcs_by_qual,
            ref_map,
            route_specs,
            synthetic_infos,
            synthetic_by_label,
            listener_uris,
        )
        # Include synthetic route handlers and the Beast heuristic before body analysis.
        for info in synthetic_infos:
            descriptors.append(info)
            funcs_by_qual[info.qualname] = info
        self._collect_beast_routes(root, rel, descriptors, route_specs)

        route_paths_by_handler: dict[str, set[str]] = {}
        for spec in route_specs:
            if spec.handler_qual:
                route_paths_by_handler.setdefault(spec.handler_qual, set()).update(_PATH_BRACE_RE.findall(spec.path))
        synthetic_ranges = {
            (info.node.start_byte, info.node.end_byte)
            for info in synthetic_infos
            if info.node is not None
        }

        functions: list[Function] = []
        analyzed_by_qual: dict[str, Function] = {}
        for info in descriptors:
            scanner = _FuncScanner(
                self,
                info,
                funcs_by_qual,
                ref_map,
                class_names,
                global_http_clients,
                route_paths_by_handler.get(info.qualname, set()),
                synthetic_ranges,
            )
            params, calls, call_sites, effects, branches, http_methods = scanner.run()
            function = Function(
                qualname=info.qualname,
                line=info.line,
                end_line=info.end_line,
                params=params,
                decorators=[],
                calls=calls,
                side_effects=effects,
                docstring=info.doc,
                is_async=False,
                http_methods=http_methods,
                call_sites=call_sites,
                method_branches=branches,
            )
            functions.append(function)
            analyzed_by_qual[info.qualname] = function
        module.functions = sorted(functions, key=lambda f: (f.line, f.qualname))

        module.classes = sorted(
            (
                Class(
                    name=info.qualname,
                    line=info.line,
                    bases=info.bases,
                    methods=sorted(set(info.methods), key=lambda q: (analyzed_by_qual[q].line if q in analyzed_by_qual else 0, q)),
                    docstring=info.doc,
                )
                for info in class_infos
            ),
            key=lambda c: (c.line, c.name),
        )

        frameworks: set[str] = set()
        for spec in route_specs:
            handler_key = spec.handler_key or spec.handler_qual or spec.raw_ref
            if spec.handler_qual and spec.handler_qual in funcs_by_qual and handler_key and "::" in handler_key:
                handler = handler_key
            elif spec.handler_key:
                handler = spec.handler_key
            else:
                handler = f"{rel}::{handler_key}" if handler_key else ""
            ep_path = _normalize_cpp_path(spec.path)
            result.entry_points.append(
                EntryPoint(
                    kind="http_route",
                    framework=spec.framework,
                    handler=handler,
                    file=rel,
                    line=spec.line,
                    name=f"{spec.method} {ep_path}",
                    method=spec.method,
                    path=ep_path,
                    params=[],
                    middleware=list(dict.fromkeys(spec.middleware)),
                )
            )
            frameworks.add(spec.framework)
        result.frameworks = frameworks
        return result

    # -- declaration passes -------------------------------------------------

    def _collect_classes(
        self,
        node,
        ns: str,
        outer_class: str | None,
        by_key: dict[tuple[int, int], _ClassInfo],
        class_infos: list[_ClassInfo],
        class_names: set[str],
    ) -> None:
        kind = node.type
        if kind == "namespace_definition":
            name = _namespace_name(node)
            body = node.child_by_field_name("body")
            new_ns = _join_ns(ns, name) if name else ns
            if body is not None:
                for child in body.named_children:
                    self._collect_classes(child, new_ns, None, by_key, class_infos, class_names)
            return
        if kind in ("class_specifier", "struct_specifier"):
            name_node = node.child_by_field_name("name")
            name = _text(name_node)
            if not name:
                return
            if outer_class:
                qual = f"{outer_class}::{name}"
            elif ns:
                qual = f"{ns}::{name}"
            else:
                qual = name
            bases: list[str] = []
            for child in node.named_children:
                if child.type == "base_class_clause":
                    for base in child.named_children:
                        if base.type in ("access_specifier", "template_argument_list"):
                            continue
                        base_text = _normalize_space(_text(base))
                        if base_text and base_text not in ("public", "private", "protected"):
                            bases.append(base_text)
            info = _ClassInfo(
                qualname=qual,
                name=name,
                line=_line(node),
                bases=bases,
                doc=_doc_comment(node),
            )
            by_key[(node.start_byte, node.end_byte)] = info
            class_infos.append(info)
            class_names.add(qual)
            body = node.child_by_field_name("body")
            if body is not None:
                for child in body.named_children:
                    self._collect_classes(child, ns, qual, by_key, class_infos, class_names)
            return
        if kind in ("translation_unit", "declaration_list", "preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif", "preproc_elifdef", "template_declaration", "linkage_specification", "field_declaration_list"):
            for child in node.named_children:
                self._collect_classes(child, ns, outer_class, by_key, class_infos, class_names)
            return
        # Function bodies are not scanned for nested type declarations.
        if kind in ("function_definition", "lambda_expression", "compound_statement"):
            return

    def _collect_functions(
        self,
        node,
        ns: str,
        class_qual: str | None,
        in_class: bool,
        descriptors: list[_FuncInfo],
        funcs_by_qual: dict[str, _FuncInfo],
        class_infos_by_key: dict[tuple[int, int], _ClassInfo],
        class_infos: list[_ClassInfo],
        class_names: set[str],
    ) -> None:
        kind = node.type
        if kind == "namespace_definition":
            name = _namespace_name(node)
            body = node.child_by_field_name("body")
            new_ns = _join_ns(ns, name) if name else ns
            if body is not None:
                for child in body.named_children:
                    self._collect_functions(
                        child, new_ns, None, False, descriptors, funcs_by_qual, class_infos_by_key, class_infos, class_names
                    )
            return
        if kind in ("class_specifier", "struct_specifier"):
            info = class_infos_by_key.get((node.start_byte, node.end_byte))
            qual = info.qualname if info is not None else (_text(node.child_by_field_name("name")) or None)
            body = node.child_by_field_name("body")
            if body is not None and qual:
                local_ns = qual.rsplit("::", 1)[0] if "::" in qual else ns
                for child in body.named_children:
                    self._collect_functions(
                        child, local_ns, qual, True, descriptors, funcs_by_qual, class_infos_by_key, class_infos, class_names
                    )
            return
        if kind in ("translation_unit", "declaration_list", "preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif", "preproc_elifdef", "template_declaration", "linkage_specification"):
            for child in node.named_children:
                self._collect_functions(
                    child, ns, class_qual, in_class, descriptors, funcs_by_qual, class_infos_by_key, class_infos, class_names
                )
            return
        if kind == "field_declaration_list":
            for child in node.named_children:
                self._collect_functions(
                    child, ns, class_qual, in_class, descriptors, funcs_by_qual, class_infos_by_key, class_infos, class_names
                )
            return
        if kind == "function_definition":
            self._register_function_node(
                node, ns, class_qual, in_class, True, descriptors, funcs_by_qual, class_infos_by_key, class_names
            )
            return
        if kind == "declaration":
            fdecl = _function_declarator(node)
            if fdecl is None:
                return
            # A declaration with a function declarator in a bodyless form is a prototype.
            if node.child_by_field_name("declarator") is None:
                return
            self._register_function_node(
                node, ns, class_qual, in_class, False, descriptors, funcs_by_qual, class_infos_by_key, class_names
            )
            return
        if kind == "field_declaration":
            fdecl = _function_declarator(node)
            if fdecl is not None:
                self._register_function_node(
                    node, ns, class_qual, in_class, False, descriptors, funcs_by_qual, class_infos_by_key, class_names
                )
            return

    def _register_function_node(
        self,
        node,
        ns: str,
        class_qual: str | None,
        in_class: bool,
        is_definition: bool,
        descriptors: list[_FuncInfo],
        funcs_by_qual: dict[str, _FuncInfo],
        class_infos_by_key: dict[tuple[int, int], _ClassInfo],
        class_names: set[str],
    ) -> None:
        fdecl = _function_declarator(node)
        if fdecl is None:
            return
        name_node = fdecl.child_by_field_name("declarator")
        if name_node is None:
            return
        raw_name = _normalize_ref(_text(name_node))
        if not raw_name or "operator" in raw_name or raw_name.startswith("~"):
            return
        if raw_name == _LAMBDA_ROUTE_MARKER:
            return
        class_short = class_qual.rsplit("::", 1)[-1] if class_qual else ""
        if in_class and class_qual and raw_name == class_short:
            return  # constructor
        if "::" in raw_name:
            parts = raw_name.split("::")
            if len(parts) >= 2 and parts[-1] == parts[-2]:
                return  # out-of-class constructor
            if parts[-1] == f"~{parts[-2]}":
                return
        qualname = self._qualify_function(raw_name, ns, class_qual, in_class, class_names)
        if qualname is None:
            return
        params = _parse_parameters(fdecl.child_by_field_name("parameters"))
        body = node.child_by_field_name("body") if is_definition else None
        line = _line(node)
        end_line = _end_line(node) if is_definition else line
        doc = _doc_comment(node)
        if is_definition and node.child_by_field_name("declarator") is None:
            doc = _doc_comment(node)
        info = _FuncInfo(
            qualname=qualname,
            line=line,
            end_line=end_line,
            params=params,
            body=body,
            node=node,
            ns=ns,
            class_qual=class_qual,
            doc=doc,
            is_definition=is_definition,
            raw_ref=raw_name,
        )
        existing = funcs_by_qual.get(qualname)
        if existing is None:
            descriptors.append(info)
            funcs_by_qual[qualname] = info
        elif is_definition and not existing.is_definition:
            # Replace the prototype with the definition, keeping declaration order.
            # A header prototype may carry the doc comment and default arguments
            # that the out-of-class definition omits.
            if not info.doc and existing.doc:
                info.doc = existing.doc
            existing_by_name = {p.name: p for p in existing.params}
            for param in info.params:
                proto = existing_by_name.get(param.name)
                if proto is not None and not proto.required:
                    param.required = False
            idx = next((i for i, item in enumerate(descriptors) if item is existing), None)
            if idx is not None:
                descriptors[idx] = info
            funcs_by_qual[qualname] = info
        elif is_definition and existing.is_definition:
            return
        else:
            return
        # Record method on its class.
        if "." in qualname:
            cls = qualname.rsplit(".", 1)[0]
            for ci in class_infos_by_key.values():
                if ci.qualname == cls:
                    if qualname not in ci.methods:
                        ci.methods.append(qualname)
                    break

    def _qualify_function(
        self,
        raw_name: str,
        ns: str,
        class_qual: str | None,
        in_class: bool,
        class_names: set[str],
    ) -> str | None:
        parts = raw_name.split("::")
        if len(parts) == 1:
            if in_class and class_qual:
                return f"{class_qual}.{raw_name}"
            return f"{ns}::{raw_name}" if ns else raw_name
        prefix = "::".join(parts[:-1])
        member = parts[-1]
        candidates = [prefix]
        if ns:
            candidates.append(f"{ns}::{prefix}")
        if in_class and class_qual and not prefix:
            candidates.append(class_qual)
        matched = next((c for c in candidates if c in class_names), None)
        if matched is not None:
            return f"{matched}.{member}"
        last_prefix = prefix.split("::")[-1]
        if last_prefix and last_prefix[:1].isupper():
            cls_qual = prefix
            if ns and not (prefix == ns or prefix.startswith(ns + "::")):
                cls_qual = f"{ns}::{prefix}"
            return f"{cls_qual}.{member}"
        if ns and not (raw_name == ns or raw_name.startswith(ns + "::")):
            return f"{ns}::{raw_name}"
        return raw_name

    @staticmethod
    def _build_ref_map(descriptors: list[_FuncInfo]) -> dict[str, str]:
        candidates: dict[str, list[str]] = {}
        for info in descriptors:
            full = _class_ref(info.qualname)
            parts = full.split("::")
            variants = [full]
            for start in range(1, len(parts)):
                variants.append("::".join(parts[start:]))
            for variant in variants:
                candidates.setdefault(_normalize_ref(variant), [])
                if info.qualname not in candidates[_normalize_ref(variant)]:
                    candidates[_normalize_ref(variant)].append(info.qualname)
        ref_map: dict[str, str] = {}
        for key, quals in candidates.items():
            if len(quals) == 1:
                ref_map[key] = quals[0]
        # Full references are always unambiguous because qualnames are unique.
        for info in descriptors:
            ref_map[_normalize_ref(_class_ref(info.qualname))] = info.qualname
        return ref_map

    # -- file-level listener / client collection ----------------------------

    def _collect_listener_uris(self, root) -> dict[str, str]:
        uris: dict[str, str] = {}
        for node in _walk(root):
            if node.type != "declaration":
                continue
            type_node = node.child_by_field_name("type")
            type_text = _normalize_space(_text(type_node)).lower()
            decl = node.child_by_field_name("declarator")
            if decl is None:
                continue
            name = ""
            url: str | None = None
            if "http_listener" in type_text:
                name = _declarator_identifier(decl)
                if decl.type == "init_declarator":
                    value = decl.child_by_field_name("value")
                    if value is not None and value.type in ("argument_list", "initializer_list"):
                        args = list(value.named_children)
                        url = self._literal_url(args[0]) if args else None
                    else:
                        url = self._literal_url(value)
                elif decl.type == "function_declarator":
                    params = decl.child_by_field_name("parameters")
                    args = list(params.named_children) if params is not None else []
                    url = self._literal_url(args[0]) if args else None
            elif "auto" in type_text and decl.type == "init_declarator":
                value = decl.child_by_field_name("value")
                if value is not None and value.type == "call_expression":
                    callee = _normalize_space(_text(value.child_by_field_name("function")))
                    args = _args(value)
                    if "http_listener" in callee or (
                        "make_shared" in callee and "http_listener" in _text(value)
                    ):
                        name = _declarator_identifier(decl.child_by_field_name("declarator"))
                        url = self._literal_url(args[0]) if args else None
            if name and url and ("http://" in url or "https://" in url):
                uris[name] = url
        return uris

    def _literal_url(self, node) -> str | None:
        if node is None:
            return None
        if node.type == "call_expression":
            args = _args(node)
            if args and _callee_last_name(node.child_by_field_name("function")) in ("U", "_T", "string"):
                return self._literal_url(args[0])
        value = _literal_string(node)
        return value

    def _collect_global_http_clients(self, root) -> dict[str, str]:
        clients: dict[str, str] = {}
        for node in _walk(root):
            if node.type != "declaration":
                continue
            type_node = node.child_by_field_name("type")
            type_text = _normalize_space(_text(type_node)).lower()
            if "http_client" not in type_text:
                continue
            decl = node.child_by_field_name("declarator")
            name = _declarator_identifier(decl) if decl is not None else ""
            if not name or decl is None:
                continue
            url: str | None = None
            if decl.type == "init_declarator":
                value = decl.child_by_field_name("value")
                if value is not None and value.type in ("argument_list", "initializer_list"):
                    args = list(value.named_children)
                    url = self._literal_url(args[0]) if args else None
                else:
                    url = self._literal_url(value)
            if url:
                clients[name] = url
        return clients

    # -- route extraction ---------------------------------------------------

    def _collect_routes(
        self,
        node,
        rel: str,
        ns: str,
        cls: str | None,
        class_infos_by_key: dict[tuple[int, int], _ClassInfo],
        descriptors: list[_FuncInfo],
        funcs_by_qual: dict[str, _FuncInfo],
        ref_map: dict[str, str],
        route_specs: list[_RouteSpec],
        synthetic_infos: list[_FuncInfo],
        synthetic_by_label: dict[str, _FuncInfo],
        listener_uris: dict[str, str],
    ) -> None:
        kind = node.type
        if kind == "namespace_definition":
            name = _namespace_name(node)
            body = node.child_by_field_name("body")
            new_ns = _join_ns(ns, name) if name else ns
            if body is not None:
                for child in body.named_children:
                    self._collect_routes(
                        child, rel, new_ns, None, class_infos_by_key, descriptors, funcs_by_qual, ref_map,
                        route_specs, synthetic_infos, synthetic_by_label, listener_uris,
                    )
            return
        if kind in ("class_specifier", "struct_specifier"):
            info = class_infos_by_key.get((node.start_byte, node.end_byte))
            qual = info.qualname if info is not None else None
            body = node.child_by_field_name("body")
            if body is not None:
                for child in body.named_children:
                    self._collect_routes(
                        child, rel, ns, qual, class_infos_by_key, descriptors, funcs_by_qual, ref_map,
                        route_specs, synthetic_infos, synthetic_by_label, listener_uris,
                    )
            return
        if kind == "function_definition":
            body = node.child_by_field_name("body")
            if body is not None:
                self._collect_routes(
                    body, rel, ns, cls, class_infos_by_key, descriptors, funcs_by_qual, ref_map,
                    route_specs, synthetic_infos, synthetic_by_label, listener_uris,
                )
            return
        if kind == "call_expression":
            if self._route_from_crow(
                node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label
            ):
                return
            if self._route_from_drogon(
                node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label
            ):
                return
            if self._route_from_pistache(
                node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label, descriptors
            ):
                return
            if self._route_from_cpprest(
                node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label, listener_uris
            ):
                return
        for child in node.named_children:
            self._collect_routes(
                child, rel, ns, cls, class_infos_by_key, descriptors, funcs_by_qual, ref_map,
                route_specs, synthetic_infos, synthetic_by_label, listener_uris,
            )

    def _resolve_ref(self, node_or_text, ns: str, cls: str | None, ref_map: dict[str, str], funcs_by_qual: dict[str, _FuncInfo]) -> str | None:
        raw = node_or_text if isinstance(node_or_text, str) else _text(node_or_text)
        raw = _normalize_space(raw).strip()
        while raw.startswith("&"):
            raw = raw[1:].strip()
        while raw.startswith("(") and raw.endswith(")") and raw.count("(") == 1:
            raw = raw[1:-1].strip()
        raw = _normalize_ref(raw)
        if not raw:
            return None
        candidates: list[str] = []
        if cls and "::" not in raw:
            candidates.append(f"{cls.replace('.', '::')}::{raw}")
        if ns and "::" in raw:
            candidates.append(f"{ns}::{raw}")
        candidates.append(raw)
        if ns and "::" not in raw:
            candidates.append(f"{ns}::{raw}")
        for candidate in candidates:
            ref = ref_map.get(_normalize_ref(candidate))
            if ref:
                return ref
        # Fallback: direct qualname match after converting :: to class separator.
        for candidate in candidates:
            if candidate in funcs_by_qual:
                return candidate
            dotted = candidate.replace("::", ".")
            if dotted in funcs_by_qual:
                return dotted
        return None

    def _make_synthetic(
        self,
        lambda_node,
        rel: str,
        ns: str,
        cls: str | None,
        method_label: str,
        path_label: str,
        synthetic_infos: list[_FuncInfo],
        synthetic_by_label: dict[str, _FuncInfo],
    ) -> _FuncInfo:
        base = f"<{method_label} {path_label}>"
        label = base
        counter = 2
        while label in synthetic_by_label:
            label = f"{base} #{counter}"
            counter += 1
        decl = lambda_node.child_by_field_name("declarator")
        params_node = decl.child_by_field_name("parameters") if decl is not None else None
        params = _parse_parameters(params_node)
        body = lambda_node.child_by_field_name("body")
        info = _FuncInfo(
            qualname=label,
            line=_line(lambda_node),
            end_line=_end_line(lambda_node),
            params=params,
            body=body,
            node=lambda_node,
            ns=ns,
            class_qual=cls,
            doc="",
            is_definition=True,
            synthetic=True,
            raw_ref=lambda_node.type,
        )
        synthetic_infos.append(info)
        synthetic_by_label[label] = info
        return info

    def _handler_node_key(
        self,
        handler_node,
        spec: _RouteSpec,
        rel: str,
        ns: str,
        cls: str | None,
        funcs_by_qual: dict[str, _FuncInfo],
        ref_map: dict[str, str],
    ) -> str | None:
        if handler_node is None:
            return None
        if handler_node.type == "lambda_expression":
            return None
        return self._resolve_ref(handler_node, ns, cls, ref_map, funcs_by_qual)

    def _route_from_crow(
        self, node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label
    ) -> bool:
        if node.type != "call_expression":
            return False
        outer_fn = node.child_by_field_name("function")
        if outer_fn is None or outer_fn.type != "call_expression":
            return False
        outer_args = _args(node)
        if not outer_args:
            return False
        methods: list[str] = []
        cur = outer_fn
        base_args = None
        while cur is not None and cur.type == "call_expression":
            fn = cur.child_by_field_name("function")
            if fn is None:
                break
            if fn.type == "identifier" and _text(fn) in ("CROW_ROUTE", "CROW_BP_ROUTE", "CROW_ROUTE_ASYNC"):
                base_args = _args(cur)
                break
            if fn.type == "field_expression":
                field = _text(fn.child_by_field_name("field"))
                if field == "methods":
                    for arg in _args(cur):
                        for verb in _methods_from_text(_text(arg)):
                            if verb not in methods:
                                methods.append(verb)
                    if not methods:
                        for arg in _args(cur):
                            literal = _literal_string(arg)
                            if literal:
                                verb = literal.upper()
                                if verb in HTTP_METHODS:
                                    methods.append(verb)
                    receiver = fn.child_by_field_name("argument")
                    cur = receiver if receiver is not None and receiver.type == "call_expression" else None
                    continue
            break
        if base_args is None or len(base_args) < 2:
            return False
        path_literal = _literal_string(base_args[1])
        if path_literal is None:
            return False
        handler_node = outer_args[-1]
        if not methods:
            methods = ["GET"]
        path = _normalize_cpp_path(path_literal)
        method_label = ",".join(methods)
        handler_qual = None
        synthetic = None
        if handler_node.type == "lambda_expression":
            synthetic = self._make_synthetic(
                handler_node, rel, ns, cls, method_label, path, synthetic_infos, synthetic_by_label
            )
            handler_qual = synthetic.qualname
        else:
            handler_qual = self._resolve_ref(handler_node, ns, cls, ref_map, funcs_by_qual)
        for method in methods:
            spec = _RouteSpec(
                framework="crow",
                handler_qual=handler_qual,
                handler_key=f"{rel}::{handler_qual}" if handler_qual else None,
                handler_node=handler_node,
                raw_ref=_normalize_space(_text(handler_node)),
                line=_line(node),
                method=method,
                path=path,
                middleware=[],
            )
            route_specs.append(spec)
        return True

    def _parse_drogon_constraints(self, args: list) -> tuple[list[str], list[str]]:
        methods: list[str] = []
        middleware: list[str] = []
        for arg in args:
            if arg.type in ("string_literal", "raw_string_literal", "concatenated_string", "user_defined_literal"):
                literal = _literal_string(arg)
                if literal:
                    if _is_disabled_filter(literal):
                        continue
                    middleware.append(literal)
                continue
            if arg.type == "initializer_list":
                sub_methods, sub_mw = self._parse_drogon_constraints(list(arg.named_children))
                for m in sub_methods:
                    if m not in methods:
                        methods.append(m)
                for mw in sub_mw:
                    if mw not in middleware:
                        middleware.append(mw)
                continue
            text = _text(arg)
            found_methods = _methods_from_text(text)
            if found_methods:
                for m in found_methods:
                    if m not in methods:
                        methods.append(m)
            else:
                cleaned = _normalize_space(text).lstrip("&")
                if cleaned and not cleaned.startswith("{"):
                    # Bare constraint identifier (a filter variable or flag).
                    if not _is_disabled_filter(cleaned):
                        middleware.append(cleaned)
        return methods, middleware

    def _route_from_drogon(
        self, node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label
    ) -> bool:
        fn = node.child_by_field_name("function")
        if fn is None:
            return False
        fn_text = _text(fn)
        args = _args(node)
        # Drogon registerHandler: app().registerHandler("/x", handler, {Get, "Filter"})
        if fn.type == "field_expression" and _text(fn.child_by_field_name("field")) == "registerHandler":
            if len(args) < 2:
                return False
            path_literal = _literal_string(args[0])
            if path_literal is None:
                return False
            handler_node = args[1]
            constraints = args[2:]
            methods, middleware = self._parse_drogon_constraints(constraints)
            if not methods:
                methods = ["GET"]
            path = _normalize_cpp_path(path_literal)
            handler_qual = None
            if handler_node.type == "lambda_expression":
                synthetic = self._make_synthetic(
                    handler_node, rel, ns, cls, ",".join(methods), path, synthetic_infos, synthetic_by_label
                )
                handler_qual = synthetic.qualname
            else:
                handler_qual = self._resolve_ref(handler_node, ns, cls, ref_map, funcs_by_qual)
            for method in methods:
                route_specs.append(
                    _RouteSpec(
                        framework="drogon",
                        handler_qual=handler_qual,
                        handler_key=f"{rel}::{handler_qual}" if handler_qual else None,
                        handler_node=handler_node,
                        raw_ref=_normalize_space(_text(handler_node)),
                        line=_line(node),
                        method=method,
                        path=path,
                        middleware=middleware,
                    )
                )
            return True
        macro = _normalize_space(fn_text)
        if macro == "PATH_ADD":
            return self._route_from_drogon_path_add(
                node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label
            )
        if macro not in ("ADD_METHOD_TO", "METHOD_ADD", "ADD_METHOD_VIA_REGEX") and not macro.endswith("::ADD_METHOD_TO"):
            return False
        if len(args) < 3:
            return False
        if macro.endswith("ADD_METHOD_VIA_REGEX"):
            return False
        handler_node = args[0]
        path_literal = _literal_string(args[1])
        if path_literal is None:
            return False
        methods, middleware = self._parse_drogon_constraints(args[2:])
        if not methods:
            methods = ["GET"]
        path = _normalize_cpp_path(path_literal)
        handler_qual = None
        if handler_node.type == "lambda_expression":
            synthetic = self._make_synthetic(
                handler_node, rel, ns, cls, ",".join(methods), path, synthetic_infos, synthetic_by_label
            )
            handler_qual = synthetic.qualname
        else:
            handler_qual = self._resolve_ref(handler_node, ns, cls, ref_map, funcs_by_qual)
        for method in methods:
            route_specs.append(
                _RouteSpec(
                    framework="drogon",
                    handler_qual=handler_qual,
                    handler_key=f"{rel}::{handler_qual}" if handler_qual else None,
                    handler_node=handler_node,
                    raw_ref=_normalize_space(_text(handler_node)),
                    line=_line(node),
                    method=method,
                    path=path,
                    middleware=middleware,
                )
            )
        return True

    def _route_from_drogon_path_add(
        self, node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label
    ) -> bool:
        fn = node.child_by_field_name("function")
        if fn is None or _normalize_space(_text(fn)) != "PATH_ADD":
            return False
        args = _args(node)
        if not args:
            return False
        path_literal = _literal_string(args[0])
        if path_literal is None:
            return False
        methods, middleware = self._parse_drogon_constraints(args[1:])
        if not methods:
            methods = ["GET"]
        path = _normalize_cpp_path(path_literal)
        if cls:
            handler_qual = f"{cls}.asyncHandleHttpRequest"
        else:
            handler_qual = "asyncHandleHttpRequest"
        for method in methods:
            route_specs.append(
                _RouteSpec(
                    framework="drogon",
                    handler_qual=handler_qual,
                    handler_key=f"{rel}::{handler_qual}",
                    handler_node=None,
                    raw_ref=handler_qual,
                    line=_line(node),
                    method=method,
                    path=path,
                    middleware=middleware,
                )
            )
        return True

    def _route_from_pistache(
        self, node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label, descriptors
    ) -> bool:
        fn = node.child_by_field_name("function")
        if fn is None:
            return False
        args = _args(node)
        # Routes::Get(router, "/x", handler) and qualified spellings.
        if fn.type in ("qualified_identifier", "identifier"):
            full = _normalize_ref(_text(fn))
            match = re.search(r"(?:^|::)(?:Routes)::(Get|Post|Put|Patch|Delete|Head|Options)$", full)
            if match:
                if len(args) < 3:
                    return False
                path_literal = _literal_string(args[1])
                if path_literal is None or not path_literal.startswith("/"):
                    return False
                method = _PISTACHE_ROUTES[match.group(1).lower()]
                handler_node = args[2]
                path = _normalize_cpp_path(path_literal)
                handler_qual = None
                if handler_node.type == "lambda_expression":
                    synthetic = self._make_synthetic(
                        handler_node, rel, ns, cls, method, path, synthetic_infos, synthetic_by_label
                    )
                    handler_qual = synthetic.qualname
                else:
                    handler_qual = self._resolve_ref(handler_node, ns, cls, ref_map, funcs_by_qual)
                route_specs.append(
                    _RouteSpec(
                        framework="pistache",
                        handler_qual=handler_qual,
                        handler_key=f"{rel}::{handler_qual}" if handler_qual else None,
                        handler_node=handler_node,
                        raw_ref=_normalize_space(_text(handler_node)),
                        line=_line(node),
                        method=method,
                        path=path,
                    )
                )
                return True
        if fn.type == "field_expression":
            method_name = _text(fn.child_by_field_name("field"))
            receiver = fn.child_by_field_name("argument")
            receiver_text = _normalize_space(_text(receiver))
            if method_name == "addRoute" and len(args) >= 3:
                method = _parse_verb_text(_text(args[0]))
                path_literal = _literal_string(args[1])
                if method and path_literal and path_literal.startswith("/") and _looks_like_pistache_router(receiver_text, descriptors):
                    handler_node = args[2]
                    path = _normalize_cpp_path(path_literal)
                    handler_qual = None
                    if handler_node.type == "lambda_expression":
                        synthetic = self._make_synthetic(
                            handler_node, rel, ns, cls, method, path, synthetic_infos, synthetic_by_label
                        )
                        handler_qual = synthetic.qualname
                    else:
                        handler_qual = self._resolve_ref(handler_node, ns, cls, ref_map, funcs_by_qual)
                    route_specs.append(
                        _RouteSpec(
                            framework="pistache",
                            handler_qual=handler_qual,
                            handler_key=f"{rel}::{handler_qual}" if handler_qual else None,
                            handler_node=handler_node,
                            raw_ref=_normalize_space(_text(handler_node)),
                            line=_line(node),
                            method=method,
                            path=path,
                        )
                    )
                    return True
            if method_name in _PISTACHE_VERBS and len(args) >= 2:
                path_literal = _literal_string(args[0])
                if path_literal is None or not path_literal.startswith("/"):
                    return False
                if not _looks_like_pistache_router(receiver_text, descriptors):
                    return False
                handler_node = args[-1]
                if handler_node.type not in ("lambda_expression", "identifier", "qualified_identifier", "pointer_expression", "unary_expression", "field_expression", "call_expression"):
                    return False
                method = _PISTACHE_VERBS[method_name]
                path = _normalize_cpp_path(path_literal)
                handler_qual = None
                if handler_node.type == "lambda_expression":
                    synthetic = self._make_synthetic(
                        handler_node, rel, ns, cls, method, path, synthetic_infos, synthetic_by_label
                    )
                    handler_qual = synthetic.qualname
                else:
                    handler_qual = self._resolve_ref(handler_node, ns, cls, ref_map, funcs_by_qual)
                route_specs.append(
                    _RouteSpec(
                        framework="pistache",
                        handler_qual=handler_qual,
                        handler_key=f"{rel}::{handler_qual}" if handler_qual else None,
                        handler_node=handler_node,
                        raw_ref=_normalize_space(_text(handler_node)),
                        line=_line(node),
                        method=method,
                        path=path,
                    )
                )
                return True
        return False

    def _route_from_cpprest(
        self, node, rel, ns, cls, funcs_by_qual, ref_map, route_specs, synthetic_infos, synthetic_by_label, listener_uris
    ) -> bool:
        fn = node.child_by_field_name("function")
        if fn is None or fn.type != "field_expression":
            return False
        if _text(fn.child_by_field_name("field")) != "support":
            return False
        args = _args(node)
        if len(args) < 2:
            return False
        receiver = fn.child_by_field_name("argument")
        receiver_text = _normalize_space(_text(receiver))
        root = _root_identifier(receiver) or receiver_text.split(".")[-1].split("->")[-1]
        uri = listener_uris.get(receiver_text) or listener_uris.get(root)
        if uri is None and receiver is not None and receiver.type == "call_expression":
            uri = self._literal_url(receiver)
        if not uri:
            return False
        parsed_uri = urlparse(uri)
        path = parsed_uri.path or "/"
        if not path.startswith("/"):
            path = "/" + path
        methods = _http_methods_from_expr(args[0])
        if not methods:
            return False
        handler_node = args[-1]
        path = _normalize_cpp_path(path)
        handler_qual = None
        if handler_node.type == "lambda_expression":
            synthetic = self._make_synthetic(
                handler_node, rel, ns, cls, ",".join(methods), path, synthetic_infos, synthetic_by_label
            )
            handler_qual = synthetic.qualname
        else:
            handler_qual = self._resolve_ref(handler_node, ns, cls, ref_map, funcs_by_qual)
        for method in methods:
            route_specs.append(
                _RouteSpec(
                    framework="cpprestsdk",
                    handler_qual=handler_qual,
                    handler_key=f"{rel}::{handler_qual}" if handler_qual else None,
                    handler_node=handler_node,
                    raw_ref=_normalize_space(_text(handler_node)),
                    line=_line(node),
                    method=method,
                    path=path,
                )
            )
        return True

    def _collect_beast_routes(self, root, rel, descriptors, route_specs) -> None:
        source_text = _text(root).lower()
        if "beast" not in source_text and "http::request" not in source_text:
            return
        for info in descriptors:
            if not info.is_definition or info.synthetic and info.body is None:
                continue
            if info.synthetic:
                continue
            if not self._has_beast_request_param(info.params):
                continue
            scanner = _FuncScanner(
                self, info, {}, {}, set(), {}, set(), set()
            )
            if info.body is not None:
                scanner._scan_node(info.body)
            paths = scanner._beast_targets
            methods = sorted(set(scanner.http_methods))
            if scanner._beast_route_pairs:
                for raw_path, method, target_line in scanner._beast_route_pairs:
                    route_specs.append(
                        _RouteSpec(
                            framework="boost-beast",
                            handler_qual=info.qualname,
                            handler_key=f"{rel}::{info.qualname}",
                            handler_node=info.node,
                            raw_ref=info.raw_ref,
                            line=target_line,
                            method=method,
                            path=_normalize_cpp_path(raw_path),
                        )
                    )
            elif paths:
                for raw_path, target_line in paths:
                    path = _normalize_cpp_path(raw_path)
                    use_methods = methods or ["GET"]
                    for method in use_methods:
                        route_specs.append(
                            _RouteSpec(
                                framework="boost-beast",
                                handler_qual=info.qualname,
                                handler_key=f"{rel}::{info.qualname}",
                                handler_node=info.node,
                                raw_ref=info.raw_ref,
                                line=target_line,
                                method=method,
                                path=path,
                            )
                        )
            elif methods:
                for method in methods:
                    route_specs.append(
                        _RouteSpec(
                            framework="boost-beast",
                            handler_qual=info.qualname,
                            handler_key=f"{rel}::{info.qualname}",
                            handler_node=info.node,
                            raw_ref=info.raw_ref,
                            line=info.line,
                            method=method,
                            path="/",
                        )
                    )

    @staticmethod
    def _has_beast_request_param(params: list[Param]) -> bool:
        for param in params:
            ptype = (param.type or "").lower()
            if "beast::http::request" in ptype or "beast::http::request" in ptype.replace(" ", ""):
                return True
            if re.search(r"(?:^|[^_\w])http::request\b", ptype) and "request" in ptype:
                return True
        return False


def _namespace_name(node) -> str:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return ""
    return _text(name_node).strip()


def _is_disabled_filter(name: str) -> bool:
    cleaned = name.strip().lstrip("&").strip()
    return cleaned in ("Get", "Post", "Put", "Patch", "Delete", "Head", "Options", "drogon::Get", "drogon::Post")


def _looks_like_pistache_router(receiver_text: str, descriptors: list[_FuncInfo]) -> bool:
    if re.search(r"(?:router|routes|route|server|endpoint|app)", receiver_text, re.I):
        return True
    # The caller can also be told by the file containing Pistache includes.
    for info in descriptors:
        _ = info
    return False


def _http_methods_from_expr(node) -> list[str]:
    text = _text(node)
    methods: list[str] = []
    for match in re.finditer(r"(?:methods|method)\s*::\s*([A-Za-z_]+)", text):
        token = match.group(1).upper()
        if token == "DEL":
            token = "DELETE"
        if token in HTTP_METHODS and token not in methods:
            methods.append(token)
    if not methods:
        for match in re.finditer(r"\b(GET|POST|PUT|PATCH|DELETE|DEL|HEAD|OPTIONS)\b", text):
            token = match.group(1).upper()
            if token == "DEL":
                token = "DELETE"
            if token in HTTP_METHODS and token not in methods:
                methods.append(token)
    return methods
