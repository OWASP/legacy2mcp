"""
Delphi / Object Pascal analyzer for `legacy2mcp analyze`, built on tree-sitter.
Nothing from the scanned repo is compiled, loaded, or executed.

Per file it extracts unit/program names, `uses` imports, classes (superclasses,
fields, methods), procedures/functions, call sites, side effects (db, http_out,
email, file), and entry points:

- VCL / FMX form event handlers (e.g. `procedure TOrderForm.btnSaveClick(Sender: TObject)`),
  represented as `message_handler` entry points.
- WebBroker / DataSnap / RAD Server actions (`TWebActionItem` `PathInfo`,
  `MethodType`, `OnAction`) as `http_route` entry points.
"""

from __future__ import annotations

import re
from typing import Any

from legacy2mcp.analysis.analyzers import common
from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.model import Class, EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_pascal
except ImportError:  # pragma: no cover
    tree_sitter = None
    tree_sitter_pascal = None

_QUERY_TYPES = {
    "tquery",
    "tfdquery",
    "tadoquery",
    "tsqlquery",
    "tibquery",
    "tzquery",
    "tfdcommand",
    "tadocommand",
    "tfdtable",
    "tadotable",
    "ttable",
}
_HTTP_TYPES = {"tidhttp", "thttpclient", "trestclient"}
_SMTP_TYPES = {"tidsmtp"}
_FILESTREAM_TYPES = {"tfilestream"}

_HTTP_READ_METHODS = {"get", "head", "options"}
_HTTP_WRITE_METHODS = {"post", "put", "patch", "delete"}

_WEBBROKER_METHOD_MAP = {
    "mtget": "GET",
    "mtpost": "POST",
    "mtput": "PUT",
    "mtdelete": "DELETE",
    "mtpatch": "PATCH",
    "mthead": "HEAD",
    "mtany": "ANY",
}

_FORM_BASES = {"tform", "tframe", "tdatamodule"}
_EVENT_HANDLER_RE = re.compile(
    r"^(btn|act|mnu|mi|chk|cmb|edt|grd|lv|tv|tmr|form|webmodule)|"
    r"(click|dblclick|change|close|create|destroy|execute|action|submit|save|delete|cancel)$",
    re.IGNORECASE,
)


def available() -> bool:
    return tree_sitter is not None and tree_sitter_pascal is not None


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _line(node: Any) -> int:
    return node.start_point[0] + 1


def _end_line(node: Any) -> int:
    return node.end_point[0] + 1


def _child_of_type(node: Any, type_name: str) -> Any | None:
    if node is None:
        return None
    for child in node.children:
        if child.type == type_name:
            return child
    return None


def _string_value(node: Any) -> str | None:
    if node is None:
        return None
    if node.type == "literalString":
        raw = _text(node)
        if len(raw) >= 2 and raw.startswith("'") and raw.endswith("'"):
            return raw[1:-1].replace("''", "'")
        return raw
    return None


def _collect_dot_parts(node: Any) -> list[str]:
    """Flatten `exprDot` / `genericDot` / `identifier` into dotted name parts."""
    if node is None:
        return []
    if node.type == "identifier":
        return [_text(node)]
    if node.type in ("exprDot", "genericDot"):
        parts: list[str] = []
        for child in node.children:
            if child.type in ("identifier", "exprDot", "genericDot"):
                parts.extend(_collect_dot_parts(child))
        return parts
    return []


def _extract_type_name(type_node: Any) -> str:
    """Extract the base type identifier from a Pascal `type` or `typeref` node."""
    if type_node is None:
        return ""
    if type_node.type == "identifier":
        return _text(type_node)
    for child in type_node.children:
        if child.type in ("typeref", "type", "identifier"):
            res = _extract_type_name(child)
            if res:
                return res
    return _text(type_node).strip()


def _extract_params(decl_args: Any) -> list[Param]:
    """Extract parameters from a Pascal `declArgs` node."""
    if decl_args is None:
        return []
    params: list[Param] = []
    for child in decl_args.children:
        if child.type != "declArg":
            continue
        names = [_text(c) for c in child.children if c.type == "identifier"]
        type_node = _child_of_type(child, "type")
        ptype = _extract_type_name(type_node) or None
        for name in names:
            params.append(Param(name=name, type=ptype, required=True, location=None))
    return params


def _extract_var_types(container: Any, var_types: dict[str, str]) -> None:
    """Populate `var_types` (lowercase var name -> lowercase type name) from `declVars`/`declField`."""
    if container is None:
        return
    for child in container.children:
        if child.type in ("declVar", "declField"):
            type_node = _child_of_type(child, "type")
            vtype = _extract_type_name(type_node).lower()
            if not vtype:
                continue
            for ident in child.children:
                if ident.type == "identifier":
                    var_types[_text(ident).lower()] = vtype


def _is_form_handler(class_name: str, method_name: str, params: list[Param], class_bases: dict[str, list[str]]) -> bool:
    """True when a method looks like a Delphi VCL/FMX UI event handler."""
    bases = {b.lower() for b in class_bases.get(class_name, [])}
    is_form_class = bool(bases & _FORM_BASES) or class_name.lower().endswith(("form", "frame"))
    if not is_form_class:
        return False
    if len(params) >= 1 and params[0].name.lower() == "sender":
        return True
    return bool(_EVENT_HANDLER_RE.search(method_name))


class PascalAnalyzer:
    """Static tree-sitter analyzer for Delphi / Object Pascal (`.pas`, `.dpr`)."""

    languages = ("pascal",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        if not available():  # pragma: no cover
            return FileResult(
                module=Module(
                    path=source.rel,
                    language="pascal",
                    name=source.rel.rsplit(".", 1)[0],
                    lines=len(text.splitlines()),
                    parse_error="tree-sitter-pascal is not installed",
                )
            )

        parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_pascal.language()))
        tree = parser.parse(text.encode("utf-8", errors="replace"))
        root = tree.root_node

        module_name = self._module_name(root, source.rel)
        imports = self._extract_imports(root)
        classes, class_bases, class_fields = self._extract_classes(root)

        functions: list[Function] = []
        entry_points: list[EntryPoint] = []
        web_actions: list[tuple[str, str, str, int]] = []  # (handler_name, method, path, line)
        frameworks: set[str] = set()

        for node in self._iter_def_procs(root):
            func, ep_action = self._analyze_proc(
                node,
                module_name=module_name,
                source=source,
                class_bases=class_bases,
                class_fields=class_fields,
                frameworks=frameworks,
            )
            if func is not None:
                functions.append(func)
            if ep_action is not None:
                web_actions.extend(ep_action)

        func_by_qual = {f.qualname: f for f in functions}
        func_by_short = {f.qualname.split(".")[-1].lower(): f for f in functions}

        # Emit HTTP routes for WebBroker TWebActionItem registrations first.
        web_handlers: set[str] = set()
        for handler_ref, http_method, path, action_line in web_actions:
            frameworks.add("webbroker")
            target_fn = func_by_qual.get(handler_ref) or func_by_short.get(handler_ref.split(".")[-1].lower())
            qualname = target_fn.qualname if target_fn else handler_ref
            ep_line = target_fn.line if target_fn else action_line
            ep_params = list(target_fn.params) if target_fn else []
            web_handlers.add(qualname)
            entry_points.append(
                EntryPoint(
                    kind="http_route",
                    framework="webbroker",
                    handler=f"{source.rel}::{qualname}",
                    file=source.rel,
                    line=ep_line,
                    name=f"{http_method} {path}",
                    method=http_method,
                    path=path,
                    params=ep_params,
                )
            )

        # Emit form event handlers (not already registered as WebBroker routes).
        for func in functions:
            if func.qualname in web_handlers or "." not in func.qualname:
                continue
            cls_name, method_name = func.qualname.split(".", 1)
            if _is_form_handler(cls_name, method_name, func.params, class_bases):
                frameworks.add("delphi_vcl")
                entry_points.append(
                    EntryPoint(
                        kind="message_handler",
                        framework="delphi_vcl",
                        handler=f"{source.rel}::{func.qualname}",
                        file=source.rel,
                        line=func.line,
                        name=func.qualname,
                        params=list(func.params),
                    )
                )

        parse_error = "syntax error in Pascal/Delphi source" if root.has_error else None

        module = Module(
            path=source.rel,
            language="pascal",
            name=module_name,
            lines=len(text.splitlines()),
            imports=imports,
            functions=functions,
            classes=classes,
            parse_error=parse_error,
        )
        return FileResult(
            module=module,
            entry_points=entry_points,
            frameworks=frameworks,
        )

    def _module_name(self, root: Any, rel: str) -> str:
        for child in root.children:
            if child.type in ("unit", "program", "library"):
                mod = _child_of_type(child, "moduleName")
                if mod is not None:
                    return _text(mod).strip()
        return rel.rsplit(".", 1)[0]

    def _extract_imports(self, root: Any) -> dict[str, str]:
        imports: dict[str, str] = {}
        stack = [root]
        while stack:
            curr = stack.pop()
            if curr.type == "declUses":
                for child in curr.children:
                    if child.type == "moduleName":
                        full = _text(child).strip()
                        short = full.split(".")[-1]
                        if full:
                            imports[short] = full
            for child in reversed(curr.children):
                stack.append(child)
        return imports

    def _extract_classes(
        self, root: Any
    ) -> tuple[list[Class], dict[str, list[str]], dict[str, dict[str, str]]]:
        classes: list[Class] = []
        class_bases: dict[str, list[str]] = {}
        class_fields: dict[str, dict[str, str]] = {}

        stack = [root]
        while stack:
            curr = stack.pop()
            if curr.type == "declType":
                ident = _child_of_type(curr, "identifier")
                decl_cls = _child_of_type(curr, "declClass")
                if ident is not None and decl_cls is not None:
                    cls_name = _text(ident)
                    bases = [
                        _text(c).strip()
                        for c in decl_cls.children
                        if c.type == "typeref" and _text(c).strip()
                    ]
                    methods: list[str] = []
                    fields: dict[str, str] = {}
                    self._collect_class_members(decl_cls, cls_name, methods, fields)
                    classes.append(
                        Class(
                            name=cls_name,
                            line=_line(curr),
                            bases=bases,
                            methods=methods,
                        )
                    )
                    class_bases[cls_name] = bases
                    class_fields[cls_name] = fields
            for child in reversed(curr.children):
                stack.append(child)
        return classes, class_bases, class_fields

    def _collect_class_members(
        self, decl_cls: Any, cls_name: str, methods: list[str], fields: dict[str, str]
    ) -> None:
        _extract_var_types(decl_cls, fields)
        for child in decl_cls.children:
            if child.type == "declProc":
                m_ident = _child_of_type(child, "identifier")
                if m_ident is not None:
                    methods.append(f"{cls_name}.{_text(m_ident)}")
            elif child.type == "declSection":
                self._collect_class_members(child, cls_name, methods, fields)

    def _iter_def_procs(self, root: Any) -> list[Any]:
        procs: list[Any] = []
        stack = [root]
        while stack:
            curr = stack.pop()
            if curr.type == "defProc":
                procs.append(curr)
                continue
            for child in reversed(curr.children):
                stack.append(child)
        return procs

    def _analyze_proc(
        self,
        proc_node: Any,
        module_name: str,
        source: SourceFile,
        class_bases: dict[str, list[str]],
        class_fields: dict[str, dict[str, str]],
        frameworks: set[str],
    ) -> tuple[Function | None, list[tuple[str, str, str, int]]]:
        decl = _child_of_type(proc_node, "declProc")
        if decl is None:
            return None, []

        dot = _child_of_type(decl, "genericDot")
        if dot is not None:
            parts = _collect_dot_parts(dot)
            if len(parts) >= 2:
                class_name, proc_name = parts[-2], parts[-1]
                qualname = f"{class_name}.{proc_name}"
            else:
                class_name = ""
                qualname = ".".join(parts)
        else:
            ident = _child_of_type(decl, "identifier")
            if ident is None:
                return None, []
            class_name = ""
            qualname = _text(ident)

        params = _extract_params(_child_of_type(decl, "declArgs"))
        var_types: dict[str, str] = {}
        if class_name and class_name in class_fields:
            var_types.update(class_fields[class_name])
        for p in params:
            if p.type:
                var_types[p.name.lower()] = p.type.lower()
        decl_vars = _child_of_type(proc_node, "declVars")
        _extract_var_types(decl_vars, var_types)

        block = _child_of_type(proc_node, "block")
        calls: list[str] = []
        call_sites: dict[str, int] = {}
        side_effects: list[SideEffect] = []
        web_actions: list[tuple[str, str, str, int]] = []

        if block is not None:
            self._walk_block(
                block,
                module_name=module_name,
                class_name=class_name,
                var_types=var_types,
                calls=calls,
                call_sites=call_sites,
                side_effects=side_effects,
                web_actions=web_actions,
                frameworks=frameworks,
            )

        func = Function(
            qualname=qualname,
            line=_line(proc_node),
            end_line=_end_line(proc_node),
            params=params,
            calls=sorted(set(calls)),
            side_effects=side_effects,
            call_sites=call_sites,
        )
        return func, web_actions

    def _walk_block(
        self,
        block: Any,
        module_name: str,
        class_name: str,
        var_types: dict[str, str],
        calls: list[str],
        call_sites: dict[str, int],
        side_effects: list[SideEffect],
        web_actions: list[tuple[str, str, str, int]],
        frameworks: set[str],
    ) -> None:
        sql_by_var: dict[str, str] = {}
        action_state: dict[str, dict[str, Any]] = {}

        def _flush_action(var_key: str) -> None:
            info = action_state.get(var_key)
            if info and info.get("path") and info.get("handler"):
                web_actions.append(
                    (
                        info["handler"],
                        info.get("method", "GET"),
                        info["path"],
                        info.get("line", 1),
                    )
                )
                action_state.pop(var_key, None)

        stack = [block]
        while stack:
            curr = stack.pop()

            if curr.type == "assignment":
                self._handle_assignment(
                    curr,
                    sql_by_var=sql_by_var,
                    action_state=action_state,
                    flush_action=_flush_action,
                    side_effects=side_effects,
                )
                continue

            if curr.type == "exprCall":
                self._handle_call(
                    curr,
                    module_name=module_name,
                    class_name=class_name,
                    var_types=var_types,
                    sql_by_var=sql_by_var,
                    calls=calls,
                    call_sites=call_sites,
                    side_effects=side_effects,
                    frameworks=frameworks,
                )
                continue

            # No-arg procedure call in Pascal: `statement` -> `exprDot` or `identifier`
            if curr.type == "statement":
                expr = _child_of_type(curr, "exprDot") or _child_of_type(curr, "identifier")
                if expr is not None and _child_of_type(curr, "exprCall") is None:
                    self._handle_bare_call(
                        expr,
                        module_name=module_name,
                        class_name=class_name,
                        var_types=var_types,
                        sql_by_var=sql_by_var,
                        calls=calls,
                        call_sites=call_sites,
                        side_effects=side_effects,
                        frameworks=frameworks,
                    )
                    continue

            for child in reversed(curr.children):
                stack.append(child)

        for key in list(action_state):
            _flush_action(key)

    def _handle_assignment(
        self,
        node: Any,
        sql_by_var: dict[str, str],
        action_state: dict[str, dict[str, Any]],
        flush_action: Any,
        side_effects: list[SideEffect],
    ) -> None:
        lhs = node.children[0] if node.children else None
        rhs = node.children[-1] if len(node.children) >= 3 else None
        lhs_parts = _collect_dot_parts(lhs)
        if not lhs_parts:
            return

        lhs_lower = [p.lower() for p in lhs_parts]
        # Track `q.SQL.Text := '...'` or `q.CommandText := '...'`
        if len(lhs_lower) >= 2 and (
            (lhs_lower[-2] == "sql" and lhs_lower[-1] == "text")
            or lhs_lower[-1] in ("commandtext", "sql")
        ):
            sql_str = _string_value(rhs)
            if sql_str is not None:
                sql_by_var[lhs_lower[0]] = sql_str
            return

        # Track `Action.PathInfo := '/orders'`, `Action.MethodType := mtPost`, `Action.OnAction := Handler`
        if len(lhs_lower) == 2 and lhs_lower[1] in ("pathinfo", "methodtype", "onaction"):
            var_key = lhs_lower[0]
            prop = lhs_lower[1]
            state = action_state.setdefault(var_key, {"line": _line(node)})
            if prop == "pathinfo":
                val = _string_value(rhs)
                if val is not None:
                    if state.get("path") and state.get("handler"):
                        flush_action(var_key)
                        state = action_state.setdefault(var_key, {"line": _line(node)})
                    state["path"] = val
                    state["line"] = _line(node)
            elif prop == "methodtype":
                m_val = _WEBBROKER_METHOD_MAP.get(_text(rhs).strip().lower())
                if m_val:
                    state["method"] = m_val
            elif prop == "onaction":
                h_parts = _collect_dot_parts(rhs)
                if h_parts:
                    state["handler"] = ".".join(h_parts)
                    flush_action(var_key)
            return

        # Track `fs := TFileStream.Create('path', fmCreate)`
        if rhs is not None and rhs.type == "exprCall":
            self._handle_call(
                rhs,
                module_name="",
                class_name="",
                var_types={},
                sql_by_var=sql_by_var,
                calls=[],
                call_sites={},
                side_effects=side_effects,
                frameworks=set(),
            )

    def _handle_bare_call(
        self,
        expr: Any,
        module_name: str,
        class_name: str,
        var_types: dict[str, str],
        sql_by_var: dict[str, str],
        calls: list[str],
        call_sites: dict[str, int],
        side_effects: list[SideEffect],
        frameworks: set[str],
    ) -> None:
        parts = _collect_dot_parts(expr)
        if not parts:
            return
        self._record_call_and_effects(
            parts=parts,
            args=[],
            line=_line(expr),
            module_name=module_name,
            class_name=class_name,
            var_types=var_types,
            sql_by_var=sql_by_var,
            calls=calls,
            call_sites=call_sites,
            side_effects=side_effects,
            frameworks=frameworks,
        )

    def _handle_call(
        self,
        call_node: Any,
        module_name: str,
        class_name: str,
        var_types: dict[str, str],
        sql_by_var: dict[str, str],
        calls: list[str],
        call_sites: dict[str, int],
        side_effects: list[SideEffect],
        frameworks: set[str],
    ) -> None:
        target = call_node.children[0] if call_node.children else None
        parts = _collect_dot_parts(target)
        if not parts:
            return
        args_node = _child_of_type(call_node, "exprArgs")
        args = [c for c in args_node.named_children] if args_node is not None else []
        self._record_call_and_effects(
            parts=parts,
            args=args,
            line=_line(call_node),
            module_name=module_name,
            class_name=class_name,
            var_types=var_types,
            sql_by_var=sql_by_var,
            calls=calls,
            call_sites=call_sites,
            side_effects=side_effects,
            frameworks=frameworks,
        )

    def _record_call_and_effects(
        self,
        parts: list[str],
        args: list[Any],
        line: int,
        module_name: str,
        class_name: str,
        var_types: dict[str, str],
        sql_by_var: dict[str, str],
        calls: list[str],
        call_sites: dict[str, int],
        side_effects: list[SideEffect],
        frameworks: set[str],
    ) -> None:
        if len(parts) == 1:
            if class_name and module_name:
                callee = f"{module_name}.{class_name}.{parts[0]}"
            elif module_name:
                callee = f"{module_name}.{parts[0]}"
            elif class_name:
                callee = f"{class_name}.{parts[0]}"
            else:
                callee = parts[0]
            calls.append(callee)
            call_sites.setdefault(callee, line)
            return

        receiver = parts[0]
        method = parts[-1]
        display_call = ".".join(parts)
        calls.append(display_call)
        call_sites.setdefault(display_call, line)

        rec_lower = receiver.lower()
        method_lower = method.lower()
        rec_type = var_types.get(rec_lower, rec_lower)

        # `q.SQL.Add('...')`
        if len(parts) >= 3 and parts[-2].lower() == "sql" and method_lower == "add":
            if args:
                s = _string_value(args[0])
                if s:
                    prev = sql_by_var.get(rec_lower, "")
                    sql_by_var[rec_lower] = f"{prev} {s}".strip()
            return

        # 1. Database side effects (TQuery / TFDQuery / TADOQuery / dataset)
        if rec_type in _QUERY_TYPES or rec_lower in sql_by_var:
            if method_lower in ("open", "execsql", "execute"):
                sql_text = (_string_value(args[0]) if args else None) or sql_by_var.get(rec_lower, "")
                effect = common.sql_effect(sql_text) if sql_text else None
                if effect is not None:
                    op, detail, verb = effect
                elif method_lower == "open":
                    op, detail, verb = "read", receiver, "SELECT"
                else:
                    op, detail, verb = "write", receiver, "execsql"
                side_effects.append(
                    SideEffect(kind="db", op=op, call=display_call, line=line, detail=detail, verb=verb)
                )
                return

        if method_lower in ("post", "delete") and (
            rec_type in _QUERY_TYPES or rec_lower in sql_by_var or rec_type.endswith(("dataset", "table", "query"))
        ):
            verb = "delete" if method_lower == "delete" else "post"
            side_effects.append(
                SideEffect(kind="db", op="write", call=display_call, line=line, detail=receiver, verb=verb)
            )
            return

        # 2. Indy / HTTP outbound (TIdHTTP)
        if rec_type in _HTTP_TYPES or rec_lower in ("idhttp", "http"):
            if method_lower in _HTTP_READ_METHODS or method_lower in _HTTP_WRITE_METHODS:
                op = "read" if method_lower in _HTTP_READ_METHODS else "write"
                url = (_string_value(args[0]) if args else None) or receiver
                frameworks.add("indy")
                side_effects.append(
                    SideEffect(kind="http_out", op=op, call=display_call, line=line, detail=url, verb=method_lower)
                )
                return

        # 3. Indy SMTP (TIdSMTP)
        if rec_type in _SMTP_TYPES or rec_lower in ("idsmtp", "smtp"):
            if method_lower in ("send", "sendcmd"):
                frameworks.add("indy")
                side_effects.append(
                    SideEffect(kind="email", op="write", call=display_call, line=line, detail="TIdSMTP", verb=method_lower)
                )
                return

        # 4. File stream writes (TFileStream)
        if rec_type in _FILESTREAM_TYPES or rec_lower == "tfilestream":
            if method_lower == "create":
                path_arg = (_string_value(args[0]) if args else None) or "file"
                mode_text = " ".join(_text(a).lower() for a in args[1:])
                op = "read" if "fmopenread" in mode_text and "write" not in mode_text else "write"
                side_effects.append(
                    SideEffect(kind="file", op=op, call=display_call, line=line, detail=path_arg, verb="create")
                )
                return
            if method_lower in ("write", "writebuffer", "writedata"):
                side_effects.append(
                    SideEffect(kind="file", op="write", call=display_call, line=line, detail=receiver, verb=method_lower)
                )
                return
