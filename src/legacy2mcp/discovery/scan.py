"""
Static (AST-only) scan of a repo's Python source for the three shapes
legacy2mcp already knows how to wrap: a SOAP client, a database/ORM layer,
or a plain HTTP route table (Flask/FastAPI). No network access, no
dependency on the scanned repo's own dependencies being importable --
everything here works directly off `ast.parse()`.

This is deliberately a heuristic, not a type checker: it resolves the easy,
common cases (literal paths, simple type-hinted params, same-file models)
and flags anything it can't pin down via `RouteParam.needs_review` /
`DbFinding.needs_review` rather than guessing silently. `discovery/llm.py`
can optionally improve on the flagged bits; `discovery/generate.py` always
surfaces them as `# TODO` comments either way.
"""

from __future__ import annotations

import ast
import builtins
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from legacy2mcp._url_userinfo import strip_url_userinfo

_SKIP_DIR_NAMES = {
    ".git", "venv", ".venv", "env", ".env", "node_modules", "__pycache__",
    "site-packages", "dist", "build", "migrations", "tests", "test",
}

_HTTP_METHOD_ATTRS = {"get", "post", "put", "patch", "delete"}
_SKIP_PARAM_NAMES = {"self", "request", "req", "response", "res", "db", "session"}
_FLASK_TYPED_PATH_RE = re.compile(r"<(?:\w+:)?(\w+)>")
_BRACE_PATH_RE = re.compile(r"\{(\w+)\}")
_PATH_CONVERTER_RE = re.compile(r"\{(\w+):\w+\}")

_APP_FACTORIES = {"FastAPI", "Flask"}
_ROUTE_GROUPS = {"APIRouter", "Blueprint"}
_PREFIX_CALLS = {"include_router", "register_blueprint", "mount"}

_SIMPLE_TYPE_MAP = {"int": "integer", "float": "number", "bool": "boolean", "str": "string"}

_DB_DRIVER_DIALECT = {
    "psycopg2": "postgres",
    "psycopg": "postgres",
    "pyodbc": "mssql",
    "oracledb": "oracle",
    "cx_Oracle": "oracle",
    "sqlite3": "sqlite",
    "pymysql": "mysql",
    "MySQLdb": "mysql",
    "mysql": "mysql",  # mysql.connector
    "snowflake": "snowflake",  # snowflake.connector
}

# The backend part of a SQLAlchemy URL scheme ("postgresql" in "postgresql+psycopg2://").
_DB_URL_DIALECT = {
    "postgresql": "postgres",
    "postgres": "postgres",
    "mssql": "mssql",
    "oracle": "oracle",
    "sqlite": "sqlite",
    "mysql": "mysql",
    "mariadb": "mysql",
    "snowflake": "snowflake",
}
_ENGINE_FACTORIES = {"create_engine", "create_async_engine"}

_COLUMN_FACTORIES = {"Column", "mapped_column"}
# The rule in Flask-SQLAlchemy's camel_to_snake_case(), which names the table of a
# model without a __tablename__: OrderItem is order_item, HTTPRequest is http_request.
_CAMEL_WORD_RE = re.compile(r"((?<=[a-z0-9])[A-Z]|(?!^)[A-Z](?=[a-z]))")


@dataclass
class RouteParam:
    name: str
    location: str = "query"  # "path" | "query" | "body"
    type: str = "string"
    required: bool = True
    needs_review: bool = False


@dataclass
class RouteFinding:
    name: str
    method: str
    path: str  # normalized to "{param}" placeholders
    description: str
    params: list[RouteParam] = field(default_factory=list)
    file: str = ""
    line: int = 0  # of the handler's `def`
    # Declared on a router or blueprint (or on something that may be one), not on
    # an app created in the same file.
    grouped: bool = False
    prefix_todo: str = ""  # why `path` may lack a prefix, for a review TODO


@dataclass
class SoapFinding:
    wsdl_url: str | None
    file: str


@dataclass
class DbTableFinding:
    table: str
    columns: list[str]
    file: str


@dataclass
class DbFinding:
    dialect: str | None
    tables: list[DbTableFinding] = field(default_factory=list)
    needs_review: bool = False
    # Set when the tables came from a live database (`init --db-dialect`): the
    # environment variable that holds its DSN, and the schema that was read.
    dsn_env: str | None = None
    db_schema: str | None = None
    # Set by a repo scan: the file whose driver import or create_engine() URL
    # gave the dialect. Only a sqlite dialect uses it, for a review TODO.
    dialect_file: str | None = None
    # Set by a repo scan: each server dialect found (driver import or URL) and
    # the first file it came from. More than one means the scan had to pick.
    server_dialects: dict[str, str] = field(default_factory=dict)


@dataclass
class ScanResult:
    routes: list[RouteFinding] = field(default_factory=list)
    soap: SoapFinding | None = None
    db: DbFinding | None = None


def _iter_python_files(root: Path):
    for path in root.rglob("*.py"):
        if any(part in _SKIP_DIR_NAMES for part in path.relative_to(root).parts[:-1]):
            continue
        yield path


def _parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="ignore"), filename=str(path))
    except (SyntaxError, ValueError):
        return None


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _call_name(node: ast.AST) -> str | None:
    """Best-effort dotted name of a Call's func, e.g. 'zeep.Client' or 'Client'."""
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _normalize_path(raw: str) -> tuple[str, list[str]]:
    """Flask '<int:id>' / '<id>' and FastAPI '{id}' -> uniform '{id}' placeholders."""
    names = _FLASK_TYPED_PATH_RE.findall(raw) or _BRACE_PATH_RE.findall(raw)
    normalized = _FLASK_TYPED_PATH_RE.sub(lambda m: "{" + m.group(1) + "}", raw)
    return normalized, names


def _path_param_type(raw_path: str, name: str) -> str:
    match = re.search(rf"<(\w+):{re.escape(name)}>", raw_path)
    if match:
        return _SIMPLE_TYPE_MAP.get(match.group(1), "string")
    return "string"


def _annotation_simple_type(annotation: ast.AST | None) -> str | None:
    if isinstance(annotation, ast.Name) and annotation.id in _SIMPLE_TYPE_MAP:
        return _SIMPLE_TYPE_MAP[annotation.id]
    return None


def _is_depends_default(default: ast.AST | None) -> bool:
    return isinstance(default, ast.Call) and _call_name(default.func) in {"Depends", "fastapi.Depends"}


def _find_class(tree: ast.Module, name: str) -> ast.ClassDef | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    return None


def _model_fields(class_def: ast.ClassDef) -> list[RouteParam]:
    """Dataclass/Pydantic-style body model: every annotated class attribute
    becomes a scalar body param. Non-simple-typed fields fall back to string
    and are flagged for manual review rather than silently mistyped."""
    params: list[RouteParam] = []
    for stmt in class_def.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            simple = _annotation_simple_type(stmt.annotation)
            params.append(
                RouteParam(
                    name=stmt.target.id,
                    location="body",
                    type=simple or "string",
                    required=stmt.value is None,
                    needs_review=simple is None,
                )
            )
    return params


def _request_args_params(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[RouteParam]:
    """Flask handlers typically don't take query params as function args at
    all -- they read `request.args` in the body (see the real-world test
    fixture in tests/mock_rest_service.py). Catch the common
    `request.args.get("x")` / `request.args["x"]` shapes so those params
    aren't silently dropped."""
    found: dict[str, RouteParam] = {}
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and _call_name(node.func) == "request.args.get" and node.args:
            # .get(...) never raises on a missing key, so this is always optional.
            name = _str_const(node.args[0])
            if name and name not in found:
                found[name] = RouteParam(name=name, location="query", type="string", required=False)
        elif isinstance(node, ast.Subscript) and _call_name(node.value) == "request.args":
            name = _str_const(node.slice)
            if name and name not in found:
                found[name] = RouteParam(name=name, location="query", type="string", required=True)
    return list(found.values())


def _route_params(tree: ast.Module, func: ast.FunctionDef | ast.AsyncFunctionDef, path_names: list[str], raw_path: str) -> list[RouteParam]:
    params: list[RouteParam] = []
    args = func.args
    positional = args.posonlyargs + args.args
    defaults_by_arg = dict(zip(positional[len(positional) - len(args.defaults):], args.defaults)) if args.defaults else {}

    for arg in positional:
        if arg.arg in _SKIP_PARAM_NAMES:
            continue
        if arg.arg in path_names:
            params.append(RouteParam(name=arg.arg, location="path", type=_path_param_type(raw_path, arg.arg), required=True))
            continue
        default = defaults_by_arg.get(arg)
        if _is_depends_default(default):
            continue

        simple = _annotation_simple_type(arg.annotation)
        if simple is not None:
            params.append(RouteParam(name=arg.arg, location="query", type=simple, required=default is None))
            continue

        # Non-simple annotation (e.g. a Pydantic model / dataclass) on a
        # body-carrying method is treated as the request body; resolve its
        # fields if the class is defined in this same file.
        model_name = arg.annotation.id if isinstance(arg.annotation, ast.Name) else None
        if model_name:
            model_class = _find_class(tree, model_name)
            if model_class is not None:
                params.extend(_model_fields(model_class))
                continue

        params.append(RouteParam(name=arg.arg, location="query", type="string", required=default is None, needs_review=True))

    existing_names = {p.name for p in params}
    params.extend(p for p in _request_args_params(func) if p.name not in existing_names)
    return params


def _decorator_route(dec: ast.AST) -> tuple[str, list[str]] | None:
    """Return (http_method, [raw_path]) for one matched route decorator, or None."""
    if not isinstance(dec, ast.Call):
        return None
    name = _call_name(dec.func)
    if not name:
        return None
    attr = name.rsplit(".", 1)[-1]

    if attr == "route":
        raw_path = _str_const(dec.args[0]) if dec.args else None
        if raw_path is None:
            return None
        methods = ["GET"]
        for kw in dec.keywords:
            if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                methods = [v.value.upper() for v in kw.value.elts if isinstance(v, ast.Constant) and isinstance(v.value, str)] or ["GET"]
        return methods, raw_path  # type: ignore[return-value]

    if attr in _HTTP_METHOD_ATTRS:
        raw_path = _str_const(dec.args[0]) if dec.args else None
        if raw_path is None:
            return None
        return [attr.upper()], raw_path  # type: ignore[return-value]

    return None


def _scan_routes(tree: ast.Module, file_label: str) -> list[RouteFinding]:
    findings: list[RouteFinding] = []
    apps = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
        and (_call_name(node.value.func) or "").rsplit(".", 1)[-1] in _APP_FACTORIES
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            matched = _decorator_route(dec)
            if matched is None:
                continue
            methods, raw_path = matched
            owner = _call_name(dec.func.value) if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) else None
            normalized_path, path_names = _normalize_path(raw_path)
            params = _route_params(tree, node, path_names, raw_path)
            description = (ast.get_docstring(node) or "").strip().splitlines()[0] if ast.get_docstring(node) else ""

            for method in methods:
                suffix = node.name if len(methods) == 1 else f"{node.name}_{method.lower()}"
                findings.append(
                    RouteFinding(
                        name=suffix,
                        method=method,
                        path=normalized_path,
                        description=description,
                        params=params,
                        file=file_label,
                        line=node.lineno,
                        grouped=owner not in apps,
                    )
                )
    return findings


def _scan_prefixes(tree: ast.Module) -> tuple[bool, bool]:
    """Whether the file puts routes under a prefix, and whether one of its prefixes
    isn't a plain string (`prefix=settings.API`), so that it can't be read."""
    found = unreadable = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = (_call_name(node.func) or "").rsplit(".", 1)[-1]
        prefix = next((kw.value for kw in node.keywords if kw.arg in {"prefix", "url_prefix"}), None)
        if name in _PREFIX_CALLS or (name in _ROUTE_GROUPS and prefix is not None):
            found = True
            unreadable = unreadable or not (prefix is None or isinstance(prefix, ast.Constant))
    return found, unreadable


def _add_route_prefixes(root: Path, routes: list[RouteFinding], unreadable: bool) -> list[RouteFinding]:
    """Put the prefix of the blueprint or router in front of each route. It can come
    from another file and a route can be served at more than one, so this takes what
    `analyze` works out. A route that may still lack its prefix gets a `prefix_todo`."""
    from legacy2mcp.analysis.analyzers.python import PythonAnalyzer
    from legacy2mcp.analysis.pipeline import run_analysis
    from legacy2mcp.analysis.walk import WalkError

    todo = "it may be missing a router or blueprint prefix that couldn't be read from the code."
    try:
        entry_points = run_analysis(root, analyzers=[PythonAnalyzer()]).entry_points
    except WalkError:  # the analyze extra isn't installed
        entry_points = []
        todo = (
            "it may be missing a router or blueprint prefix; install legacy2mcp[analyze] "
            "and re-run `init` to resolve it."
        )

    served: dict[tuple[str, int, str], list[str]] = {}
    for entry in entry_points:
        if entry.method and entry.path:
            path = _PATH_CONVERTER_RE.sub(r"{\1}", entry.path)
            served.setdefault((entry.file, entry.line, entry.method), []).append(path)

    prefixed: dict[int, list[RouteFinding]] = {}
    # Longest first: a handler can have both "/{id}" and "/", and every path ends like "/".
    for route in sorted(routes, key=lambda r: -len(r.path)):
        paths = served.get((Path(route.file).as_posix(), route.line, route.method), [])
        own = _PATH_CONVERTER_RE.sub(r"{\1}", route.path)
        matching = [path for path in paths if path.endswith(own)]
        for path in matching:
            paths.remove(path)
        # `@router.get("")` is served at the prefix itself, without a slash after it.
        prefixes = [path[: len(path) - len(own)] if own else path.rstrip("/") for path in matching]
        note = todo if route.grouped and (unreadable or not matching) else ""
        prefixed[id(route)] = [
            replace(route, path=prefix + route.path, prefix_todo=note) for prefix in prefixes or [""]
        ]
    return [new for route in routes for new in prefixed[id(route)]]


def _scan_soap(tree: ast.Module, file_label: str) -> SoapFinding | None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        if name in {"zeep.Client", "Client"} and node.args:
            wsdl_url = _str_const(node.args[0])
            if wsdl_url or name == "zeep.Client":
                # A WSDL literal in the scanned source can carry a username and
                # password before the `@`; remove that part here, when the
                # finding is recorded, so neither the generated config nor its
                # HTML report carries it. The rest of the URL is kept.
                if wsdl_url:
                    wsdl_url = strip_url_userinfo(wsdl_url)
                return SoapFinding(wsdl_url=wsdl_url, file=file_label)
    return None


def _prefer_dialect(current: str | None, found: str | None) -> str | None:
    """The dialect to keep once `found` has been seen: the latest one, except
    that sqlite never replaces a server driver. sqlite3 is in the standard
    library and gets imported for a cache or a test in repos whose real
    database is something else."""
    if found is None or (found == "sqlite" and current):
        return current
    return found


def _engine_url_dialect(call: ast.Call) -> str | None:
    """Dialect named by the literal URL passed to create_engine() /
    create_async_engine(); None for a URL held in a variable or env var."""
    name = _call_name(call.func)
    if not name or name.rsplit(".", 1)[-1] not in _ENGINE_FACTORIES:
        return None
    url = _str_const(call.args[0]) if call.args else None
    url = url or next((_str_const(kw.value) for kw in call.keywords if kw.arg == "url"), None)
    if not url or "://" not in url:
        return None
    return _DB_URL_DIALECT.get(url.split("://", 1)[0].split("+", 1)[0].lower())


def _last_name(node: ast.AST) -> str:
    """The last part of a dotted name: "Column" for `db.Column`."""
    return (_call_name(node) or "").rsplit(".", 1)[-1]


def _is_model(node: ast.AST) -> bool:
    return isinstance(node, ast.ClassDef) and any(_last_name(base) in {"Base", "Model"} for base in node.bases)


def _is_column(stmt: ast.Assign | ast.AnnAssign, models: set[str], known: set[str]) -> bool:
    """Whether a statement in a model's body declares a column: `id = Column(...)`,
    `id = db.Column(...)`, `id: Mapped[int] = mapped_column(...)` or `id: Mapped[int]`.

    A bare `Mapped[...]` of another model isn't one. `models` are the model classes
    in the file, and `known` the names it defines or imports: a quoted name that is
    in neither is a model from another file."""
    if stmt.value is not None:
        return isinstance(stmt.value, ast.Call) and _last_name(stmt.value.func) in _COLUMN_FACTORIES
    annotation = stmt.annotation
    if not isinstance(annotation, ast.Subscript) or _last_name(annotation.value) != "Mapped":
        return False
    names = {n.id for n in ast.walk(annotation.slice) if isinstance(n, ast.Name)}
    for quoted in filter(None, map(_str_const, ast.walk(annotation.slice))):
        names.update(re.findall(r"\w+", quoted))
    target = _str_const(annotation.slice) or ""
    return not names & models and not (target.isidentifier() and target not in known)


def _scan_db(tree: ast.Module, file_label: str) -> tuple[str | None, str | None, list[DbTableFinding]]:
    dialect: str | None = None
    url_dialect: str | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            url_dialect = _prefer_dialect(url_dialect, _engine_url_dialect(node))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _DB_DRIVER_DIALECT:
                    dialect = _prefer_dialect(dialect, _DB_DRIVER_DIALECT[root])
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if root in _DB_DRIVER_DIALECT:
                dialect = _prefer_dialect(dialect, _DB_DRIVER_DIALECT[root])

    tables: list[DbTableFinding] = []
    models = {node.name for node in ast.walk(tree) if _is_model(node)}
    known = set(dir(builtins))
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            known.update(alias.asname or alias.name for alias in stmt.names)
        elif isinstance(stmt, ast.ClassDef):
            known.add(stmt.name)

    for node in ast.walk(tree):
        if not _is_model(node):
            continue

        table_name = node.name.lower()
        if any(_last_name(base) == "Model" for base in node.bases):
            table_name = _CAMEL_WORD_RE.sub(r"_\1", node.name).lower().lstrip("_")
        columns: list[str] = []
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target = stmt.targets[0]
            elif isinstance(stmt, ast.AnnAssign):
                target = stmt.target
            else:
                continue
            if not isinstance(target, ast.Name):
                continue
            if target.id == "__tablename__":
                table_name = _str_const(stmt.value) or table_name
            elif _is_column(stmt, models, known):
                columns.append(target.id)

        if columns:
            tables.append(DbTableFinding(table=table_name, columns=columns, file=file_label))

    return dialect, url_dialect, tables


def scan_repo(root: Path) -> ScanResult:
    result = ScanResult()
    db_tables: list[DbTableFinding] = []
    db_dialect: str | None = None
    db_dialect_file: str | None = None
    url_dialect: str | None = None
    url_dialect_file: str | None = None
    server_dialects: dict[str, str] = {}
    has_prefixes = unreadable_prefix = False

    for path in _iter_python_files(root):
        tree = _parse(path)
        if tree is None:
            continue
        file_label = str(path.relative_to(root))

        result.routes.extend(_scan_routes(tree, file_label))
        found, unreadable = _scan_prefixes(tree)
        has_prefixes, unreadable_prefix = has_prefixes or found, unreadable_prefix or unreadable

        if result.soap is None:
            result.soap = _scan_soap(tree, file_label)

        dialect, file_url_dialect, tables = _scan_db(tree, file_label)
        kept = _prefer_dialect(db_dialect, dialect)
        if kept != db_dialect:
            db_dialect, db_dialect_file = kept, file_label
        kept = _prefer_dialect(url_dialect, file_url_dialect)
        if kept != url_dialect:
            url_dialect, url_dialect_file = kept, file_label
        for found in (dialect, file_url_dialect):
            if found and found != "sqlite":
                server_dialects.setdefault(found, file_label)
        db_tables.extend(tables)

    if result.routes and has_prefixes:
        result.routes = _add_route_prefixes(root, result.routes, unreadable_prefix)

    # A create_engine() URL names the database the app connects to, so it wins
    # over a driver import, except that a sqlite URL doesn't replace a server driver.
    if url_dialect and _prefer_dialect(db_dialect, url_dialect) == url_dialect:
        db_dialect, db_dialect_file = url_dialect, url_dialect_file

    if db_tables:
        result.db = DbFinding(
            dialect=db_dialect,
            tables=db_tables,
            needs_review=db_dialect is None,
            dialect_file=db_dialect_file,
            server_dialects=server_dialects,
        )

    return result
