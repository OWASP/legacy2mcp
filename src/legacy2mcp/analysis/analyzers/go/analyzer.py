"""Conservative, syntax-only Go analysis using Tree-sitter.

The analyzer never invokes the Go toolchain. Dynamic values are left unresolved;
receiver calls are qualified only when a local declaration establishes the type.
"""

from __future__ import annotations

import re
from typing import Any

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import Class, EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_go
except ImportError:  # pragma: no cover
    tree_sitter = None
    tree_sitter_go = None


def available() -> bool:
    return tree_sitter is not None and tree_sitter_go is not None


def _txt(n: Any) -> str:
    return n.text.decode("utf-8", errors="replace") if n is not None else ""


def _children(n: Any, typ: str) -> list[Any]:
    return [c for c in n.named_children if c.type == typ]


def _field(n: Any, name: str) -> Any | None:
    try:
        return n.child_by_field_name(name)
    except (AttributeError, TypeError):
        return None


def _calls(root: Any) -> list[Any]:
    out, stack = [], [root]
    while stack:
        n = stack.pop()
        if n.type == "func_literal":
            parent = n.parent
            # A literal's body belongs to its enclosing function only when the
            # literal is invoked immediately. Deferred and stored closures are
            # intentionally left to their own (unmodeled) execution context.
            if (
                parent is None
                or parent.type != "call_expression"
                or _field(parent, "function") != n
            ):
                continue
            ancestor = parent.parent
            if ancestor is not None and ancestor.type == "defer_statement":
                continue
        if n.type == "call_expression":
            out.append(n)
        stack.extend(reversed(n.named_children))
    return sorted(out, key=lambda n: n.start_byte)


def _walk(root: Any) -> list[Any]:
    out, stack = [], [root]
    while stack:
        node = stack.pop()
        out.append(node)
        stack.extend(reversed(node.named_children))
    return out


def _expr_name(n: Any) -> str:
    if n is None:
        return ""
    if n.type in ("identifier", "type_identifier", "field_identifier"):
        return _txt(n)
    if n.type == "selector_expression":
        return f"{_expr_name(_field(n, 'operand'))}.{_expr_name(_field(n, 'field'))}"
    return _txt(n).strip()


def _string(n: Any) -> str | None:
    raw = _txt(n)
    if len(raw) > 1 and raw[0] in ('"', "`") and raw[-1] == raw[0]:
        return raw[1:-1]
    return None


def _type(n: Any) -> str:
    return _txt(n).strip().lstrip("*")


def _is_framework_plumbing_type(type_name: str, imports: dict[str, str]) -> bool:
    """Match only known handler plumbing types, not application name suffixes."""
    package, dot, name = type_name.rpartition(".")
    if not dot:
        return False
    import_path = imports.get(package, "")
    if name == "Context" and import_path == "github.com/gin-gonic/gin":
        return True
    if name in {"Request", "ResponseWriter"} and import_path == "net/http":
        return True
    return False


def _is_gin_receiver(type_name: str | None, imports: dict[str, str]) -> bool:
    if not type_name:
        return False
    package, dot, name = type_name.rpartition(".")
    return bool(
        dot
        and name in {"Engine", "RouterGroup"}
        and imports.get(package) == "github.com/gin-gonic/gin"
    )


def _gin_constructor_type(expression: Any, imports: dict[str, str]) -> str | None:
    if expression is None or expression.type != "call_expression":
        return None
    function = _field(expression, "function")
    if function is None or function.type != "selector_expression":
        return None
    package = _expr_name(_field(function, "operand"))
    method = _expr_name(_field(function, "field"))
    if imports.get(package) == "github.com/gin-gonic/gin" and method in {"Default", "New"}:
        return f"{package}.Engine"
    return None


def _known_constructor_type(expression: Any, imports: dict[str, str]) -> str | None:
    gin_type = _gin_constructor_type(expression, imports)
    if gin_type:
        return gin_type
    if expression is None or expression.type != "call_expression":
        return None
    function = _field(expression, "function")
    if function is None or function.type != "selector_expression":
        return None
    package = _expr_name(_field(function, "operand"))
    method = _expr_name(_field(function, "field"))
    if imports.get(package) == "net/http" and method == "NewServeMux":
        return f"{package}.ServeMux"
    return None


def _params(node: Any, imports: dict[str, str]) -> list[Param]:
    out: list[Param] = []
    plist = _field(node, "parameters")
    if plist is None:
        plist = next((c for c in node.named_children if c.type == "parameter_list"), None)
    if plist is None:
        return out
    for p in plist.named_children:
        if p.type != "parameter_declaration":
            continue
        typ = _field(p, "type")
        names = _names_before_type(p)
        raw_type = _type(typ)
        if _is_framework_plumbing_type(raw_type, imports):
            continue
        if not names:
            out.append(Param(name=_txt(typ) or "arg", type=raw_type, required=False))
        else:
            for name in names:
                out.append(Param(name=_txt(name), type=raw_type, required=False))
    return out


def _join(prefix: str, route: str) -> str:
    return "/" + "/".join(x.strip("/") for x in (prefix, route) if x.strip("/"))


def _auth_name(name: str) -> bool:
    low = name.lower()
    return any(x in low for x in ("auth", "jwt", "token", "session", "permission", "verifyuser"))


def _gin_context_receivers(function_node: Any, imports: dict[str, str]) -> set[str]:
    receivers: set[str] = set()
    for parameter_list in _children(function_node, "parameter_list"):
        for parameter in _children(parameter_list, "parameter_declaration"):
            type_node = _field(parameter, "type")
            if type_node is None or not _is_framework_plumbing_type(_type(type_node), imports):
                continue
            _, _, type_name = _type(type_node).rpartition(".")
            if type_name == "Context":
                receivers.update(_txt(name) for name in _names_before_type(parameter))
    return receivers


def _request_receivers(function_node: Any, imports: dict[str, str]) -> set[str]:
    receivers: set[str] = set()
    for parameter_list in _children(function_node, "parameter_list"):
        for parameter in _children(parameter_list, "parameter_declaration"):
            type_node = _field(parameter, "type")
            if type_node is None:
                continue
            raw = _type(type_node)
            package, dot, name = raw.rpartition(".")
            if (
                dot
                and name == "Request"
                and imports.get(package) == "net/http"
                and _txt(type_node).strip().startswith("*")
            ):
                receivers.update(_txt(n) for n in _names_before_type(parameter))
    return receivers


def _input_params(
    body: Any,
    gin_context_receivers: set[str] | None = None,
    http_request_receivers: set[str] | None = None,
    imports: dict[str, str] | None = None,
) -> list[Param]:
    methods = {
        "Param": "path",
        "Query": "query",
        "DefaultQuery": "query",
        "PostForm": "form",
        "DefaultPostForm": "form",
        "GetHeader": "header",
    }
    found: dict[tuple[str, str], Param] = {}
    http_request_receivers = http_request_receivers or set()
    imports = imports or {}
    for call in _calls(body):
        function = _field(call, "function")
        if function is None or function.type != "selector_expression":
            continue
        receiver = _expr_name(_field(function, "operand"))
        method = _expr_name(_field(function, "field"))
        args = _field(call, "arguments")
        args = args.named_children if args is not None else []
        if receiver in (gin_context_receivers or set()) and method in methods and args:
            name = _string(args[0])
            if name is not None:
                location = methods[method]
                found[(location, name)] = Param(name, location=location, required=False)
        elif receiver in (gin_context_receivers or set()) and method in {
            "ShouldBindJSON",
            "BindJSON",
        }:
            found[("body", "body")] = Param("body", "json", required=False, location="body")
        elif receiver in http_request_receivers and method == "PathValue" and args:
            name = _string(args[0])
            if name is not None:
                found[("path", name)] = Param(name, location="path", required=False)
        elif (
            receiver in http_request_receivers and method in {"FormValue", "PostFormValue"} and args
        ):
            name = _string(args[0])
            if name is not None:
                found[("form", name)] = Param(name, location="form", required=False)
        elif method == "Get" and args:
            name = _string(args[0])
            operand = _field(function, "operand")
            if name is not None and operand is not None:
                if operand.type == "selector_expression":
                    field_name = _expr_name(_field(operand, "field"))
                    root_name = _expr_name(_field(operand, "operand"))
                else:
                    field_name = ""
                    root_name = ""
                if root_name in http_request_receivers and field_name == "Header":
                    found[("header", name)] = Param(name, location="header", required=False)
                elif operand.type == "call_expression":
                    query_function = _field(operand, "function")
                    query_receiver = (
                        _field(query_function, "operand") if query_function is not None else None
                    )
                    if (
                        _expr_name(_field(query_function, "field")) == "Query"
                        and query_receiver is not None
                        and query_receiver.type == "selector_expression"
                        and _expr_name(_field(query_receiver, "field")) == "URL"
                        and _expr_name(_field(query_receiver, "operand")) in http_request_receivers
                    ):
                        found[("query", name)] = Param(name, location="query", required=False)
        # Count JSON input only when Decode is invoked on the exact result of
        # encoding/json.NewDecoder(request.Body).
        if method == "Decode":
            decoder = _field(function, "operand")
            decoder_function = (
                _field(decoder, "function")
                if decoder is not None and decoder.type == "call_expression"
                else None
            )
            decoder_args_node = (
                _field(decoder, "arguments")
                if decoder is not None and decoder.type == "call_expression"
                else None
            )
            decoder_args = decoder_args_node.named_children if decoder_args_node is not None else []
            decoder_name = _expr_name(decoder_function)
            is_json_decoder = any(
                path == "encoding/json" and decoder_name == f"{alias}.NewDecoder"
                for alias, path in imports.items()
            )
            if is_json_decoder and decoder_args:
                body_arg = decoder_args[0]
                if (
                    body_arg.type == "selector_expression"
                    and _expr_name(_field(body_arg, "field")) == "Body"
                    and _expr_name(_field(body_arg, "operand")) in http_request_receivers
                ):
                    found[("body", "body")] = Param("body", "json", required=False, location="body")
    return list(found.values())


def _expressions(node: Any) -> list[Any]:
    if node is None:
        return []
    return node.named_children if node.type == "expression_list" else [node]


def _declared_names(node: Any) -> list[Any]:
    if node is None:
        return []
    return node.named_children if node.type in {"identifier_list", "expression_list"} else [node]


def _names_before_type(node: Any) -> list[Any]:
    """Go's grammar exposes the first name as a field and later names as siblings."""
    boundary = _field(node, "type") or _field(node, "value")
    names = []
    for child in node.named_children:
        if boundary is not None and child == boundary:
            break
        if child.type == "identifier":
            names.append(child)
    return names


def _composite(node: Any) -> Any | None:
    while (
        node is not None
        and node.type in {"unary_expression", "parenthesized_expression"}
        and node.named_children
    ):
        node = node.named_children[-1]
    return node if node is not None and node.type == "composite_literal" else None


def _composite_type(node: Any) -> str | None:
    literal = _composite(node)
    type_node = _field(literal, "type") if literal is not None else None
    return _type(type_node) if type_node is not None else None


def _scope_for(node: Any, body: Any) -> tuple[int, int]:
    parent = node.parent
    while parent is not None and parent != body:
        if parent.type in {
            "block",
            "for_statement",
            "if_statement",
            "expression_switch_statement",
            "type_switch_statement",
            "select_statement",
            "expression_case",
            "type_case",
            "communication_case",
        }:
            return parent.start_byte, parent.end_byte
        parent = parent.parent
    return body.start_byte, body.end_byte


def _cobra_type(node: Any, imports: dict[str, str]) -> bool:
    name = _txt(node).strip().lstrip("*")
    package, dot, typename = name.rpartition(".")
    return bool(dot and typename == "Command" and imports.get(package) == "github.com/spf13/cobra")


def _cobra_fields(literal: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    value = _field(literal, "body")
    if value is None:
        return fields
    for pair in _children(value, "keyed_element"):
        key, val = _field(pair, "key"), _field(pair, "value")
        if key is None or val is None:
            continue
        key_name = _txt(key.named_children[0]) if key.named_children else _txt(key)
        if key_name not in {"Use", "Short", "Long", "Run", "RunE"} or not val.named_children:
            continue
        expression = val.named_children[0]
        if key_name in {"Use", "Short", "Long"}:
            static_value = _string(expression)
            if static_value is not None:
                fields[key_name] = static_value
        else:
            fields[key_name] = (
                _expr_name(expression)
                if expression.type in {"identifier", "selector_expression"}
                else _txt(expression)
            )
    return fields


class GoAnalyzer:
    languages = ("go",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        path = source.rel
        line_count = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        mod = Module(path=path, language="go", name=path.rsplit(".", 1)[0], lines=line_count)
        result = FileResult(module=mod)
        if tree_sitter is None:
            mod.parse_error = "tree-sitter-go is not installed"
            return result
        try:
            parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_go.language()))
            tree = parser.parse(text.encode())
            root = tree.root_node
        except Exception as exc:  # per-file isolation
            mod.parse_error = f"Go parse failed: {exc}"
            return result
        if root.has_error:
            mod.parse_error = "Go source contains syntax errors"
        package = next(iter(_children(root, "package_clause")), None)
        package_name = (
            _txt(package.named_children[-1]) if package and package.named_children else ""
        )
        mod.name = package_name or mod.name
        # Imports preserve aliases as local names and full import paths as values.
        for imp in _children(root, "import_declaration"):
            for spec in [c for c in _walk(imp) if c.type == "import_spec"]:
                vals = [c for c in spec.named_children]
                if not vals:
                    continue
                target = _string(vals[-1]) or _txt(vals[-1]).strip('"')
                alias = (
                    _txt(vals[0])
                    if len(vals) > 1 and vals[0].type == "package_identifier"
                    else target.rsplit("/", 1)[-1]
                )
                if alias != "_" and alias != ".":
                    mod.imports[alias] = target

        functions: dict[str, Function] = {}
        function_nodes: list[tuple[Any, str, str]] = []
        global_types: dict[str, str] = {}
        for declaration in _children(root, "var_declaration"):
            for spec in _children(declaration, "var_spec"):
                type_node = _field(spec, "type")
                names = _names_before_type(spec)
                values = _expressions(_field(spec, "value"))
                if type_node is not None:
                    for name_node in names:
                        if name_node.type == "identifier":
                            global_types[_txt(name_node)] = _type(type_node)
                elif len(names) == len(values):
                    for name_node, value in zip(names, values):
                        inferred = _composite_type(value) or _known_constructor_type(
                            value, mod.imports
                        )
                        if inferred:
                            global_types[_txt(name_node)] = inferred
        for decl in root.named_children:
            if decl.type == "type_declaration":
                for spec in _children(decl, "type_spec"):
                    name = _txt(_field(spec, "name"))
                    typ = _field(spec, "type")
                    if typ is not None and typ.type == "struct_type":
                        mod.classes.append(Class(name=name, line=decl.start_point[0] + 1))
            if decl.type not in ("function_declaration", "method_declaration"):
                continue
            name = _txt(_field(decl, "name"))
            recv = _field(decl, "receiver")
            rtype = ""
            if recv is not None:
                p = next(
                    (x for x in recv.named_children if x.type == "parameter_declaration"), None
                )
                t = _field(p, "type") if p else None
                rtype = _type(t)
                rtype = rtype.rsplit(".", 1)[-1]
                name = f"{rtype}.{name}"
            params = _params(decl, mod.imports)
            body = _field(decl, "body")
            fn = Function(
                qualname=name,
                line=decl.start_point[0] + 1,
                end_line=decl.end_point[0] + 1,
                params=params,
                docstring="",
            )
            functions[name] = fn
            function_nodes.append((decl, name, rtype))
            if rtype:
                c = next((x for x in mod.classes if x.name == rtype), None)
                if c and name.rsplit(".", 1)[-1] not in c.methods:
                    c.methods.append(name.rsplit(".", 1)[-1])

        route_entries: list[EntryPoint] = []
        local_bindings_by_function: dict[
            str, dict[str, list[tuple[str | None, int, int, int]]]
        ] = {}
        function_name_by_start = {decl.start_byte: name for decl, name, _ in function_nodes}
        for decl, fname, rtype in function_nodes:
            fn = functions[fname]
            body = _field(decl, "body")
            if body is None:
                continue
            router_prefix: dict[str, str] = {}
            router_auth: dict[str, list[str]] = {}
            local_bindings: dict[str, list[tuple[str | None, int, int, int]]] = {}

            def bind(
                name_node: Any,
                type_name: str | None,
                declaration: Any,
                scope: tuple[int, int] | None = None,
            ) -> None:
                if name_node is None or name_node.type != "identifier" or _txt(name_node) == "_":
                    return
                begin, end = scope or _scope_for(declaration, body)
                visible_from = declaration.start_byte
                local_bindings.setdefault(_txt(name_node), []).append(
                    (type_name, begin, visible_from, end)
                )

            def type_at(name: str, call: Any) -> tuple[bool, str | None]:
                candidates = [
                    binding
                    for binding in local_bindings.get(name, [])
                    if binding[1] <= binding[2] <= call.start_byte < binding[3]
                ]
                if not candidates:
                    return False, None
                return True, max(
                    candidates, key=lambda binding: (-(binding[3] - binding[1]), binding[2])
                )[0]

            receiver = _field(decl, "receiver")
            if receiver is not None:
                receiver_param = next(
                    (p for p in receiver.named_children if p.type == "parameter_declaration"), None
                )
                receiver_name = (
                    _field(receiver_param, "name") if receiver_param is not None else None
                )
                if receiver_name is not None and rtype:
                    bind(receiver_name, rtype, body, (body.start_byte, body.end_byte))
            # Keep declaration-to-expression associations and lexical scopes.
            stack = [body]
            while stack:
                node = stack.pop()
                if node.type in {"var_spec", "short_var_declaration"}:
                    names_node = (
                        _field(node, "name") if node.type == "var_spec" else _field(node, "left")
                    )
                    values_node = (
                        _field(node, "value") if node.type == "var_spec" else _field(node, "right")
                    )
                    names = (
                        _names_before_type(node)
                        if node.type == "var_spec"
                        else _declared_names(names_node)
                    )
                    values = _expressions(values_node)
                    explicit_type = _field(node, "type") if node.type == "var_spec" else None
                    if explicit_type is not None:
                        type_name = _type(explicit_type)
                        for name_node in names:
                            bind(name_node, type_name, node)
                    elif len(names) == len(values):
                        for name_node, value in zip(names, values):
                            inferred_type = _composite_type(value) or _gin_constructor_type(
                                value, mod.imports
                            )
                            bind(name_node, inferred_type, node)
                    else:
                        for name_node in names:
                            bind(name_node, None, node)
                stack.extend(node.named_children)
            for p in decl.named_children:
                if p.type == "parameter_list":
                    for pd in _children(p, "parameter_declaration"):
                        tn = _field(pd, "type")
                        if tn is not None:
                            parameter_type = _type(tn)
                            scope = (body.start_byte, body.end_byte)
                            for nm in _names_before_type(pd):
                                bind(nm, parameter_type, body, scope)
            local_bindings_by_function[fname] = local_bindings
            calls = _calls(body)
            for c in calls:
                callee = _expr_name(_field(c, "function"))
                if not callee:
                    continue
                source_callee = callee
                args = _field(c, "arguments")
                arg_nodes = args.named_children if args else []
                line = c.start_point[0] + 1
                fn.calls.append(callee)
                # Static receiver type: local := &Type{} / Type{} or var local Type.
                if "." in callee:
                    recv, method = callee.rsplit(".", 1)
                    local_found, receiver_type = type_at(recv, c)
                    if not local_found:
                        receiver_type = global_types.get(recv)
                    if receiver_type:
                        callee = f"{receiver_type.rsplit('.', 1)[-1]}.{method}"
                    elif not local_found and recv in mod.imports:
                        callee = f"{mod.imports[recv]}.{method}"
                fn.calls[-1] = callee
                fn.call_sites[callee] = min(fn.call_sites.get(callee, line), line)
                last = callee.rsplit(".", 1)[-1]
                effect: SideEffect | None = None
                call_receiver = source_callee.rsplit(".", 1)[0] if "." in source_callee else ""
                has_local_receiver, call_receiver_type = type_at(call_receiver, c)
                if not has_local_receiver:
                    call_receiver_type = global_types.get(call_receiver)
                type_package, type_dot, type_name = (call_receiver_type or "").rpartition(".")
                type_import = mod.imports.get(type_package, "")
                is_gin_router = (
                    _is_gin_receiver(call_receiver_type, mod.imports)
                    or call_receiver in router_prefix
                )
                is_sql_receiver = bool(
                    type_dot and type_name in {"DB", "Tx"} and type_import == "database/sql"
                )
                is_gorm_receiver = bool(
                    type_dot and type_name == "DB" and type_import == "gorm.io/gorm"
                )
                payment_name = re.sub(r"[^a-z]", "", last.lower())
                payment_read = payment_name.startswith(
                    (
                        "get",
                        "list",
                        "find",
                        "search",
                        "retrieve",
                        "lookup",
                        "fetch",
                        "read",
                        "count",
                        "check",
                        "is",
                    )
                )
                payment_mutation = payment_name in {
                    "refund",
                    "processrefund",
                    "createrefund",
                    "cancelrefund",
                    "capturerefund",
                    "charge",
                    "createcharge",
                    "capture",
                    "confirm",
                    "cancel",
                    "createpaymentintent",
                    "confirmpaymentintent",
                    "capturepaymentintent",
                    "cancelpaymentintent",
                    "updatepaymentintent",
                    "refundpaymentintent",
                }
                receiver_root = call_receiver.split(".", 1)[0]
                receiver_import = mod.imports.get(receiver_root, "")
                payment_evidence = any(
                    token in (type_name + " " + type_import + " " + receiver_import).lower()
                    for token in ("payment", "stripe", "billing", "refund", "order")
                )
                if is_sql_receiver and last in {
                    "Query",
                    "QueryContext",
                    "QueryRow",
                    "QueryRowContext",
                    "Exec",
                    "ExecContext",
                }:
                    sql_arg_index = 1 if last.endswith("Context") else 0
                    sql = _string(arg_nodes[sql_arg_index]) if len(arg_nodes) > sql_arg_index else None
                    parsed_sql = sql_effect(sql) if sql is not None else None
                    if parsed_sql is None:
                        effect = SideEffect("db", "unknown", callee, line, "", last)
                    else:
                        op, detail, verb = parsed_sql
                        effect = SideEffect("db", op, callee, line, detail, verb)
                elif is_gorm_receiver and last in {"Find", "First"}:
                    effect = SideEffect("db", "read", callee, line, "", last)
                elif is_gorm_receiver and last in {"Create", "Save", "Updates", "Delete"}:
                    effect = SideEffect("db", "write", callee, line, "", last)
                elif callee in {"os/exec.Command", "os/exec.CommandContext", "syscall.Exec", "os.StartProcess"}:
                    # Running another program. Any argument that isn't a string
                    # literal makes the command dynamic, so high-risk.
                    skip = 1 if callee.endswith("Context") else 0
                    command = [_string(a) for a in arg_nodes[skip:]]
                    literal = bool(command) and callee.startswith("os/exec.") and None not in command
                    effect = SideEffect(
                        "process",
                        "write",
                        callee,
                        line,
                        " ".join(command)[:120] if literal else "",
                        last if literal else "dynamic",
                    )
                elif payment_mutation and not payment_read and payment_evidence:
                    effect = SideEffect("payment", "write", callee, line, "payment", last)
                elif callee.startswith("net/http.") and last in {"Get", "Post"}:
                    target = next((_string(a) for a in arg_nodes if _string(a) is not None), "")
                    effect = SideEffect(
                        "http_out",
                        "write" if last == "Post" else "read",
                        callee,
                        line,
                        target or "",
                        last,
                    )
                elif last == "Do" and type_name == "Client" and type_import == "net/http":
                    effect = SideEffect("http_out", "write", callee, line, "", last)
                elif _auth_name(last):
                    effect = SideEffect("auth", "read", callee, line, "", last)
                if effect:
                    fn.side_effects.append(effect)
                if is_gin_router and last == "Group" and arg_nodes:
                    route_group = _txt(_field(c, "function")).split(".", 1)[0]
                    prefix = _string(arg_nodes[0]) or ""
                    value = _join(router_prefix.get(route_group, ""), prefix)
                    parent = c.parent
                    while parent is not None and parent.type not in (
                        "short_var_declaration",
                        "var_spec",
                    ):
                        parent = parent.parent
                    lhs = (
                        _field(parent, "left")
                        if parent and parent.type == "short_var_declaration"
                        else _field(parent, "name")
                        if parent
                        else None
                    )
                    if lhs is not None and lhs.named_children:
                        child = _txt(lhs.named_children[0])
                        router_prefix[child] = value
                        router_auth[child] = list(
                            dict.fromkeys(
                                router_auth.get(child, []) + router_auth.get(route_group, [])
                            )
                        )
                if is_gin_router and last == "Use":
                    recv = _txt(_field(_field(c, "function"), "operand"))
                    names = [_expr_name(a) for a in arg_nodes]
                    router_auth[recv] = list(dict.fromkeys(router_auth.get(recv, []) + names))
                if (
                    is_gin_router
                    and last in {"GET", "POST", "PUT", "PATCH", "DELETE"}
                    and arg_nodes
                ):
                    router_recv = _txt(_field(_field(c, "function"), "operand"))
                    method = last.upper()
                    route = _string(arg_nodes[0])
                    handler = _expr_name(arg_nodes[-1]) if len(arg_nodes) > 1 else ""
                    if "." in handler:
                        handler_recv, method_name = handler.rsplit(".", 1)
                        has_local_handler, receiver_type = type_at(handler_recv, c)
                        if not has_local_handler:
                            receiver_type = global_types.get(handler_recv)
                        if receiver_type:
                            handler = f"{receiver_type.rsplit('.', 1)[-1]}.{method_name}"
                        elif not has_local_handler and handler_recv in mod.imports:
                            handler = f"{mod.imports[handler_recv]}.{method_name}"
                    if route is not None:
                        route = re.sub(r":([A-Za-z_]\w*)", r"{\1}", route)
                        path_value = _join(router_prefix.get(router_recv, ""), route)
                        matches = re.findall(r"\{([^}]+)\}", path_value)
                        params = [Param(x, location="path") for x in matches]
                        route_mw = [_expr_name(a) for a in arg_nodes[1:-1]]
                        middleware = list(
                            dict.fromkeys(router_auth.get(router_recv, []) + route_mw)
                        )
                        handler_fn = functions.get(handler)
                        handler_node = (
                            next((d for d, n, _ in function_nodes if n == handler), None)
                            if handler_fn
                            else None
                        )
                        if handler_node is not None:
                            gin_receivers = _gin_context_receivers(handler_node, mod.imports)
                            inputs = _input_params(_field(handler_node, "body"), gin_receivers)
                            params.extend(inputs)
                            handler_fn.params.extend(inputs)
                        route_entries.append(
                            EntryPoint(
                                "http_route",
                                "gin",
                                f"{path}::{handler}",
                                path,
                                line,
                                f"{method} {path_value}",
                                method,
                                path_value,
                                params,
                                middleware,
                            )
                        )
                is_http_package_registration = callee.startswith("net/http.") and last in {
                    "Handle",
                    "HandleFunc",
                }
                is_http_mux_registration = (
                    type_name == "ServeMux"
                    and type_import == "net/http"
                    and last in {"Handle", "HandleFunc"}
                )
                if (is_http_package_registration or is_http_mux_registration) and arg_nodes:
                    route = _string(arg_nodes[0])
                    if route:
                        m = re.match(
                            r"(GET|HEAD|POST|PUT|PATCH|DELETE|CONNECT|OPTIONS|TRACE)\s+(.+)", route
                        )
                        method, path_value = (m.group(1), m.group(2)) if m else (None, route)
                        handler = _expr_name(arg_nodes[-1])
                        if "." in handler:
                            handler_recv, handler_method = handler.rsplit(".", 1)
                            has_local_handler, handler_type = type_at(handler_recv, c)
                            if not has_local_handler:
                                handler_type = global_types.get(handler_recv)
                            if handler_type:
                                handler = f"{handler_type.rsplit('.', 1)[-1]}.{handler_method}"
                        handler_fn = functions.get(handler)
                        handler_node = (
                            next((d for d, n, _ in function_nodes if n == handler), None)
                            if handler_fn
                            else None
                        )
                        params = (
                            _input_params(
                                _field(handler_node, "body"),
                                set(),
                                _request_receivers(handler_node, mod.imports),
                                mod.imports,
                            )
                            if handler_node is not None
                            else []
                        )
                        if handler_fn:
                            handler_fn.params.extend(params)
                        route_entries.append(
                            EntryPoint(
                                "http_route",
                                "net/http",
                                f"{path}::{handler}",
                                path,
                                line,
                                f"{method or 'HTTP'} {path_value}",
                                method,
                                path_value,
                                params,
                            )
                        )
        for fn in functions.values():
            fn.calls = sorted(set(fn.calls))
            fn.side_effects.sort(key=lambda e: (e.line, e.kind, e.call))
        # Read only direct Cobra composite literal fields. Each declaration is
        # paired with its own RHS expression, including declarations in funcs.
        commands: list[tuple[str, dict[str, Any], int, Any, str | None]] = []
        for node in _walk(root):
            if node.type not in {"var_spec", "short_var_declaration"}:
                continue
            names_node = _field(node, "name") if node.type == "var_spec" else _field(node, "left")
            values_node = (
                _field(node, "value") if node.type == "var_spec" else _field(node, "right")
            )
            names = _declared_names(names_node)
            values = _expressions(values_node)
            explicit_type = _field(node, "type") if node.type == "var_spec" else None
            for index, expression in enumerate(values):
                literal = _composite(expression)
                if literal is None or not _cobra_type(_field(literal, "type"), mod.imports):
                    continue
                if len(names) != len(values) or index >= len(names):
                    continue
                if explicit_type is not None and not _cobra_type(explicit_type, mod.imports):
                    continue
                name_node = names[index]
                if name_node.type != "identifier":
                    continue
                owner = node.parent
                while owner is not None and owner.type not in {
                    "function_declaration",
                    "method_declaration",
                }:
                    owner = owner.parent
                owner_name = (
                    function_name_by_start.get(owner.start_byte) if owner is not None else None
                )
                commands.append(
                    (
                        _txt(name_node),
                        _cobra_fields(literal),
                        node.start_point[0] + 1,
                        node,
                        owner_name,
                    )
                )
        for name, command, declaration_line, declaration, owner_name in commands:
            use = command.get("Use") or name
            short = command.get("Short") or ""
            long = command.get("Long") or ""
            for key in ("Run", "RunE"):
                value = command.get(key)
                handler = value or ""
                handler_target = ""
                if handler in functions:
                    handler_target = f"{path}::{handler}"
                elif "." in handler and owner_name:
                    handler_receiver, handler_method = handler.rsplit(".", 1)
                    bindings = local_bindings_by_function.get(owner_name, {}).get(
                        handler_receiver, []
                    )
                    candidates = [
                        binding
                        for binding in bindings
                        if binding[1] <= declaration.start_byte < binding[3]
                        and binding[2] <= declaration.start_byte
                    ]
                    if candidates:
                        receiver_type = max(
                            candidates, key=lambda binding: (-(binding[3] - binding[1]), binding[2])
                        )[0]
                        if receiver_type:
                            handler_target = f"{receiver_type.rsplit('.', 1)[-1]}.{handler_method}"
                if not handler_target and handler:
                    # Keep dynamic and untyped expressions visible as unresolved CLI handlers.
                    handler_target = f"{path}::{handler}"
                if handler_target:
                    route_entries.append(
                        EntryPoint(
                            "cli_command",
                            "cobra",
                            handler_target,
                            path,
                            declaration_line,
                            use,
                            None,
                            None,
                            [],
                            [],
                        )
                    )
                    if handler in functions:
                        functions[handler].docstring = short or long
        if commands:
            result.frameworks.add("cobra")
        mod.functions = sorted(functions.values(), key=lambda f: (f.line, f.qualname))
        result.entry_points.extend(route_entries)
        if any(e.framework == "gin" for e in route_entries):
            result.frameworks.add("gin")
        if any(e.framework == "net/http" for e in route_entries):
            result.frameworks.add("net/http")
        return result
