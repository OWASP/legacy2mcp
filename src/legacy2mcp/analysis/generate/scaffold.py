"""
`legacy2mcp generate --scaffold python`: write a thin HTTP wrapper around
plain functions, so code with no entry point (a library, a calculator class,
a pricing module) can become MCP tools through the existing REST path.

The wrapper is source code the user reviews and commits. legacy2mcp never
imports, builds or runs it: everything here works from `analysis.json`.

Each picked function becomes one FastAPI route at
`/<dotted module>/<qualname>`, e.g. `/pricing.calc/Calculator.add`, with the
operationId `pricing_calc__Calculator_add` (which `init` uses as the tool
name). The route is a GET only when the function is provably pure: it has no
side effect of its own, and every call it makes, however deep, either resolves
to another pure function in the repo or is a known-pure builtin. Anything else,
including a call that can't be resolved, makes it a POST, so it becomes a write
tool hidden behind `allow_write_operations`.
"""

from __future__ import annotations

import ast
import keyword
import re
from collections import deque
from dataclasses import dataclass, field

from legacy2mcp.analysis.generate.config import GenerateError
from legacy2mcp.analysis.graph.resolve import Resolver
from legacy2mcp.analysis.model import Analysis, Function, Module

LANGUAGES = ("python",)
WRAPPER_FILE = "legacy2mcp_wrapper.py"
RUN_COMMAND = "uvicorn legacy2mcp_wrapper:app --app-dir . --host 127.0.0.1 --port 8000"
INIT_COMMAND = "legacy2mcp init http://127.0.0.1:8000"

# Builtins and stdlib calls that only compute a value from their arguments.
# A call to anything else that doesn't resolve to a function in the repo is
# treated as a possible side effect.
PURE_BUILTINS = frozenset({
    "abs", "all", "any", "bool", "dict", "divmod", "enumerate", "float", "format", "frozenset",
    "int", "isinstance", "len", "list", "max", "min", "pow", "range", "repr", "reversed",
    "round", "set", "sorted", "str", "sum", "tuple", "zip",
})
PURE_MODULE_PREFIXES = ("math.", "statistics.")

_SCALARS = ("int", "float", "str", "bool")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_PREFIX = "_l2m"  # names the wrapper itself uses


@dataclass
class ScaffoldParam:
    name: str
    type: str  # one of _SCALARS, "list[<scalar>]" or "dict"
    required: bool
    needs_review: bool = False  # the type was missing or not understood, so it became str


@dataclass
class ScaffoldRoute:
    function_id: str
    module: str
    qualname: str
    method: str  # "GET" | "POST"
    params: list[ScaffoldParam]
    is_async: bool
    call: str  # "function" | "class" (static/class method) | "instance"
    summary: str = ""
    why_post: str = ""  # the first side effect or unknown call found, for POST routes

    @property
    def path(self) -> str:
        return f"/{self.module}/{self.qualname}"

    @property
    def operation_id(self) -> str:
        return f"{self.module.replace('.', '_')}__{self.qualname.replace('.', '_')}"


@dataclass
class ScaffoldResult:
    text: str
    routes: list[ScaffoldRoute] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    todos: list[str] = field(default_factory=list)


def candidate_functions(analysis: Analysis) -> list[str]:
    """Ids of the functions `--scaffold python` could wrap, for listing."""
    out = []
    for m in analysis.modules:
        if m.language != "python" or m.parse_error or _is_wrapper(m):
            continue
        for f in m.functions:
            if _shape_problem(f.qualname) is None and not f.qualname.split(".")[-1].startswith("__"):
                out.append(f"{m.path}::{f.qualname}")
    return sorted(out)


def build_scaffold(analysis: Analysis, function_ids: list[str], language: str = "python") -> ScaffoldResult:
    if language not in LANGUAGES:
        raise GenerateError(f"--scaffold {language} is not supported yet; supported: {', '.join(LANGUAGES)}")
    resolver = Resolver(analysis.modules)
    purity = _Purity(resolver)
    routes: list[ScaffoldRoute] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for function_id in function_ids:
        function_id = function_id.strip()
        if not function_id or function_id in seen:
            continue
        seen.add(function_id)
        route, reason = _route(function_id, resolver, purity)
        if route is None:
            skipped.append(f"{function_id}: {reason}")
        else:
            routes.append(route)
    if not routes:
        raise GenerateError("none of the picked functions can be wrapped" + "".join(f"\n  - {s}" for s in skipped))
    _check_collisions(routes)
    todos = [
        f"{r.function_id}: parameter '{p.name}' has no type the wrapper understands, so it is sent as a string"
        for r in routes for p in r.params if p.needs_review
    ]
    return ScaffoldResult(text=render_python(analysis.project, routes), routes=routes, skipped=skipped, todos=todos)


def _is_wrapper(module: Module) -> bool:
    return module.path.rsplit("/", 1)[-1] == WRAPPER_FILE


def _shape_problem(qualname: str) -> str | None:
    parts = qualname.split(".")
    if len(parts) > 2:
        return "only module functions and methods of a top-level class can be wrapped"
    if not all(_is_identifier(p) for p in parts):
        return "its name is not a plain Python identifier"
    return None


def _is_identifier(name: str) -> bool:
    return bool(_IDENTIFIER.match(name)) and not keyword.iskeyword(name) and not name.startswith(_RESERVED_PREFIX)


def _route(function_id: str, resolver: Resolver, purity: _Purity) -> tuple[ScaffoldRoute | None, str]:
    found = resolver.functions.get(function_id)
    if found is None:
        return None, "no such function in this analysis (ids look like `path/to/file.py::Class.method`)"
    module, func = found
    if module.language != "python":
        return None, f"it is {module.language} code; only Python can be wrapped so far"
    if module.parse_error:
        return None, "its file could not be parsed"
    if _is_wrapper(module):
        return None, f"it is in {WRAPPER_FILE}, a wrapper legacy2mcp generated"
    if not all(_is_identifier(part) for part in module.name.split(".")):
        return None, f"its module name '{module.name}' can't be imported as written"
    problem = _shape_problem(func.qualname)
    if problem:
        return None, problem
    name = func.qualname.split(".")[-1]
    if name.startswith("__") and name.endswith("__"):
        return None, "special methods are not wrapped"

    call = "function"
    if "." in func.qualname:
        call, problem = _method_call(module, func, resolver)
        if problem:
            return None, problem

    why_post = purity.impurity(function_id)
    method = "POST" if why_post else "GET"
    params: list[ScaffoldParam] = []
    for p in func.params:
        if not _is_identifier(p.name):
            return None, f"parameter '{p.name}' can't be used as a Python name in the wrapper"
        type_, needs_review = _param_type(p.type)
        if type_ == "dict" and method == "GET":
            return None, (
                f"parameter '{p.name}' is a dict, which can't be sent in a query string, "
                "and the function is read-only, so it isn't made a POST"
            )
        params.append(ScaffoldParam(p.name, type_, p.required, needs_review))
    return ScaffoldRoute(
        function_id=function_id,
        module=module.name,
        qualname=func.qualname,
        method=method,
        params=params,
        is_async=func.is_async,
        call=call,
        summary=func.docstring,
        why_post=why_post or "",
    ), ""


def _method_call(module: Module, func: Function, resolver: Resolver) -> tuple[str, str]:
    class_name = func.qualname.split(".")[0]
    found = resolver.classes.get(f"{module.path}::{class_name}")
    if found is None:
        return "", f"class '{class_name}' was not found in {module.path}"
    cls = found[1]
    decorators = {d.split(".")[-1] for d in func.decorators}
    if decorators & {"property", "setter", "getter", "deleter", "cached_property"}:
        return "", "it is a property, not a method that can be called"
    if decorators & {"staticmethod", "classmethod"}:
        return "class", ""
    if [b for b in cls.bases if b != "object"]:
        return "", f"'{class_name}' has a base class, so it isn't clear how to create one; wrap a module function instead"
    init = resolver.functions.get(f"{module.path}::{class_name}.__init__")
    if init is not None and any(p.required for p in init[1].params):
        return "", f"'{class_name}' needs arguments to be created, so the wrapper can't make one"
    return "instance", ""


def _param_type(annotation: str | None) -> tuple[str, bool]:
    """The wrapper type for an annotation as written, and whether it needs review."""
    if not annotation:
        return "str", True
    try:
        node = ast.parse(annotation, mode="eval").body
    except SyntaxError:
        return "str", True
    node = _strip_optional(node)
    name = _name(node)
    if name in _SCALARS:
        return name, False
    if name in {"dict", "Dict", "Mapping"} or (isinstance(node, ast.Subscript) and _name(node.value) in {"dict", "Dict", "Mapping"}):
        return "dict", False
    if isinstance(node, ast.Subscript) and _name(node.value) in {"list", "List", "Sequence"}:
        inner = _name(_strip_optional(node.slice))
        if inner in _SCALARS:
            return f"list[{inner}]", False
    return "str", True


def _strip_optional(node: ast.expr) -> ast.expr:
    """`Optional[X]` and `X | None` -> X."""
    if isinstance(node, ast.Subscript) and _name(node.value) == "Optional":
        return node.slice
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        sides = [s for s in (node.left, node.right) if not (isinstance(s, ast.Constant) and s.value is None)]
        if len(sides) == 1:
            return sides[0]
    return node


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr  # typing.List -> List
    return ""


class _Purity:
    """Why a function may have a side effect, or None when it is provably pure.

    Purity is "nothing reachable from here has a side effect of its own or a
    call that can't be resolved". Each answer comes from one walk over
    everything reachable from that function, with a single visited set, and
    only that complete answer is cached. Results computed partway through a
    cycle are never stored, so the answer doesn't depend on which function was
    asked about first.
    """

    def __init__(self, resolver: Resolver):
        self.resolver = resolver
        self.cache: dict[str, str | None] = {}

    def impurity(self, root: str) -> str | None:
        if root not in self.cache:
            self.cache[root] = self._walk(root)
        return self.cache[root]

    def _walk(self, root: str) -> str | None:
        # Breadth-first, so the reason given is the nearest side effect.
        visited = {root}
        queue = deque([root])
        while queue:
            key = queue.popleft()
            module, func = self.resolver.functions[key]
            reason, callees = self._own(module, func, key)
            if reason:
                return reason
            for callee in callees:
                if callee not in visited:
                    visited.add(callee)
                    queue.append(callee)
        return None

    def _own(self, module: Module, func: Function, key: str) -> tuple[str | None, list[str]]:
        """This function's own side effect or unknown call, else the repo functions it calls."""
        where = key.split("::", 1)[1]
        if func.side_effects:
            effect = func.side_effects[0]
            return f"{where} has a {effect.kind} side effect ({effect.call})", []
        callees = []
        for call in func.calls:
            if self.resolver.async_target(call, module) is not None:
                return f"{where} enqueues work ({call})", []
            target = self.resolver.function(call, module, func.qualname)
            if target is not None and target in self.resolver.functions:
                callees.append(target)
                continue
            if call in PURE_BUILTINS or call.startswith(PURE_MODULE_PREFIXES):
                continue
            return f"{where} calls {call}, which could not be resolved, so it may have side effects", []
        return None, callees


def _check_collisions(routes: list[ScaffoldRoute]) -> None:
    for attr in ("path", "operation_id"):
        owners: dict[str, str] = {}
        for r in routes:
            value = getattr(r, attr)
            if value in owners:
                raise GenerateError(
                    f"{owners[value]} and {r.function_id} would both get the {attr.replace('_', ' ')} '{value}'; "
                    "pick only one of them"
                )
            owners[value] = r.function_id


def _alias(module: str) -> str:
    return f"{_RESERVED_PREFIX}_{module.replace('.', '_')}"


def _annotation(p: ScaffoldParam, method: str) -> str:
    # An optional parameter is written `int = None`, not `Optional[int] = None`:
    # FastAPI then publishes a plain `integer` schema (Optional becomes an
    # anyOf with null, which `init` can't type), and an omitted value is left
    # out of the call so the function's own default applies.
    if p.type.startswith("list["):
        type_ = p.type.replace("list[", "List[")
        if method == "GET":
            return f"{type_} = Query()" if p.required else f"{type_} = Query(None)"
    else:
        type_ = "Dict[str, Any]" if p.type == "dict" else p.type
    return type_ if p.required else f"{type_} = None"


def _callee(r: ScaffoldRoute) -> str:
    alias = _alias(r.module)
    if r.call == "instance":
        cls, name = r.qualname.split(".")
        return f"{alias}.{cls}().{name}"
    return f"{alias}.{r.qualname}"


def _body_names(routes: list[ScaffoldRoute]) -> dict[str, str]:
    names: dict[str, str] = {}
    used: set[str] = set()
    for r in routes:
        if r.method != "POST":
            continue
        base = "".join(part[:1].upper() + part[1:] for part in re.split(r"[._]", r.operation_id) if part) + "Body"
        name, n = base, 2
        while name in used:
            name, n = f"{base}{n}", n + 1
        used.add(name)
        names[r.function_id] = name
    return names


def render_python(project: str, routes: list[ScaffoldRoute]) -> str:
    # The project name comes from a folder name; keep only characters that can't
    # end the docstring or the string literals it is written into.
    project = re.sub(r"[^A-Za-z0-9 ._-]", "_", project) or "project"
    modules = sorted({r.module for r in routes})
    params = [(r, p) for r in routes for p in r.params]
    typing_names = {"Any", "Callable"}
    if any(r.is_async for r in routes):
        typing_names.add("Awaitable")
    if any(p.type.startswith("list[") for _, p in params):
        typing_names.add("List")
    if any(p.type == "dict" for _, p in params):
        typing_names.add("Dict")
    uses_query = any(r.method == "GET" and p.type.startswith("list[") for r, p in params)
    body_names = _body_names(routes)

    lines = [
        f'"""HTTP wrapper for {len(routes)} function(s) of {project}, generated by',
        "`legacy2mcp generate --scaffold python`.",
        "",
        "Review this file before committing it. legacy2mcp wrote it from analysis.json and",
        "never imported, built or ran it.",
        "",
        "It has NO AUTHENTICATION: anyone who can reach it can call every function below.",
        "Keep it on localhost (127.0.0.1) and never expose it on a network.",
        "",
        "Run it from the repository root:",
        f"    {RUN_COMMAND}",
        "then point legacy2mcp at it:",
        f"    {INIT_COMMAND}",
        "",
        "Read-only functions are GET routes. Anything that may have a side effect is a POST,",
        "which legacy2mcp hides unless allow_write_operations: true is set.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "import logging",
        f"from typing import {', '.join(sorted(typing_names))}",
        "",
        f"from fastapi import FastAPI, HTTPException{', Query' if uses_query else ''}",
        "from fastapi.encoders import jsonable_encoder",
    ]
    if body_names:
        lines.append("from pydantic import BaseModel")
    # `isort: split` keeps the project's own imports in their own block, so the file
    # sorts cleanly whether or not the linter knows they are first-party.
    lines += ["", "# The analyzed project's modules.", "# isort: split"]
    lines += [f"import {m} as {_alias(m)}" for m in modules]
    lines += [
        "",
        'logger = logging.getLogger("legacy2mcp_wrapper")',
        "",
        f"app = FastAPI(title={(project + ' (legacy2mcp wrapper)')!r})",
        "",
        "",
        "def _l2m_failed(name: str) -> HTTPException:",
        '    logger.exception("wrapped function %s failed", name)',
        '    return HTTPException(status_code=500, detail="The wrapped function failed.")',
        "",
        "",
        "def _l2m_call(name: str, call: Callable[[], Any]) -> Any:",
        '    """Run a wrapped function. Any exception becomes a plain 500: no traceback is sent."""',
        "    try:",
        "        return jsonable_encoder(call())",
        "    except Exception:",
        "        raise _l2m_failed(name) from None",
    ]
    if "Awaitable" in typing_names:
        lines += [
            "",
            "",
            "async def _l2m_acall(name: str, call: Callable[[], Awaitable[Any]]) -> Any:",
            '    """The same as _l2m_call, for an async function."""',
            "    try:",
            "        return jsonable_encoder(await call())",
            "    except Exception:",
            "        raise _l2m_failed(name) from None",
        ]

    for r in routes:
        lines += ["", ""]
        body = body_names.get(r.function_id)
        if body:
            lines.append(f"class {body}(BaseModel):")
            lines += [f"    {p.name}: {_annotation(p, 'POST')}" for p in r.params] or ["    pass"]
            lines += ["", ""]
        for p in r.params:
            if p.needs_review:
                lines.append(f"# TODO(legacy2mcp): check the type of {p.name}; it had no usable annotation, so it is a string")
        summary = f", summary={r.summary!r}" if r.summary else ""
        lines.append(f"@app.{r.method.lower()}({r.path!r}, operation_id={r.operation_id!r}{summary})")
        prefix = "async def" if r.is_async else "def"
        if body:
            lines.append(f"{prefix} {r.operation_id}(body: {body}) -> Any:")
            lines.append("    arguments = body.model_dump(exclude_unset=True)")
        else:
            signature = ", ".join(f"{p.name}: {_annotation(p, 'GET')}" for p in r.params)
            lines.append(f"{prefix} {r.operation_id}({signature}) -> Any:")
            required = ", ".join(f"{p.name!r}: {p.name}" for p in r.params if p.required)
            lines.append(f"    arguments = {{{required}}}")
            for p in r.params:
                if not p.required:
                    lines += [f"    if {p.name} is not None:", f"        arguments[{p.name!r}] = {p.name}"]
        name = f"{r.module}.{r.qualname}"
        if r.is_async:
            lines.append(f"    return await _l2m_acall({name!r}, lambda: {_callee(r)}(**arguments))")
        else:
            lines.append(f"    return _l2m_call({name!r}, lambda: {_callee(r)}(**arguments))")
    return "\n".join(lines) + "\n"
