"""
PHP analyzer for `legacy2mcp analyze`, built on tree-sitter. Nothing from the
scanned repo is included, required or run, and neither `php` nor `composer` is
ever invoked.

Entry points:

- Laravel: `Route::get/post/...` with array, `Controller@method`, invokable and
  closure handlers, `prefix`/`middleware`/`controller`/`namespace` groups,
  `resource`/`apiResource`, route files mounted from a provider or
  `bootstrap/app.php`, Artisan commands and the scheduler.
- Symfony: `#[Route]` attributes and `@Route` annotations.
- Plain PHP: a page that reads `$_GET`, `$_POST` or `$_REQUEST`.

PHP names a class by namespace, not by file, so a call can only be followed
once every file has been read. `PhpAnalyzer.analyze` records what a file
declares; `link_php`, called by the pipeline after the last file, resolves the
calls, side effects and routes against the whole repo.

The rule that shapes the call resolution: a call is resolved to a function in
the repo, recognised as a side effect, or on a list of calls known to change
nothing. Any other call is recorded as an `unresolved` effect, so a flow that
makes one is never reported read-only.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace

from legacy2mcp.analysis.analyzers.base import FileResult, Mount
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.analyzers.php.tables import (
    AUTH_WRITE,
    BUILDER_CALLBACK,
    BUILDER_FLUENT,
    BUILDER_READ,
    BUILDER_WRITE,
    CALLBACK_ARG,
    CALLBACK_METHODS,
    COLLECTION_ELEMENT,
    COLLECTION_INERT,
    COLLECTION_PLAIN,
    COLLECTION_SAME,
    COMMAND_INERT,
    CONTROLLER_INERT,
    DB_INERT,
    DELETE_ALIASES,
    EXTERNAL_BASES,
    EXTERNAL_TYPES,
    FACADES,
    FILE_WRITE_FUNCTIONS,
    INERT_FUNCTIONS,
    LARAVEL_HELPERS,
    MODEL_INERT,
    PROCESS_FUNCTIONS,
    REQUEST_INERT,
    REQUEST_INPUT,
    STORAGE_READ,
    STORAGE_WRITE,
)
from legacy2mcp.analysis.model import Class, EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_php
except ImportError:  # pragma: no cover - exercised only without the extra installed
    tree_sitter = None

UNRESOLVED = "unresolved"
MAIN = "<main>"
# What `#[IsGranted]` is recorded as; `risk/rules.py` counts it as authentication.
IS_GRANTED = "symfony.IsGranted"

_CLASS_NODES = {"class_declaration", "interface_declaration", "trait_declaration", "enum_declaration"}
_DECLARATIONS = {*_CLASS_NODES, "function_definition"}
_CLOSURES = {"anonymous_function", "anonymous_function_creation_expression", "arrow_function"}
_METHOD_CALLS = {"member_call_expression", "nullsafe_member_call_expression"}
_PROPERTY_READS = {"member_access_expression", "nullsafe_member_access_expression"}
_NAMES = {"name", "qualified_name", "relative_name"}
_INCLUDES = {"include_expression", "include_once_expression", "require_expression", "require_once_expression"}
_STRINGS = {"string", "encapsed_string", "heredoc", "nowdoc"}
_LITERALS = {*_STRINGS, "integer", "float", "boolean", "array_creation_expression", "shell_command_expression"}
_SUPERGLOBALS = {"$_GET": "query", "$_POST": "form", "$_REQUEST": None}
_FILTER_INPUT = {"INPUT_GET": "query", "INPUT_POST": "form"}
_VERBS = ("get", "post", "put", "patch", "delete", "options")
_RELATIONS = {
    "hasmany": True, "belongstomany": True, "hasmanythrough": True, "morphmany": True, "morphtomany": True,
    "morphedbymany": True, "hasone": False, "belongsto": False, "hasonethrough": False, "morphone": False,
}
# Resource action -> (method, path after the resource). `update` also answers
# PATCH; it is one action, so it is listed once.
_RESOURCE_ACTIONS = (
    ("index", "GET", ""), ("create", "GET", "/create"), ("store", "POST", ""), ("show", "GET", "/{id}"),
    ("edit", "GET", "/{id}/edit"), ("update", "PUT", "/{id}"), ("destroy", "DELETE", "/{id}"),
)
_PLACEHOLDER = "{}"  # a part of a string that isn't known until run time
_MAX_DEPTH = 60  # nested expressions followed when working out a type or a string
_MAX_STRINGS = 8  # possible values followed for one string
_MAX_TARGETS = 12  # implementations followed for one call
# Statements that only set up a connection. `SET PASSWORD` and the like are left out.
_SQL_SETUP_RE = re.compile(
    r"\s*(?:SET\s+(?:NAMES|CHARACTER\s+SET|SESSION|SQL_MODE|TIME_ZONE)\b|USE\s|START\s+TRANSACTION|BEGIN\s*;?\s*$"
    r"|DESC(?:RIBE)?\s)[^;]*;?\s*$", re.IGNORECASE)
_ANNOTATION_PATH_RE = re.compile(r"@Route\(\s*(?:path\s*=\s*)?\"([^\"]*)\"([^)]*)")
_ANNOTATION_METHODS_RE = re.compile(r"methods\s*=\s*(\{[^}]*\}|\"[^\"]*\")")
_ANNOTATION_GRANTED_RE = re.compile(r"@IsGranted\(\s*\"([^\"]*)\"")
_PUBLIC_ATTRIBUTES = {"PUBLIC_ACCESS", "IS_AUTHENTICATED_ANONYMOUSLY"}


def available() -> bool:
    return tree_sitter is not None


# -- small tree helpers -----------------------------------------------------


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _line(node) -> int:
    return node.start_point[0] + 1


def _walk(node, stop: Iterable[str] = ()) -> Iterator:
    """`node` and everything below it in source order, without going into a
    node whose type is in `stop` (unless it is `node` itself)."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        if current.type in stop and current != node:
            continue
        stack.extend(reversed(current.named_children))


def _first_error(root) -> int:
    """Line of the first syntax error, looking at punctuation too."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.is_error or node.is_missing:
            return _line(node)
        stack.extend(child for child in reversed(node.children) if child.has_error)
    return _line(root)


def _field(node, name: str):
    return node.child_by_field_name(name)


def _short(name: str) -> str:
    return name.rpartition("\\")[2]


def _args(call) -> list[tuple[str, object]]:
    """(name or "", value node) of each argument. A `...$spread` keeps its node."""
    args = _field(call, "arguments") or _field(call, "parameters")
    if args is None:
        args = next((c for c in call.named_children if c.type == "arguments"), None)
    out = []
    for arg in args.named_children if args is not None else ():
        if arg.type != "argument":
            continue
        name = _field(arg, "name")
        values = [c for c in arg.named_children if c.type != "reference_modifier" and c != name]
        if values:
            out.append((_text(name), values[-1]))
    return out


def _positional(call) -> list:
    return [value for name, value in _args(call) if not name]


def _array_items(node) -> list[tuple[object | None, object]]:
    """(key node or None, value node) of each element of an array literal."""
    out = []
    for item in node.named_children if node is not None and node.type == "array_creation_expression" else ():
        parts = [c for c in item.named_children if c.type != "by_ref"]
        if item.type == "array_element_initializer" and parts:
            out.append((parts[0], parts[-1]) if len(parts) > 1 else (None, parts[0]))
    return out


def _literal(node, kinds: Iterable[str] = _STRINGS) -> str | None:
    """The value of a string with nothing interpolated, else None."""
    if node is None or node.type not in kinds:
        return None
    body = _field(node, "value") if node.type in {"heredoc", "nowdoc"} else node
    out = []
    for part in body.named_children if body is not None else ():
        if part.type in {"string_content", "string_value", "nowdoc_string"}:
            out.append(_text(part))
        elif part.type == "escape_sequence":
            out.append(_unescape(_text(part)))
        elif part.type != "comment":
            return None
    return "".join(out)


def _unescape(sequence: str) -> str:
    return {"\\n": "\n", "\\t": "\t", "\\r": "\r"}.get(sequence, sequence[1:])


def _doc_above(node) -> str:
    prev = node.prev_named_sibling
    return _text(prev) if prev is not None and prev.type == "comment" else ""


def _doc_line(comment: str) -> str:
    """First sentence line of a `/** ... */` block."""
    if not comment.startswith("/**"):
        return ""
    for line in comment[3:].removesuffix("*/").splitlines():
        line = line.strip().lstrip("*").strip()
        if line.startswith("@"):
            return ""
        if line:
            return line
    return ""


def _attributes(node) -> list:
    attrs = _field(node, "attributes")
    return [a for a in _walk(attrs) if a.type == "attribute"] if attrs is not None else []


def _join(prefix: str, path: str) -> str:
    joined = "/".join(p for p in (prefix.strip("/"), path.strip("/")) if p)
    return f"/{joined}"


# -- what the repo declares -------------------------------------------------


@dataclass(frozen=True)
class _Type:
    """What is known about a value. `kind` is "object" for a class (`name` is
    its full name), or one of the library roles in `EXTERNAL_TYPES`, where
    `name` is the model, table or base URL it works on."""

    kind: str
    name: str = ""
    exact: bool = False  # `new X`: not a subclass of X


_SCALAR = _Type("scalar")
_NULL = _Type("null")
_VALUE = _Type("value")
_CLOSURE = _Type("closure")


@dataclass
class _Names:
    """How names are read from one point in a file: its namespace and `use`s."""

    namespace: str = ""
    classes: dict[str, str] = field(default_factory=dict)  # lower-case alias -> full name
    functions: dict[str, str] = field(default_factory=dict)

    def cls(self, name: str) -> str:
        if name.startswith("\\"):
            return name[1:]
        head, sep, rest = name.partition("\\")
        if head.lower() == "namespace" and sep:
            return f"{self.namespace}\\{rest}".lstrip("\\")
        if head.lower() in self.classes:
            return self.classes[head.lower()] + sep + rest
        return f"{self.namespace}\\{name}".lstrip("\\")

    def function(self, name: str) -> list[str]:
        """Full names a function call can mean, in the order PHP tries them."""
        if name.startswith("\\"):
            return [name[1:]]
        if "\\" in name:
            return [self.cls(name)]
        if name.lower() in self.functions:
            return [self.functions[name.lower()]]
        return [f"{self.namespace}\\{name}", name] if self.namespace else [name]


@dataclass
class _Method:
    name: str
    key: str  # "<file>::<Class.method>"
    returns: _Type | None = None
    abstract: bool = False
    private: bool = False
    many: bool = False  # an Eloquent relation to several rows


@dataclass
class _ClassInfo:
    name: str  # full name
    qualname: str  # as used in `Function.qualname`
    file: str
    line: int
    kind: str  # "class" | "interface" | "trait" | "enum"
    abstract: bool = False
    parent: str = ""
    interfaces: list[str] = field(default_factory=list)
    traits: list[str] = field(default_factory=list)
    methods: dict[str, _Method] = field(default_factory=dict)
    properties: dict[str, _Type | None] = field(default_factory=dict)
    strings: dict[str, str] = field(default_factory=dict)  # constants and property defaults
    # `$this->middleware('auth')->only(...)`: (names, only or None, except)
    middleware: list[tuple[list[str], set[str] | None, set[str]]] = field(default_factory=list)


@dataclass
class PhpUnit:
    """One parsed file, kept as text between the two passes: the syntax trees
    of a whole repo would take far more memory than its source."""

    rel: str
    source: bytes
    scopes: list[tuple[int, _Names]] = field(default_factory=list)  # (first byte, names)
    classes: dict[int, _ClassInfo] = field(default_factory=dict)  # by first byte
    functions: dict[int, tuple[str, str]] = field(default_factory=dict)  # first byte -> (full name, qualname)
    conditional: set[str] = field(default_factory=set)  # functions declared inside an `if`, by lower-case full name
    broken: int = 0  # line of the first syntax error, 0 when there is none

    def names(self, node) -> _Names:
        found = self.scopes[0][1]
        for start, names in self.scopes:
            if start > node.start_byte:
                break
            found = names
        return found


def _scopes(root) -> list[tuple[int, _Names]]:
    current = _Names()
    scopes = [(0, current)]
    stack = list(reversed(root.named_children))
    while stack:
        node = stack.pop()
        if node.type == "namespace_definition":
            current = _Names(namespace=_text(_field(node, "name")))
            scopes.append((node.start_byte, current))
            body = _field(node, "body")
            stack.extend(reversed(body.named_children if body is not None else []))
        elif node.type == "namespace_use_declaration":
            _read_use(node, current)
    return scopes


def _read_use(node, names: _Names) -> None:
    prefix = next((_text(c) for c in node.named_children if c.type == "namespace_name"), "")
    whole = {c.type for c in node.children} & {"function", "const"}
    for clause in _walk(node):
        if clause.type != "namespace_use_clause":
            continue
        kinds = whole | ({c.type for c in clause.children} & {"function", "const"})
        parts = [c for c in clause.named_children if c.type in _NAMES]
        if not parts or "const" in kinds:
            continue
        target = _text(parts[0]).lstrip("\\")
        if prefix:
            target = f"{prefix.strip(chr(92))}\\{target}"
        alias = _field(clause, "alias")
        if alias is None:
            aliasing = next((c for c in clause.named_children if c.type == "namespace_aliasing_clause"), None)
            alias = aliasing.named_children[0] if aliasing is not None else None
        name = _text(alias) or _short(target)
        (names.functions if "function" in kinds else names.classes)[name.lower()] = target


def _type_of_node(node, names: _Names, owner: str) -> _Type | None:
    """The declared type, or None when it doesn't name exactly one class."""
    if node is None:
        return None
    if node.type == "optional_type":
        return _type_of_node(node.named_children[0], names, owner) if node.named_children else None
    if node.type == "union_type":
        parts = [c for c in node.named_children if _text(c).lower() != "null"]
        return _type_of_node(parts[0], names, owner) if len(parts) == 1 else None
    if node.type == "primitive_type":
        scalar = _text(node).lower() in {"int", "string", "float", "bool", "void", "false", "true"}
        return _SCALAR if scalar else None
    if node.type in {"named_type", *_NAMES}:
        name = _text(node)
        if name.lower() in {"self", "static"}:
            return _Type("object", owner) if owner else None
        return _Type("object", names.cls(name))
    return None


def _returned(body) -> list:
    """The expressions a function returns, not those of closures inside it."""
    stop = {*_DECLARATIONS, *_CLOSURES, "anonymous_class"}
    return [n.named_children[0] for n in _walk(body, stop) if n.type == "return_statement" and n.named_children]


def _new_class(node):
    """The name node of `new X(...)`, or None for `new $x` and `new class`."""
    first = next((c for c in node.named_children if c.type != "arguments"), None)
    return first if first is not None and first.type in _NAMES else None


def _infer_return(body, names: _Names, owner: str) -> tuple[_Type | None, bool]:
    """(type, relation to many) of a method that declares none, for the shapes
    where the body says it: `return $this`, `return new X`, and an Eloquent
    relation such as `return $this->hasMany(Item::class)`."""
    found: set[_Type] = set()
    many = False
    for value in _returned(body):
        if _text(value) == "$this":
            found.add(_Type("object", owner))
            continue
        if value.type == "object_creation_expression" and (name := _new_class(value)) is not None:
            found.add(_Type("object", names.cls(_text(name)), exact=True))
            continue
        relation = value
        while relation.type in _METHOD_CALLS and _text(_field(relation, "object")) != "$this":
            relation = _field(relation, "object")
        method = _text(_field(relation, "name")).lower() if relation.type in _METHOD_CALLS else ""
        args = _positional(relation) if method in _RELATIONS else []
        if not args or args[0].type != "class_constant_access_expression":
            return None, False
        found.add(_Type("builder", names.cls(_text(args[0].named_children[0]))))
        many = _RELATIONS[method]
    return (found.pop(), many) if len(found) == 1 else (None, False)


def _declare_class(node, names: _Names, rel: str, taken: set[str]) -> _ClassInfo | None:
    short = _text(_field(node, "name"))
    if not short:
        return None
    full = f"{names.namespace}\\{short}".lstrip("\\")
    qualname = full if short in taken else short
    taken.add(short)
    info = _ClassInfo(full, qualname, rel, _line(node), node.type.removesuffix("_declaration"),
                      abstract=any(c.type == "abstract_modifier" for c in node.children))
    for clause in node.named_children:
        parents = [names.cls(_text(c)) for c in clause.named_children if c.type in _NAMES]
        if clause.type == "base_clause" and info.kind == "interface":
            info.interfaces += parents
        elif clause.type == "base_clause" and parents:
            info.parent = parents[0]
        elif clause.type == "class_interface_clause":
            info.interfaces += parents
    body = _field(node, "body")
    assigned: dict[str, list[_Type | None]] = {}
    for member in body.named_children if body is not None else ():
        if member.type == "use_declaration":
            info.traits += [names.cls(_text(c)) for c in member.named_children if c.type in _NAMES]
        elif member.type == "const_declaration":
            for const in member.named_children:
                if const.type == "const_element" and (value := _literal(const.named_children[-1])) is not None:
                    info.strings[_text(const.named_children[0])] = value
        elif member.type == "property_declaration":
            declared = _type_of_node(_field(member, "type"), names, full)
            for element in member.named_children:
                if element.type != "property_element":
                    continue
                name = _text(element.named_children[0]).lstrip("$")
                if _field(member, "type") is not None:
                    info.properties[name] = declared
                value = _literal(element.named_children[-1])
                if value is not None:
                    info.strings[f"${name}"] = value
        elif member.type == "method_declaration":
            _declare_method(member, names, info, assigned)
    for name, types in assigned.items():
        # An untyped property is what the class puts in it, if that is always the same.
        if name not in info.properties:
            info.properties[name] = _merge(types)
    return info


def _declare_method(node, names: _Names, info: _ClassInfo, assigned: dict[str, list[_Type | None]]) -> None:
    name = _text(_field(node, "name"))
    body = _field(node, "body")
    returns = _type_of_node(_field(node, "return_type"), names, info.name)
    many = False
    if body is not None:
        inferred, many = _infer_return(body, names, info.name)
        if inferred is not None and (_field(node, "return_type") is None or inferred.kind == "builder"):
            returns = inferred
    modifiers = {_text(c).lower() for c in node.children if c.type.endswith("modifier")}
    info.methods[name.lower()] = _Method(name, f"{info.file}::{info.qualname}.{name}", returns,
                                         abstract=body is None, private="private" in modifiers, many=many)
    params: dict[str, _Type | None] = {}
    for param in _parameters(node):
        declared = _type_of_node(_field(param, "type"), names, info.name)
        params[_text(_field(param, "name"))] = declared
        if param.type == "property_promotion_parameter":
            info.properties[_text(_field(param, "name")).lstrip("$")] = declared
    for inner in _walk(body, _DECLARATIONS) if body is not None else ():
        if inner.type == "assignment_expression":
            left, right = _field(inner, "left"), _field(inner, "right")
            if left.type == "member_access_expression" and _text(_field(left, "object")) == "$this":
                value = params.get(_text(right))
                if right.type == "object_creation_expression" and (cls := _new_class(right)) is not None:
                    value = _Type("object", names.cls(_text(cls)), exact=True)
                elif right.type == "null":
                    value = _NULL
                assigned.setdefault(_text(_field(left, "name")), []).append(value)
        elif inner.type in _METHOD_CALLS and name == "__construct":
            _declare_middleware(inner, names, info)


def _declare_middleware(call, names: _Names, info: _ClassInfo) -> None:
    """`$this->middleware('auth')->only('store')` in a controller's constructor."""
    if _text(_field(call, "name")) != "middleware" or _text(_field(call, "object")) != "$this":
        return
    only: set[str] | None = None
    excepted: set[str] = set()
    outer = call.parent
    while outer is not None and outer.type in _METHOD_CALLS:
        listed = {s.lower() for s in _string_list(_positional(outer))}
        if _text(_field(outer, "name")) == "only":
            only = listed
        elif _text(_field(outer, "name")) == "except":
            excepted = listed
        outer = outer.parent
    info.middleware.append((_middleware_names(_positional(call), names), only, excepted))


def _parameters(node) -> list:
    params = _field(node, "parameters")
    kinds = {"simple_parameter", "property_promotion_parameter", "variadic_parameter"}
    return [p for p in params.named_children if p.type in kinds] if params is not None else []


def _string_list(nodes: Iterable) -> list[str]:
    """The literal strings among `nodes`, looking inside array literals."""
    out = []
    for node in nodes:
        values = [v for _, v in _array_items(node)] if node.type == "array_creation_expression" else [node]
        out += [s for s in map(_literal, values) if s is not None]
    return out


def _middleware_names(nodes: Iterable, names: _Names) -> list[str]:
    """Middleware as written. Parameters are kept for `auth` only: the rules
    judge a middleware by its name, and `throttle:login` is not a login check."""
    out = []
    for node in nodes:
        values = [v for _, v in _array_items(node)] if node.type == "array_creation_expression" else [node]
        for value in values:
            if value.type == "class_constant_access_expression":
                name = names.cls(_text(value.named_children[0]))
                # Laravel's own class for `guest`: it turns signed-in users away.
                out.append("guest" if _short(name) == "RedirectIfAuthenticated" else name.replace("\\", "."))
            elif (text := _literal(value)) is not None:
                alias, _, _parameters_text = text.partition(":")
                if alias == "auth" or alias.startswith("auth."):
                    out.append(text.replace("auth.", "auth:", 1))
                else:
                    out.append(alias)
    return out


def _merge(types: Iterable[_Type | None]) -> _Type | None:
    """The one type a value has when it can come from several places, or None."""
    found = [t for t in types if t != _NULL]
    if not found or any(t is None for t in found):
        return None
    first = found[0]
    if any(t.kind != first.kind for t in found):
        return None
    if all(t.name.lower() == first.name.lower() for t in found):
        return first if all(t.exact for t in found) else replace(first, exact=False)
    return None if first.kind == "object" else _Type(first.kind)


class _Program:
    """Every class and function the repo declares, by the name PHP knows it by."""

    def __init__(self, units: list[PhpUnit]):
        self.files = {u.rel for u in units}
        self.classes: dict[str, list[_ClassInfo]] = {}
        self.functions: dict[str, list[str]] = {}
        self.children: dict[str, list[_ClassInfo]] = {}
        self.laravel = False
        for unit in units:
            for info in unit.classes.values():
                self.classes.setdefault(info.name.lower(), []).append(info)
                for parent in (info.parent, *info.interfaces, *info.traits):
                    if parent:
                        self.children.setdefault(parent.lower(), []).append(info)
            for full, qualname in unit.functions.values():
                self.functions.setdefault(full.lower(), []).append(f"{unit.rel}::{qualname}")
            self.laravel |= any(target.startswith("Illuminate\\")
                                for _, names in unit.scopes for target in names.classes.values())
        self.commands: dict[str, list[_ClassInfo]] = {}
        users = []
        for infos in self.classes.values():
            for info in infos:
                base = self.base(info)
                if base == "command" and (name := self.command_name(info)):
                    self.commands.setdefault(name, []).append(info)
                if base == "model" and self.external_parent(info).lower().endswith("auth\\user"):
                    users.append(info)
        self.user = _Type("object", users[0].name) if len(users) == 1 else None

    def cls(self, name: str) -> _ClassInfo | None:
        found = self.classes.get(name.lower(), [])
        return found[0] if len(found) == 1 else None

    def declared(self, name: str) -> bool:
        return name.lower() in self.classes

    def lineage(self, info: _ClassInfo) -> list[_ClassInfo]:
        """The class, its traits, then the same for each parent in the repo."""
        out: list[_ClassInfo] = []
        current: _ClassInfo | None = info
        while current is not None and current not in out:
            todo = [current]
            while todo:
                part = todo.pop(0)
                if part not in out:
                    out.append(part)
                    todo += [t for t in map(self.cls, part.traits) if t is not None]
                    if part.kind == "interface":
                        todo += [i for i in map(self.cls, part.interfaces) if i is not None]
            current = self.cls(current.parent) if current.parent else None
        return out

    def external_parent(self, info: _ClassInfo) -> str:
        """The first parent that the repo doesn't declare exactly once, or ""."""
        for part in self.lineage(info):
            if part.parent and self.cls(part.parent) is None:
                return part.parent
        return ""

    def base(self, info: _ClassInfo) -> str:
        """The library role a class inherits: "model", "controller", ... "none"
        when it has no outside parent, and "" when that parent isn't known."""
        parent = self.external_parent(info)
        if not parent:
            return "none"
        if self.declared(parent):
            return ""
        if parent.endswith(("Exception", "Error")):
            return "value"
        return EXTERNAL_BASES.get(parent.lower(), "")

    def method(self, info: _ClassInfo, name: str) -> _Method | None:
        """The method PHP would find: one with a body, before an interface's."""
        found = [m for part in self.lineage(info) if (m := part.methods.get(name.lower())) is not None]
        return next((m for m in found if not m.abstract), found[0] if found else None)

    def property(self, info: _ClassInfo, name: str) -> _Type | None:
        for part in self.lineage(info):
            if name in part.properties:
                return part.properties[name]
        return None

    def descendants(self, info: _ClassInfo) -> list[_ClassInfo]:
        out: list[_ClassInfo] = []
        todo = list(self.children.get(info.name.lower(), []))
        while todo:
            child = todo.pop(0)
            if child not in out:
                out.append(child)
                todo += self.children.get(child.name.lower(), [])
        return out

    def targets(self, info: _ClassInfo, name: str, exact: bool) -> list[_Method] | None:
        """Every method in the repo a call can run, or None when it can also run
        something that isn't visible. An object typed as a parent class or an
        interface may be any of the classes below it."""
        found = self.method(info, name)
        if found is None and info.kind != "trait":
            return None
        below = [] if exact or (found is not None and found.private) else self.descendants(info)
        out = [found] if found is not None and not found.abstract else []
        for child in below:
            method = self.method(child, name)
            if method is None and found is None:
                return None  # a trait calling something not every class using it has
            if method is not None and not method.abstract and method not in out:
                out.append(method)
        return out if 0 < len(out) <= _MAX_TARGETS else None

    def command_name(self, info: _ClassInfo) -> str:
        text = info.strings.get("$signature") or info.strings.get("$name") or ""
        return text.split("{", 1)[0].strip().split(" ", 1)[0]

    def command(self, name: str) -> _Method | None:
        """The method that runs for `artisan <name>`."""
        found = self.commands.get(name.strip().split(" ", 1)[0], [])
        return self.runner(found[0]) if len(found) == 1 else None

    def runner(self, info: _ClassInfo) -> _Method | None:
        """What a command or a queued job runs."""
        for name in ("handle", "fire", "__invoke"):
            if (method := self.method(info, name)) is not None and not method.abstract:
                return method
        return None

    def normalize(self, found: _Type | None) -> _Type | None:
        """A class the repo doesn't declare, as the library role it is known for."""
        if found is None or found.kind != "object" or self.declared(found.name):
            return found
        name = found.name.lower()
        if name in EXTERNAL_TYPES:
            return _Type(EXTERNAL_TYPES[name])
        if name.startswith("illuminate\\database\\eloquent\\relations\\"):
            return _Type("builder")
        if name.startswith("stripe\\"):
            return _Type("stripe")
        if name.startswith(("paypal\\", "paypalcheckoutsdk\\", "paypalhttp\\", "paypalserversdklib\\")):
            return _Type("paypal")
        if name.endswith(("exception", "error")) or name == "throwable":
            return _VALUE
        return found


# -- calls and side effects of one function ---------------------------------


@dataclass
class _Outcome:
    """What a call does. A call with no outcome could not be resolved."""

    returns: _Type | None = None
    effects: list[SideEffect] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)  # functions in the repo it runs
    queued: list[str] = field(default_factory=list)  # functions in the repo it enqueues


class _Body:
    """Calls, side effects and request inputs of one function, or of the
    top-level code of a file. A closure runs as part of what it is written in."""

    def __init__(self, program: _Program, unit: PhpUnit, node, owner: _ClassInfo | None,
                 skip: Iterable[int] = ()):
        self.program = program
        self.unit = unit
        self.node = node
        self.owner = owner
        self.names = unit.names(node)
        self.skip = set(skip)
        self.calls: dict[str, int] = {}
        self.effects: list[SideEffect] = []
        self.params: dict[str, Param] = {}
        self._outcomes: dict[int, _Outcome | None] = {}
        self._types: dict[int, _Type | None] = {}
        self._open: set[str] = set()  # variables being worked out, to stop at a cycle
        self._depth = 0
        self.nodes = [n for n in _walk(node, _DECLARATIONS) if n == node or n.type not in _DECLARATIONS]
        if self.skip:
            hidden = {n.id for s in self.nodes if s.id in self.skip for n in _walk(s)}
            self.nodes = [n for n in self.nodes if n.id not in hidden]
        self.bindings = self._bind()

    # -- variables ----------------------------------------------------------

    def _bind(self) -> dict[str, list[tuple[str, object]]]:
        """Every place each variable gets a value. The order is not used: a
        variable has a type only when all of them agree on it."""
        out: dict[str, list[tuple[str, object]]] = {}

        def add(node, how: str, value: object = None) -> None:
            if node is not None and node.type == "by_ref":
                node = node.named_children[0]
            if node is not None and node.type == "variable_name":
                out.setdefault(_text(node), []).append((how, value))
            elif node is not None and node.type in {"list_literal", "array_creation_expression", "pair"}:
                for inner in _walk(node):
                    if inner.type == "variable_name":
                        out.setdefault(_text(inner), []).append(("unknown", None))

        for n in self.nodes:
            if n.type in {"assignment_expression", "reference_assignment_expression"}:
                add(_field(n, "left"), "value", _field(n, "right"))
            elif n.type == "augmented_assignment_expression":
                operator = _text(_field(n, "operator")) or _text(n.children[1])
                how = {".=": "append", "??=": "value"}.get(operator, "scalar")
                add(_field(n, "left"), how, _field(n, "right"))
            elif n.type == "foreach_statement":
                parts = n.named_children
                target = parts[1] if len(parts) > 1 else None
                if target is not None and target.type == "pair":
                    add(target.named_children[0], "scalar")
                    target = target.named_children[-1]
                add(target, "element", parts[0])
            elif n.type == "catch_clause":
                types = _field(n, "type")
                add(_field(n, "name"), "caught", types.named_children if types is not None else [])
            elif n.type in {"global_declaration", "function_static_declaration"}:
                for inner in _walk(n):
                    add(inner if inner.type == "variable_name" else None, "unknown")
            elif n.type in _CLOSURES or n == self.node:
                for index, param in enumerate(_parameters(n)):
                    if index == 0 and n == self.node and self._is_scope(n):
                        add(_field(param, "name"), "typed", _Type("builder", self.owner.name))
                    elif _field(param, "type") is not None and param.type != "variadic_parameter":
                        owner = self.owner.name if self.owner else ""
                        add(_field(param, "name"), "typed", _type_of_node(_field(param, "type"), self.names, owner))
                    elif n.type in _CLOSURES and n != self.node:
                        add(_field(param, "name"), "callback", (n, index))
                    else:
                        add(_field(param, "name"), "unknown")
        return out

    def _is_scope(self, node) -> bool:
        """`scopeOpen($query)` on a model: Laravel passes it the query so far."""
        return self.owner is not None and _text(_field(node, "name")).lower().startswith("scope") \
            and self.program.base(self.owner) == "model"

    def _variable(self, name: str) -> _Type | None:
        if name in self._open or name not in self.bindings:
            return None
        self._open.add(name)
        try:
            return _merge([self._bound(how, value) for how, value in self.bindings[name]])
        finally:
            self._open.discard(name)

    def _bound(self, how: str, value) -> _Type | None:
        if how == "value":
            return self.type(value)
        if how in {"scalar", "append"}:
            return _SCALAR
        if how == "typed":
            return self.program.normalize(value)
        if how == "element":
            return self._element(self.type(value))
        if how == "caught":
            return _merge([self.program.normalize(_type_of_node(v, self.names, "")) for v in value])
        if how == "callback":
            return self._callback_param(*value)
        return None

    def _element(self, collection: _Type | None) -> _Type | None:
        """One item of an Eloquent result."""
        if collection is None or collection.kind not in {"collection", "builder"} or not collection.name:
            return None
        return self._row(collection.name)

    def _row(self, name: str) -> _Type:
        """A row of a query on a model, or of `DB::table('x')`, which is plain data."""
        return _Type("object", name) if self.program.declared(name) else _SCALAR

    def _callback_param(self, closure, index: int) -> _Type | None:
        """What Laravel passes a closure: `where(function ($q) ...)`, `each(fn ($order) ...)`."""
        node, nested = closure.parent, False
        while node is not None and node.type in {"argument", "arguments", "array_element_initializer",
                                                 "array_creation_expression"}:
            nested |= node.type == "array_creation_expression"
            node = node.parent
        if node is None or node.type not in {*_METHOD_CALLS, "scoped_call_expression"}:
            return None
        receiver = self._receiver(node)
        method = _text(_field(node, "name")).lower()
        if receiver is not None and receiver.kind == "object":
            info = self.program.cls(receiver.name)
            if info is not None and self.program.base(info) == "model":
                receiver = _Type("builder", receiver.name)
        if receiver is None:
            return None
        if receiver.kind == "builder":
            if nested or method in {"wherehas", "orwherehas", "wheredoesnthave", "withcount", "withwherehas"}:
                return _Type("builder") if index == 0 else None  # a query on some related model
            if method in {"chunk", "chunkbyid"}:
                return _Type("collection", receiver.name) if index == 0 else None
            if method in {"each", "eachbyid"}:
                return self._element(receiver) if index == 0 else _SCALAR
            return receiver if index == 0 and method in BUILDER_FLUENT else None
        if receiver.kind == "collection":
            return self._element(receiver) if index == (1 if method == "reduce" else 0) else None
        return None

    # -- types --------------------------------------------------------------

    def type(self, node) -> _Type | None:
        """What `node` evaluates to, or None when that can't be told."""
        if node is None:
            return None
        if node.id in self._types:
            return self._types[node.id]
        if self._depth > _MAX_DEPTH:
            return None
        self._depth += 1
        try:
            found = self.program.normalize(self._type(node))
        finally:
            self._depth -= 1
        if not self._open:  # inside a cycle the answer is only good for this lookup
            self._types[node.id] = found
        return found

    def _type(self, node) -> _Type | None:
        kind = node.type
        if kind == "variable_name":
            name = _text(node)
            if name != "$this":
                return self._variable(name)
            if self.owner is None or self._in_anonymous_class(node):
                return None
            return _Type("object", self.owner.name)
        if kind in _LITERALS:
            return _SCALAR
        if kind == "null":
            return _NULL
        if kind in _CLOSURES:
            return _CLOSURE
        if kind == "object_creation_expression":
            name = _new_class(node)
            return self._outcome_type(node) if name is not None else None
        if kind in {"parenthesized_expression", "clone_expression", "error_suppression_expression"}:
            return self.type(node.named_children[0]) if node.named_children else None
        if kind == "assignment_expression":
            return self.type(_field(node, "right"))
        if kind == "conditional_expression":
            branches = [_field(node, "body") or _field(node, "condition"), _field(node, "alternative")]
            return _merge([self.type(b) for b in branches])
        if kind == "binary_expression":
            if _text(_field(node, "operator")) == "??":
                return _merge([self.type(_field(node, "left")), self.type(_field(node, "right"))])
            return _SCALAR
        if kind in _PROPERTY_READS:
            return self._property(self.type(_field(node, "object")), _text(_field(node, "name")))
        if kind == "scoped_property_access_expression":
            owner = self._scope(_field(node, "scope"))
            info = self.program.cls(owner.name) if owner is not None and owner.kind == "object" else None
            return self.program.property(info, _text(_field(node, "name")).lstrip("$")) if info else None
        if kind in {"function_call_expression", "scoped_call_expression", *_METHOD_CALLS}:
            return self._outcome_type(node)
        return None

    def _outcome_type(self, node) -> _Type | None:
        outcome = self.outcome(node)
        return outcome.returns if outcome is not None else None

    def _in_anonymous_class(self, node) -> bool:
        while node is not None and node != self.node:
            if node.type == "anonymous_class":
                return True
            node = node.parent
        return False

    def _property(self, owner: _Type | None, name: str) -> _Type | None:
        if owner is None:
            return None
        if owner.kind in {"stripe", "value"}:
            return owner
        if owner.kind == "request":
            return _Type("bag", name)  # Symfony: $request->query, $request->request
        if owner.kind == "collection":
            return self._element(owner) if name in COLLECTION_INERT else None  # $orders->each->delete()
        info = self.program.cls(owner.name) if owner.kind == "object" else None
        if info is None:
            return None
        declared = self.program.property(info, name)
        if declared is not None:
            return declared
        base = self.program.base(info)
        if base == "command" and name == "output":
            return _VALUE
        if base == "model":
            if name in {"created_at", "updated_at", "deleted_at"}:
                return _VALUE
            relation = self.program.method(info, name)
            if relation is not None and relation.returns is not None and relation.returns.kind == "builder":
                related = relation.returns.name
                return _Type("collection", related) if relation.many else self._row(related)
        return None

    def _scope(self, scope) -> _Type | None:
        """The class on the left of `::`."""
        if scope is None:
            return None
        text = _text(scope).lower()
        if text in {"self", "static", "parent"}:
            if self.owner is None or self._in_anonymous_class(scope):
                return None
            if text != "parent":
                return _Type("object", self.owner.name)
            return _Type("object", self.owner.parent, exact=True) if self.owner.parent else None
        if scope.type in _NAMES:
            return _Type("object", self.names.cls(_text(scope)))
        found = self.type(scope)
        return found if found is not None and found.kind == "object" else None

    def _facade(self, name: str) -> _Type | None:
        """`DB`, `Mail`, ...: Laravel's static front for a library role."""
        if self.program.declared(name) or not self.program.laravel:
            return None
        short = name.lower().removeprefix("illuminate\\support\\facades\\")
        return _Type(FACADES[short]) if short in FACADES else None

    def _receiver(self, call) -> _Type | None:
        if call.type != "scoped_call_expression":
            return self.type(_field(call, "object"))
        scope = self._scope(_field(call, "scope"))
        if scope is None:
            return None
        return self._facade(scope.name) or scope

    # -- strings ------------------------------------------------------------

    def strings(self, node) -> list[str]:
        """The values a string expression can have, with `{}` for each part that
        isn't known."""
        if node is None or self._depth > _MAX_DEPTH:
            return [_PLACEHOLDER]
        self._depth += 1
        try:
            return self._strings(node)[:_MAX_STRINGS]
        finally:
            self._depth -= 1

    def _strings(self, node) -> list[str]:
        literal = _literal(node)
        if literal is not None:
            return [literal]
        if node.type in _STRINGS:
            body = _field(node, "value") if node.type == "heredoc" else node
            out = [""]
            for part in body.named_children:
                if part.type in {"string_content", "string_value"}:
                    values = [_text(part)]
                elif part.type == "escape_sequence":
                    values = [_unescape(_text(part))]
                else:
                    values = self.strings(part)
                out = self._concat(out, values)
            return out
        if node.type == "integer":
            return [_text(node)]
        if node.type == "parenthesized_expression" and node.named_children:
            return self.strings(node.named_children[0])
        if node.type == "assignment_expression":
            return self.strings(_field(node, "right"))
        if node.type == "conditional_expression":
            body = _field(node, "body")
            return (self.strings(body) if body is not None else [_PLACEHOLDER]) + self.strings(_field(node, "alternative"))
        if node.type == "binary_expression":
            parts = []
            while node.type == "binary_expression" and _text(_field(node, "operator")) == ".":
                parts.append(_field(node, "right"))
                node = _field(node, "left")
            if not parts:
                return [_PLACEHOLDER]
            out = self.strings(node)
            for part in reversed(parts):
                out = self._concat(out, self.strings(part))
            return out
        if node.type == "class_constant_access_expression" and len(node.named_children) == 2:
            owner = self._scope(node.named_children[0])
            info = self.program.cls(owner.name) if owner is not None else None
            for part in self.program.lineage(info) if info is not None else ():
                if (value := part.strings.get(_text(node.named_children[1]))) is not None:
                    return [value]
        if node.type == "function_call_expression" and _text(_field(node, "function")).lstrip("\\") == "sprintf":
            args = _positional(node)
            return [re.sub(r"%(?:\d+\$)?[-+0-9.]*[a-zA-Z]", _PLACEHOLDER, s) for s in self.strings(args[0])] \
                if args else [_PLACEHOLDER]
        if node.type == "variable_name":
            return self._variable_strings(_text(node))
        return [_PLACEHOLDER]

    @staticmethod
    def _concat(left: list[str], right: list[str]) -> list[str]:
        out = [a + b for a in left for b in right]
        # Too many combinations to list: keep the certain part, and say the rest is unknown.
        return out if len(out) <= _MAX_STRINGS else [a + _PLACEHOLDER for a in left]

    def _variable_strings(self, name: str) -> list[str]:
        if name in self._open or name not in self.bindings:
            return [_PLACEHOLDER]
        self._open.add(name)
        try:
            whole: list[str] = []
            added = [""]
            for how, value in self.bindings[name]:
                if how == "append":
                    added = self._concat(added, self.strings(value))
                elif how == "value" and (rest := self._self_append(value, name)) is not None:
                    for part in rest:
                        added = self._concat(added, self.strings(part))
                else:
                    whole += self.strings(value) if how == "value" else [_PLACEHOLDER]
            return self._concat(whole or [_PLACEHOLDER], added)
        finally:
            self._open.discard(name)

    @staticmethod
    def _self_append(node, name: str) -> list | None:
        """The parts added by `$sql = $sql . " WHERE ..."`, or None."""
        parts = []
        while node.type == "binary_expression" and _text(_field(node, "operator")) == ".":
            parts.append(_field(node, "right"))
            node = _field(node, "left")
        return parts[::-1] if parts and _text(node) == name else None

    def _url(self, node, base: str = "") -> str:
        """An absolute URL, or "". A path alone is not the app's own API here:
        these are server-side calls through a client with its own base URL."""
        for value in self.strings(node) if node is not None else ():
            if re.match(r"(?:https?:)?//", value, re.IGNORECASE):
                return value
        return base

    # -- walking the body ----------------------------------------------------

    def scan(self) -> None:
        for n in self.nodes:
            if n.type in {"function_call_expression", "scoped_call_expression", "object_creation_expression",
                          *_METHOD_CALLS}:
                self._call(n)
            elif n.type in _INCLUDES:
                self._include(n)
            elif n.type == "shell_command_expression":
                self.effects.append(self._process(n, "shell command", [n]))
            elif n.type == "subscript_expression":
                self._superglobal(n)
        if self.unit.broken:
            # The parser recovers by dropping or moving code, not always inside
            # the function that has the error, so no function here is certain.
            self.effects.append(SideEffect(kind=UNRESOLVED, op="unknown", call="code that could not be parsed",
                                           line=self.unit.broken, verb="parse error"))
        self.effects.sort(key=lambda e: (e.line, e.kind, e.call))

    def _unresolved(self, node, call: str, verb: str = "unresolved call") -> None:
        if not any(e.kind == UNRESOLVED and e.call == call for e in self.effects):
            self.effects.append(SideEffect(kind=UNRESOLVED, op="unknown", call=call, line=_line(node), verb=verb))

    def _call(self, node) -> None:
        outcome = self.outcome(node)
        name = self.callee(node)
        if outcome is None:
            self.calls.setdefault(name, _line(node))
            self._unresolved(node, name)
        else:
            self.effects += outcome.effects
            targets = outcome.calls + [f"{key}.delay" for key in outcome.queued]
            for target in targets or [name]:
                self.calls.setdefault(target, _line(node))
        for _, value in _args(node):
            self._callable_array(value)

    def _callable_array(self, node) -> None:
        """`[$this, 'purge']` handed to anything may be called by it."""
        items = _array_items(node)
        if len(items) != 2 or any(key is not None for key, _ in items):
            return
        method = _literal(items[1][1])
        target = items[0][1]
        owner = self._scope(target.named_children[0]) if target.type == "class_constant_access_expression" \
            else self.type(target)
        if method and owner is not None and owner.kind == "object" and (info := self.program.cls(owner.name)):
            for found in self.program.targets(info, method, owner.exact) or ():
                self.calls.setdefault(found.key, _line(node))

    def _include(self, node) -> None:
        path = self.strings(node.named_children[0])[0].replace(_PLACEHOLDER, "").lstrip("/") if node.named_children else ""
        if not path.endswith("vendor/autoload.php"):  # Composer's class loader
            self._unresolved(node, path or "a file chosen at run time", "include")

    def _superglobal(self, node) -> None:
        name = _text(node.named_children[0]) if node.named_children else ""
        if name in _SUPERGLOBALS and len(node.named_children) > 1:
            key = _literal(node.named_children[1])
            if key:
                self._param(key, _SUPERGLOBALS[name], required=not self._guarded(node))

    def _param(self, name: str, location: str | None, required: bool = False) -> None:
        known = self.params.get(name)
        if known is None:
            self.params[name] = Param(name=name, required=required, location=location)
        elif not required:
            known.required = False

    @staticmethod
    def _guarded(node) -> bool:
        """Whether the page copes without the value: `isset(...)`, `... ?? x`."""
        child, parent = node, node.parent
        while parent is not None and parent.type in {"argument", "arguments", "parenthesized_expression",
                                                     "error_suppression_expression", "cast_expression"}:
            child, parent = parent, parent.parent
        if parent is None:
            return False
        if parent.type == "function_call_expression":
            return _text(_field(parent, "function")).lower() in {"isset", "empty", "array_key_exists"}
        return parent.type == "binary_expression" and _text(_field(parent, "operator")) == "??" \
            and _field(parent, "left") == child

    def callee(self, node) -> str:
        """The call as written, without its arguments."""
        parts: list[str] = []
        while True:
            if len(parts) > _MAX_DEPTH:
                parts.append("...")
                break
            if node.type in _METHOD_CALLS or node.type in _PROPERTY_READS:
                mark = "()" if parts and node.type in _METHOD_CALLS else ""
                parts.append(f"->{_text(_field(node, 'name'))}{mark}")
                node = _field(node, "object")
                continue
            mark = "()" if parts else ""
            if node.type == "scoped_call_expression":
                parts.append(f"{_text(_field(node, 'scope'))}::{_text(_field(node, 'name'))}{mark}")
            elif node.type == "function_call_expression":
                parts.append(f"{_text(_field(node, 'function'))}{mark}")
            elif node.type == "object_creation_expression":
                name = _new_class(node)
                first = node.named_children[0] if node.named_children else None
                shown = _text(name) or ("class" if first is None or first.type == "anonymous_class" else _text(first))
                parts.append(f"new {shown}")
            elif node.type == "parenthesized_expression" and node.named_children:
                node = node.named_children[0]
                continue
            else:
                parts.append(_text(node))
            break
        name = " ".join("".join(reversed(parts)).split())
        return name if len(name) <= 100 else f"{name[:60]}...{name[-35:]}"

    # -- what a call does ----------------------------------------------------

    def outcome(self, node) -> _Outcome | None:
        if node.id not in self._outcomes:
            if self._depth > _MAX_DEPTH:
                return None
            self._depth += 1
            try:
                found = self._outcome(node)
            finally:
                self._depth -= 1
            if self._open:
                return found
            self._outcomes[node.id] = found
        return self._outcomes[node.id]

    def _outcome(self, node) -> _Outcome | None:
        if node.type == "object_creation_expression":
            return self._construct(node)
        if node.type == "function_call_expression":
            return self._function(node)
        name = _field(node, "name")
        if name is None or name.type != "name":
            return None  # $order->$action()
        method = _text(name)
        receiver = self._receiver(node)
        if receiver is None:
            return self._unknown_receiver(node, method.lower())
        if receiver.kind == "object":
            return self._object_call(node, receiver, method)
        rule = getattr(self, f"_on_{receiver.kind}", None)
        outcome = rule(node, method.lower(), receiver) if rule is not None else None
        return outcome if self._callbacks_known(node, receiver.kind, method.lower()) else None

    def _callbacks_known(self, node, kind: str, method: str) -> bool:
        """False for `$orders->each($callback)`: a value that isn't known, given
        to a method that runs it, is code that isn't visible."""
        args = _positional(node)
        if kind == "collection":
            args = [] if method in COLLECTION_PLAIN else args
        elif kind == "builder":
            nested = [v for a in args for key, v in _array_items(a) if key is not None and method.startswith("with")]
            if method.startswith(("where", "orwhere", "having")) and "has" not in method and "have" not in method:
                args = args[:1] if len(args) == 1 else []  # where($column, $value) compares, it calls nothing
            elif method not in BUILDER_CALLBACK:
                args = []
            args = args + nested
        elif kind == "cache":
            args = args[-1:] if method.startswith("remember") or method in {"sear", "flexible"} \
                else args[1:] if method == "get" else []
        elif method not in CALLBACK_METHODS.get(kind, ()):
            args = []
        if method in {"when", "unless", "whenhas", "whenfilled", "withprogressbar"}:
            args = args[1:]
        elif method == "retry":
            args = args[2:]
        return all(a.type in {"name", "qualified_name"} or self.type(a) is not None for a in args)

    def _effect(self, node, kind: str, op: str, detail: str = "", verb: str = "",
                returns: _Type | None = None) -> _Outcome:
        name = self.callee(node)
        verb = verb or re.split(r"->|::|\s", name)[-1]
        effect = SideEffect(kind=kind, op=op, call=name, line=_line(node), detail=detail,
                            verb=DELETE_ALIASES.get(verb.lower(), verb))
        return _Outcome(returns=returns, effects=[effect])

    @staticmethod
    def _process(node, call: str, command: list) -> SideEffect:
        """Running another program. Only a command written entirely as string
        literals is known; anything else in it makes it `dynamic`, high-risk."""
        parts = [_literal(part, {*_STRINGS, "shell_command_expression"}) for part in command]
        known = bool(parts) and None not in parts
        return SideEffect(kind="process", op="write", call=call, line=_line(node),
                          detail=" ".join(parts)[:120] if known else "", verb=call if known else "dynamic")

    def _label(self, name: str) -> str:
        return _short(name)

    def _sql(self, node, sql, returns: _Type | None = None) -> _Outcome:
        """A database call from its SQL. The most dangerous statement it can run
        counts, and SQL that can't be read is unknown, never a read."""
        found = []
        for text in self.strings(sql):
            text = re.sub(r"\b(?:\w+\\)+(?=\w)", "", text)  # DQL: App\Entity\Order -> Order
            effect = sql_effect(text)
            if effect is not None and effect[0] == "read" and re.search(r";\s*\{\}", text):
                effect = None  # the next statement is not known
            if effect is not None or not _SQL_SETUP_RE.match(text):
                found.append(effect or ("unknown", "", ""))
        if not found:
            return _Outcome(returns=returns)

        def danger(effect: tuple[str, str, str]) -> tuple[int, bool]:
            return ("read", "unknown", "write").index(effect[0]), effect[2] in {"DELETE", "TRUNCATE", "DROP"}

        op, detail, verb = max(found, key=danger)
        return self._effect(node, "db", op, detail, verb, returns)

    def _run(self, methods: Iterable[_Method], returns: _Type | None = None) -> _Outcome:
        methods = list(methods)
        if returns is None and methods:
            returns = _merge([m.returns for m in methods])
        return _Outcome(returns=returns, calls=[m.key for m in methods])

    def _queue(self, node, job, sync: bool = False) -> _Outcome:
        """Work handed to a queue. The job is followed too, as background work."""
        found = self.type(job) if job is not None and job.type not in _NAMES else None
        if job is not None and job.type in _NAMES:
            found = _Type("object", self.names.cls(_text(job)))
        info = self.program.cls(found.name) if found is not None and found.kind == "object" else None
        outcome = self._effect(node, "queue", "write", self._label(found.name) if info else "", returns=_VALUE)
        runner = self.program.runner(info) if info is not None else None
        if runner is not None:
            (outcome.calls if sync else outcome.queued).append(runner.key)
        return outcome

    def _unknown_receiver(self, node, method: str) -> _Outcome | None:
        """A call on a value of unknown type. SQL and the usual names for a
        write still say something; anything else stays unresolved."""
        args = _positional(node)
        if method in {"query", "exec", "prepare", "execute", "multi_query", "real_query"} and args:
            if any(sql_effect(text) for text in self.strings(args[0])):
                return self._sql(node, args[0], _Type("statement", "known"))
        if method in {"save", "update", "delete", "forcedelete", "destroy", "insert", "truncate", "persist", "flush"}:
            return self._effect(node, "db", "write")
        if method == "basic_publish":
            return self._effect(node, "queue", "write")
        return None

    def _construct(self, node) -> _Outcome | None:
        name = _new_class(node)
        if name is None:
            # The methods of `new class { ... }` are read as part of this body.
            inline = any(c.type in {"anonymous_class", "declaration_list"} for c in node.named_children)
            return _Outcome() if inline else None
        if _text(name).lower() in {"self", "static"}:
            full = self.owner.name if self.owner is not None else ""
        else:
            full = self.names.cls(_text(name))
        created = _Type("object", full, exact=True)
        if self.program.declared(full):
            info = self.program.cls(full)
            if info is None:
                return None
            constructor = self.program.method(info, "__construct")
            if constructor is not None:
                return self._run([constructor], created)
            return _Outcome(returns=created) if self.program.base(info) else None
        known = self.program.normalize(created)
        if known.kind == "object":
            return None
        if known.kind == "http":
            args = _positional(node)
            for key, value in _array_items(args[0]) if args else ():
                if _literal(key) == "base_uri":
                    known = _Type("http", self._url(value))
        if known.kind == "paypal":
            known = _Type("paypal", _short(full))
        return _Outcome(returns=known)

    def _object_call(self, node, receiver: _Type, method: str) -> _Outcome | None:
        """A call on a class: its own method, or one it inherits from a library."""
        lowered = method.lower()
        static = node.type == "scoped_call_expression"
        info = self.program.cls(receiver.name)
        if info is None:
            known = self.program.normalize(replace(receiver, exact=False))
            if self.program.declared(receiver.name) or known is None:
                return None
            if static and _text(_field(node, "scope")).lower() == "parent":
                role = EXTERNAL_BASES.get(receiver.name.lower())
                return self._inherited(node, role, lowered, self.owner) if role and self.owner else None
            if known.kind == "stripe":
                if lowered.startswith("set") or receiver.name.lower() == "stripe\\webhook":
                    return _Outcome(returns=known)
                return self._on_stripe(node, lowered, known)
            if known.kind == "object":
                return self._unknown_receiver(node, lowered)
            rule = getattr(self, f"_on_{known.kind}", None)
            return rule(node, lowered, known) if rule is not None else None
        if self.program.method(info, method) is not None or info.kind == "trait":
            targets = self.program.targets(info, method, receiver.exact)
            return self._run(targets) if targets else None
        if info.kind == "enum" and lowered in {"cases", "from", "tryfrom"}:
            return _Outcome(returns=_Type("object", info.name))
        if self.program.method(info, "__callStatic" if static else "__call") is not None:
            return None
        if static and lowered.startswith("dispatch") and self.program.runner(info) is not None:
            return self._queue(node, _field(node, "scope"), sync=lowered in {"dispatchsync", "dispatchnow"})
        return self._inherited(node, self.program.base(info), lowered, info)

    def _inherited(self, node, role: str, method: str, info: _ClassInfo) -> _Outcome | None:
        """A method that a library class gives the repo's own class."""
        if not self._callbacks_known(node, "builder" if role == "model" else role, method):
            return None
        if method == "__construct" and role:
            return _Outcome()
        if role == "model":
            return self._on_model(node, method, info)
        if role == "controller":
            if method == "dispatch":
                return self._queue(node, next(iter(_positional(node)), None))
            if method == "getdoctrine":
                return _Outcome(returns=_Type("entities"))
            if method == "getuser":
                return _Outcome(returns=self.program.user)
            return _Outcome(returns=_VALUE) if method in CONTROLLER_INERT else None
        if role == "command":
            if method in {"call", "callsilent", "callsilently"}:
                return self._on_artisan(node, "call", _VALUE)
            return _Outcome(returns=_SCALAR) if method in COMMAND_INERT else None
        if role == "repository":
            return self._on_repository(node, method, _Type("repository", _short(info.name).removesuffix("Repository")))
        if role in {"request", "value"}:
            return getattr(self, f"_on_{role}")(node, method, _Type(role))
        return None

    # -- library roles: one `_on_<role>` per kind in php_tables ---------------

    def _on_value(self, node, method: str, receiver: _Type) -> _Outcome:
        return _Outcome(returns=_VALUE)

    def _on_request(self, node, method: str, receiver: _Type) -> _Outcome | None:
        args = _positional(node)
        if method in REQUEST_INPUT and args:
            if (name := _literal(args[0])) is not None:
                self._param(name.split(".", 1)[0], REQUEST_INPUT[method])
            return _Outcome(returns=_SCALAR)
        if method == "file":
            return _Outcome(returns=_Type("upload"))
        if method == "user":
            return _Outcome(returns=self.program.user)
        return _Outcome(returns=_VALUE) if method in REQUEST_INERT else None

    def _on_bag(self, node, method: str, receiver: _Type) -> _Outcome | None:
        """Symfony's `$request->query->get('page')`."""
        location = {"query": "query", "request": "form", "headers": "header", "cookies": "cookie"}.get(receiver.name)
        args = _positional(node)
        if location and args and method.startswith("get") and (name := _literal(args[0])) is not None:
            self._param(name, location)
        if receiver.name == "files":
            return _Outcome(returns=_Type("upload"))
        known = {"get", "all", "has", "keys", "count", "getint", "getboolean", "getalpha", "getalnum", "getdigits",
                 "getstring", "getenum", "filter"}
        return _Outcome(returns=_SCALAR) if method in known else None

    def _on_upload(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in {"store", "storeas", "storepublicly", "storepubliclyas", "move"}:
            return self._effect(node, "file", "write", "upload", returns=_SCALAR)
        return _Outcome(returns=_SCALAR) if method.startswith(("get", "is", "extension", "hash", "path")) else None

    def _on_db(self, node, method: str, receiver: _Type) -> _Outcome | None:
        """PDO, mysqli, a DBAL connection and Laravel's `DB`."""
        args = _positional(node)
        first = args[0] if args else None
        if method == "table":
            table = _literal(first)
            return _Outcome(returns=_Type("builder", table or ""))
        if method == "query" and first is None:
            return _Outcome(returns=_Type("builder"))
        if method == "connection":
            return _Outcome(returns=receiver)
        if method in {"query", "exec", "prepare", "multi_query", "real_query", "execute_query", "executequery",
                      "executestatement", "select", "selectone", "scalar", "selectresultsets", "insert", "update",
                      "delete", "statement", "unprepared", "affectingstatement", "cursor"} or method.startswith("fetch"):
            if first is None:
                return self._effect(node, "db", "unknown")
            outcome = self._sql(node, first, _Type("statement", "known"))
            for effect in outcome.effects:
                if effect.op == "unknown" and method in {"insert", "update", "delete"}:
                    effect.op, effect.verb = "write", method
            return outcome
        if method == "commit":
            return self._effect(node, "db", "write")
        return _Outcome(returns=_VALUE) if method in DB_INERT else None

    def _on_statement(self, node, method: str, receiver: _Type) -> _Outcome | None:
        """A prepared statement or a result. Its SQL is reported where it was
        prepared, so running it only counts when that was somewhere else."""
        if method in {"execute", "executequery", "executestatement"} and receiver.name != "known":
            return self._effect(node, "db", "unknown", returns=receiver)
        return _Outcome(returns=_Type("statement", "known"))

    def _on_builder(self, node, method: str, receiver: _Type) -> _Outcome | None:
        """An Eloquent query, a relation, or `DB::table()`."""
        label = self._label(receiver.name)
        if method in BUILDER_READ:
            returns = {"rows": _Type("collection", receiver.name), "row": self._row(receiver.name),
                       "value": _SCALAR}[BUILDER_READ[method]]
            return self._effect(node, "db", "read", label, returns=returns)
        if method in BUILDER_WRITE:
            return self._effect(node, "db", "write", label, returns=self._row(receiver.name))
        info = self.program.cls(receiver.name) if receiver.name else None
        if info is not None and (scope := self.program.method(info, f"scope{method}")) is not None:
            return self._run([scope], receiver)
        if method in BUILDER_FLUENT or method.startswith(("where", "orwhere", "orderby")):
            return _Outcome(returns=receiver)
        return None

    def _on_model(self, node, method: str, info: _ClassInfo) -> _Outcome | None:
        row = _Type("object", info.name)
        if method in _RELATIONS or method == "morphto":
            args = _positional(node)
            related = ""
            if args and args[0].type == "class_constant_access_expression":
                related = self.names.cls(_text(args[0].named_children[0]))
            return _Outcome(returns=_Type("builder", related))
        if method in {"refresh", "load", "loadmissing", "fresh", "loadcount"}:
            return self._effect(node, "db", "read", self._label(info.name), returns=row)
        if method == "createtoken":
            return self._effect(node, "auth", "write", returns=_VALUE)
        if method in {"notify", "notifynow"}:
            return self._effect(node, "email", "unknown")
        if method in MODEL_INERT:
            return _Outcome(returns=row if MODEL_INERT[method] else _SCALAR)
        return self._on_builder(node, method, _Type("builder", info.name))

    def _on_collection(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in COLLECTION_ELEMENT:
            return _Outcome(returns=self._element(receiver))
        if method in COLLECTION_SAME:
            return _Outcome(returns=receiver)
        return _Outcome(returns=_Type("collection")) if method in COLLECTION_INERT else None

    def _on_entities(self, node, method: str, receiver: _Type) -> _Outcome | None:
        """Doctrine's EntityManager."""
        args = _positional(node)
        first = args[0] if args else None
        named = first is not None and first.type == "class_constant_access_expression"
        entity = self.names.cls(_text(first.named_children[0])) if named else ""
        if method in {"persist", "remove"}:
            found = self.type(first)
            detail = self._label(found.name) if found is not None and found.kind == "object" else ""
            return self._effect(node, "db", "write", detail)
        if method == "flush":
            return self._effect(node, "db", "write")
        if method in {"find", "getreference"}:
            returns = self._row(entity) if entity else None
            return self._effect(node, "db", "read", self._label(entity), returns=returns)
        if method == "getrepository":
            return self._entity_repository(entity)
        if method == "createquery" and first is not None:
            return self._sql(node, first, _Type("statement", "known"))
        if method == "createquerybuilder":
            return _Outcome(returns=_Type("dql"))
        if method in {"getmanager", "getmanagerforclass"}:
            return _Outcome(returns=receiver)
        if method == "getconnection":
            return _Outcome(returns=_Type("db"))
        inert = {"clear", "close", "contains", "refresh", "begintransaction", "rollback", "isopen", "detach"}
        return _Outcome(returns=_VALUE) if method in inert else (
            self._effect(node, "db", "write") if method == "commit" else None)

    def _entity_repository(self, entity: str) -> _Outcome:
        """`getRepository(Order::class)`: the repo's OrderRepository when there is one."""
        wanted = f"{_short(entity)}Repository".lower()
        own = [i for infos in self.program.classes.values() for i in infos if _short(i.name).lower() == wanted]
        if entity and len(own) == 1:
            return _Outcome(returns=_Type("object", own[0].name))
        return _Outcome(returns=_Type("repository", _short(entity)))

    def _on_repository(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in {"find", "findall", "count"} or method.startswith(("findby", "findoneby", "countby")):
            return self._effect(node, "db", "read", receiver.name)
        if method == "createquerybuilder":
            return _Outcome(returns=_Type("dql", receiver.name))
        return _Outcome(returns=_Type("entities")) if method in {"getentitymanager", "getmanager"} else None

    def _on_dql(self, node, method: str, receiver: _Type) -> _Outcome | None:
        """Doctrine's QueryBuilder and the Query it makes."""
        if method in {"delete", "update", "insert"}:
            args = _positional(node)
            target = args[0] if args else None
            named = target is not None and target.type == "class_constant_access_expression"
            detail = _short(_text(target.named_children[0])) if named else receiver.name
            return self._effect(node, "db", "write", detail, returns=receiver)
        if method in {"getresult", "getoneornullresult", "getsingleresult", "getarrayresult", "getscalarresult",
                      "getsinglescalarresult", "getsinglecolumnresult", "toiterable"}:
            return self._effect(node, "db", "read", receiver.name)
        if method == "execute":
            return self._effect(node, "db", "unknown", receiver.name)
        fluent = {"select", "addselect", "distinct", "from", "where", "andwhere", "orwhere", "join", "innerjoin",
                  "leftjoin", "orderby", "addorderby", "groupby", "addgroupby", "having", "andhaving", "set",
                  "setparameter", "setparameters", "setmaxresults", "setfirstresult", "getquery", "expr"}
        return _Outcome(returns=receiver) if method in fluent else None

    def _on_http(self, node, method: str, receiver: _Type) -> _Outcome | None:
        """Guzzle, Symfony's HttpClient and Laravel's `Http`."""
        args = _positional(node)
        verb = method.removesuffix("async")
        if verb in {"get", "head"}:
            return self._effect(node, "http_out", "read", self._url(args[0] if args else None, receiver.name),
                                returns=_VALUE)
        if verb in {"post", "put", "patch", "delete"}:
            return self._effect(node, "http_out", "write", self._url(args[0] if args else None, receiver.name),
                                returns=_VALUE)
        if verb in {"request", "send", "sendrequest"}:
            sent = (_literal(args[0]) or "").upper() if args else ""
            op = "read" if sent in {"GET", "HEAD"} else "write" if sent.isalpha() else "unknown"
            url = self._url(args[1] if len(args) > 1 else None, receiver.name)
            return self._effect(node, "http_out", op, url, returns=_VALUE)
        if method == "baseurl":
            return _Outcome(returns=_Type("http", self._url(args[0] if args else None)))
        known = method.startswith(("with", "as", "accept", "timeout", "connecttimeout", "retry", "throw", "content"))
        return _Outcome(returns=receiver) if known else None

    def _on_mailer(self, node, method: str, receiver: _Type) -> _Outcome | None:
        """Laravel's `Mail`, Symfony Mailer, PHPMailer and Swift Mailer."""
        if method in {"send", "sendnow", "queue", "later", "raw", "plain", "html", "postsend", "smtpsend", "queueon",
                      "lateron"}:
            return self._effect(node, "email", "write")
        known = method.startswith(("add", "set", "is", "clear", "get", "msghtml", "to", "cc", "bcc", "mailer",
                                   "locale", "from", "failures"))
        return _Outcome(returns=receiver) if known else None

    def _on_notify(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in {"send", "sendnow"}:
            return self._effect(node, "email", "unknown")
        return self._effect(node, "email", "unknown", returns=receiver) if method == "route" else None

    def _on_bus(self, node, method: str, receiver: _Type) -> _Outcome | None:
        args = _positional(node)
        if method in {"dispatch", "dispatchsync", "dispatchnow", "dispatchtoqueue", "push", "pushon", "bulk", "later",
                      "lateron", "chain", "batch", "pushraw"}:
            at = 1 if method in {"later", "pushon"} else 2 if method == "lateron" else 0
            job = args[at] if len(args) > at else None
            return self._queue(node, job, sync=method in {"dispatchsync", "dispatchnow"})
        return _Outcome(returns=receiver) if method in {"connection", "size"} else None

    def _on_amqp(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in {"basic_publish", "batch_basic_publish", "publish_batch"}:
            args = _positional(node)
            key = _literal(args[2]) if len(args) > 2 else None
            return self._effect(node, "queue", "write", key or "")
        known = {"channel", "queue_declare", "exchange_declare", "queue_bind", "close", "confirm_select",
                 "wait_for_pending_acks", "isconnected", "is_open"}
        return _Outcome(returns=receiver) if method in known else None

    def _on_storage(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in STORAGE_WRITE:
            args = _positional(node)
            return self._effect(node, "file", "write", _literal(args[0]) or "" if args else "")
        if method in {"disk", "drive", "cloud", "build"}:
            return _Outcome(returns=receiver)
        return _Outcome(returns=_VALUE) if method in STORAGE_READ else None

    def _on_auth(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in AUTH_WRITE:
            return self._effect(node, "auth", "write")
        if method == "user":
            return _Outcome(returns=self.program.user)
        if method in {"guard", "shoulduse"}:
            return _Outcome(returns=receiver)
        return _Outcome(returns=_SCALAR) if method in {"check", "id", "guest", "hasuser", "viaremember"} else None

    def _on_hash(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method == "make":
            return self._effect(node, "auth", "write", returns=_SCALAR)
        if method == "check":
            return self._effect(node, "auth", "read", returns=_SCALAR)
        return _Outcome(returns=_SCALAR) if method in {"needsrehash", "info", "ishashed"} else None

    def _on_passwords(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in {"reset", "sendresetlink", "createtoken", "deletetoken"}:
            return self._effect(node, "auth", "write", returns=_SCALAR)
        return _Outcome(returns=receiver) if method == "broker" else None

    def _on_cache(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in {"put", "add", "forever", "forget", "flush", "increment", "decrement", "pull", "delete", "set",
                      "clear", "putmany", "setmultiple", "deletemultiple"}:
            return self._effect(node, "db", "write", "cache", verb="write")
        if method in {"store", "tags", "driver"}:
            return _Outcome(returns=receiver)
        known = {"get", "has", "missing", "many", "remember", "rememberforever", "sear", "flexible"}
        return _Outcome() if method in known else None

    def _on_artisan(self, node, method: str, receiver: _Type) -> _Outcome | None:
        args = _positional(node)
        if method not in {"call", "queue"} or not args:
            return None
        command = self._command(args[0])
        if command is None:
            return None
        if method == "queue":
            outcome = self._effect(node, "queue", "write")
            outcome.queued.append(command.key)
            return outcome
        return self._run([command], _SCALAR)

    def _command(self, node) -> _Method | None:
        """The command named by `'orders:purge'` or `PurgeOrders::class`."""
        if node.type == "class_constant_access_expression":
            info = self.program.cls(self.names.cls(_text(node.named_children[0])))
            return self.program.runner(info) if info is not None else None
        name = _literal(node)
        return self.program.command(name) if name else None

    def _on_container(self, node, method: str, receiver: _Type) -> _Outcome | None:
        if method in {"make", "get", "makewith"}:
            return _Outcome(returns=self._made(node))
        inert = {"environment", "getlocale", "setlocale", "islocal", "isproduction", "basepath", "version",
                 "runninginconsole", "bound"}
        return _Outcome(returns=_SCALAR) if method in inert else None

    def _made(self, node) -> _Type | None:
        args = _positional(node)
        if args and args[0].type == "class_constant_access_expression":
            return _Type("object", self.names.cls(_text(args[0].named_children[0])))
        return None

    def _on_stripe(self, node, method: str, receiver: _Type) -> _Outcome:
        read = method.startswith(("retrieve", "all", "search", "to", "json", "is", "get", "count", "autopaging"))
        return self._effect(node, "payment", "read" if read else "write", "stripe", returns=_Type("stripe"))

    def _on_paypal(self, node, method: str, receiver: _Type) -> _Outcome:
        if method == "execute" and (args := _positional(node)):
            sent = self.type(args[0])  # OrdersGetRequest and the like only look something up
            read = sent is not None and sent.kind == "paypal" and "Get" in sent.name
            return self._effect(node, "payment", "read" if read else "write", "paypal", returns=_Type("paypal"))
        if method.startswith(("set", "add", "with", "prefer", "is", "to")):
            return _Outcome(returns=receiver)
        read = method.startswith(("get", "all", "show", "list", "search"))
        return self._effect(node, "payment", "read" if read else "write", "paypal", returns=_Type("paypal"))

    # -- functions -----------------------------------------------------------

    def _function(self, node) -> _Outcome | None:
        called = _field(node, "function")
        if called is None or called.type not in _NAMES:
            # `$f()` for a closure written in this function, whose body is already read here
            return _Outcome() if self.type(called) == _CLOSURE else None
        candidates = self.names.function(_text(called))
        name = candidates[-1].lower()
        if len(candidates) > 1 and (own := self._own_function(candidates[0])):
            return _Outcome(calls=own[:]) if len(own) == 1 else None
        builtin = self._builtin(node, name)
        if builtin is not None:
            return builtin
        if own := self._own_function(name):
            return _Outcome(calls=own[:]) if len(own) == 1 else None
        return self._helper(node, name) if self.program.laravel else None

    def _own_function(self, name: str) -> list[str]:
        """The repo's functions with this full name. One the file itself declares,
        outside any `if (!function_exists(...))`, is the only one it can mean."""
        found = self.program.functions.get(name.lower(), [])
        here = [key for key in found if key.startswith(f"{self.unit.rel}::")]
        return here if len(here) == 1 and name.lower() not in self.unit.conditional else found

    def _callback(self, node, value) -> _Outcome | None:
        """The code that a function such as `array_map` runs for its argument."""
        if value is None or value.type == "null" or self.type(value) == _CLOSURE:
            return _Outcome()
        if value.type == "array_creation_expression":
            before = len(self.calls)
            self._callable_array(value)
            items = _array_items(value)
            known = len(self.calls) > before or any(
                key.endswith(f".{_literal(items[1][1])}") for key in self.calls) if len(items) == 2 else False
            return _Outcome() if known else None
        name = _literal(value)
        if name is None:
            # `strlen(...)` is a call of its own and is checked as one
            return _Outcome() if "variadic_placeholder" in {n.type for n in _walk(value)} else None
        if "::" in name:
            owner, _, method = name.partition("::")
            info = self.program.cls(owner.lstrip("\\"))
            targets = self.program.targets(info, method, True) if info is not None else None
            return self._run(targets) if targets else None
        lowered = name.lower().lstrip("\\")
        if lowered in INERT_FUNCTIONS:
            return _Outcome()
        if lowered in PROCESS_FUNCTIONS:  # array_map('system', $commands)
            return _Outcome(returns=_SCALAR, effects=[self._process(node, lowered, [])])
        own = self._own_function(lowered)
        return _Outcome(calls=own[:]) if len(own) == 1 else None

    def _builtin(self, node, name: str) -> _Outcome | None:
        args = _positional(node)
        first = args[0] if args else None
        if name in CALLBACK_ARG:
            at = CALLBACK_ARG[name]
            return self._callback(node, args[at] if -len(args) <= at < len(args) else None)
        if name == "filter_input" and len(args) > 1:
            key = _literal(args[1])
            if _text(first) in _FILTER_INPUT and key:
                self._param(key, _FILTER_INPUT[_text(first)])
            return _Outcome(returns=_SCALAR)
        if name in {"mysqli_query", "mysqli_prepare", "mysqli_multi_query", "mysqli_real_query",
                    "mysqli_execute_query"} and len(args) > 1:
            return self._sql(node, args[1], _Type("statement", "known"))
        if name in {"mysql_query", "mysql_unbuffered_query"} and args:
            return self._sql(node, first, _Type("statement", "known"))
        if name in {"mysqli_stmt_execute", "mysqli_execute"}:
            known = self.type(first)
            if known is not None and known == _Type("statement", "known"):
                return _Outcome(returns=_SCALAR)
            return self._effect(node, "db", "unknown")
        if name == "mysqli_commit":
            return self._effect(node, "db", "write", verb="commit")
        if name in {"mail", "mb_send_mail"}:
            return self._effect(node, "email", "write", returns=_SCALAR)
        if name in {"password_hash", "session_regenerate_id"}:
            return self._effect(node, "auth", "write", returns=_SCALAR)
        if name == "password_verify":
            return self._effect(node, "auth", "read", returns=_SCALAR)
        if name in PROCESS_FUNCTIONS:
            # pcntl_exec takes the program's arguments separately; the rest take
            # options or output variables after the command.
            command = []
            for value in [v for key, v in _args(node) if key in {"command", "path", "args"}] or args[
                    :2 if name == "pcntl_exec" else 1]:
                items = _array_items(value)
                whole = len(items) == len(value.named_children) and all(key is None for key, _ in items)
                command += [item for _, item in items] if items and whole else [value]
            return _Outcome(returns=_SCALAR, effects=[self._process(node, name, command)])
        if name in {"curl_exec", "curl_multi_exec"}:
            return self._curl(node, name)
        if name in {"file_get_contents", "readfile", "file", "fopen"}:
            return self._open_file(node, name, args)
        if name in {"fwrite", "fputs", "fputcsv"}:
            if self._is_output(first):
                return _Outcome(returns=_SCALAR)
            return self._effect(node, "file", "write", returns=_SCALAR)
        if name in FILE_WRITE_FUNCTIONS:
            detail = (_literal(args[-1] if name == "move_uploaded_file" else first) or "") if args else ""
            if name == "file_put_contents" and detail.startswith("php://"):
                return _Outcome(returns=_SCALAR)
            return self._effect(node, "file", "write", detail, returns=_SCALAR)
        return _Outcome(returns=_SCALAR if name != "json_decode" else None) if name in INERT_FUNCTIONS else None

    def _is_output(self, handle) -> bool:
        """Whether a handle is the response or memory rather than a file."""
        if handle is None:
            return False
        if handle.type == "name":
            return _text(handle) in {"STDOUT", "STDERR"}
        values = self.bindings.get(_text(handle), [])
        return bool(values) and all(
            how == "value" and value.type == "function_call_expression"
            and _text(_field(value, "function")).lstrip("\\").lower() == "fopen"
            and (_literal(next(iter(_positional(value)), None)) or "").startswith(
                ("php://output", "php://stdout", "php://stderr", "php://memory", "php://temp"))
            for how, value in values)

    def _open_file(self, node, name: str, args: list) -> _Outcome:
        path = self.strings(args[0])[0] if args else ""
        web = re.match(r"https?://", path, re.IGNORECASE)
        returns = _SCALAR
        if web:
            # A stream context can turn the request into a POST.
            context = {"file_get_contents": 2, "readfile": 2, "file": 2, "fopen": 3}[name]
            return self._effect(node, "http_out", "unknown" if len(args) > context else "read", path, returns=returns)
        if name != "fopen":
            unknown = _PLACEHOLDER in path[:2] and len(args) > 2
            return self._effect(node, "http_out", "unknown", returns=returns) if unknown else _Outcome(returns=returns)
        if path.startswith("php://"):
            return _Outcome(returns=returns)
        mode = _literal(args[1]) if len(args) > 1 else None
        if mode is not None and not re.search(r"[waxc+]", mode):
            return _Outcome(returns=returns)
        detail = "" if _PLACEHOLDER in path else path
        return self._effect(node, "file", "write" if mode is not None else "unknown", detail, returns=returns)

    def _curl(self, node, name: str) -> _Outcome:
        """The request a curl handle was set up for, from the options this
        function sets. Options set anywhere else leave it unknown."""
        args = _positional(node)
        handle = self.bindings.get(_text(args[0]), []) if args else []
        op, url = "read", ""
        opened = [value for how, value in handle if how == "value" and value.type == "function_call_expression"
                  and _text(_field(value, "function")).lstrip("\\").lower() == "curl_init"]
        if name != "curl_exec" or not handle or len(opened) != len(handle):
            op = "unknown"
        for value in opened:
            url = url or self._url(next(iter(_positional(value)), None))
        for call in self.nodes:
            if call.type != "function_call_expression":
                continue
            setter = _text(_field(call, "function")).lstrip("\\").lower()
            given = _positional(call)
            if setter == "curl_setopt" and len(given) > 2:
                options = [(given[1], given[2])]
            elif setter == "curl_setopt_array" and len(given) > 1:
                options = _array_items(given[1])
                if given[1].type != "array_creation_expression":
                    op = "unknown" if op == "read" else op
            elif any(_text(value) == _text(args[0]) for value in given) and args \
                    and setter not in INERT_FUNCTIONS and setter != "curl_exec":
                op = "unknown" if op == "read" else op  # a helper was given the handle
                continue
            else:
                continue
            for key, value in options:
                option = _text(key)
                if option == "CURLOPT_URL":
                    url = url or self._url(value)
                elif option == "CURLOPT_CUSTOMREQUEST":
                    sent = _literal(value)
                    if sent is None:
                        op = "unknown" if op == "read" else op
                    elif sent.upper() not in {"GET", "HEAD"}:
                        op = "write"
                elif option in {"CURLOPT_POST", "CURLOPT_POSTFIELDS", "CURLOPT_PUT", "CURLOPT_UPLOAD"}:
                    if _text(value).lower() not in {"false", "0"}:
                        op = "write"
                elif not option.startswith("CURLOPT_"):
                    op = "unknown" if op == "read" else op
        return self._effect(node, "http_out", op, url, returns=_SCALAR)

    def _helper(self, node, name: str) -> _Outcome | None:
        """Laravel's global helper functions."""
        args = _positional(node)
        first = args[0] if args else None
        if name in {"dispatch", "dispatch_sync", "dispatch_now"}:
            return self._queue(node, first, sync=name != "dispatch")
        if name == "bcrypt":
            return self._effect(node, "auth", "write", returns=_SCALAR)
        if name == "request" and first is not None:
            if (key := _literal(first)) is not None:
                self._param(key.split(".", 1)[0], None)
            return _Outcome(returns=_SCALAR)
        if name in {"app", "resolve"}:
            return _Outcome(returns=self._made(node) if args else _Type("container"))
        if name == "cache" and first is not None and first.type == "array_creation_expression":
            return self._effect(node, "db", "write", "cache", verb="write")
        ran = args[:1] if name == "value" else args[1:] if name == "optional" else []
        if any(self.type(value) is None for value in ran):
            return None  # these run a closure they are given
        if name in LARAVEL_HELPERS:
            kind = LARAVEL_HELPERS[name]
            return _Outcome(returns=_Type(kind) if kind else None)
        return None


# -- routes -----------------------------------------------------------------


@dataclass(frozen=True)
class _Group:
    """What the groups around a Laravel route add to it."""

    prefix: str = ""
    middleware: tuple[str, ...] = ()
    namespace: str = ""
    controller: str = ""


@dataclass
class _Included:
    """A route file loaded from inside a group."""

    file: str
    middleware: tuple[str, ...]


def _singular(word: str) -> str:
    """The parameter Laravel names after a resource: `photos` -> `photo`."""
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith(("sses", "uses", "shes", "ches", "xes", "zes")):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us")):
        word = word[:-1]
    return word.replace("-", "_")


def _route_path(path: str) -> str:
    """`{post:slug}`, `{id<\\d+>}` and `{!page}` as plain `{post}`, `{id}`, `{page}`.
    An optional parameter keeps its `?`, which marks the path as not concrete."""
    def plain(match: re.Match[str]) -> str:
        name, rest = match.group(1), match.group(2)
        return f"{{{name}?}}" if "?" in re.sub(r"<.*>", "", rest) else f"{{{name}}}"

    path = path.replace(_PLACEHOLDER, "<dynamic>")
    return re.sub(r"\{!?(\w+)((?:<[^{}]*(?:\{[^{}]*\}[^{}]*)*>)?[^{}]*)\}", plain, path)


class _LaravelRoutes:
    """The routes of one file, with the groups they are written in."""

    def __init__(self, program: _Program, unit: PhpUnit, body: _Body):
        self.program = program
        self.unit = unit
        self.body = body
        self.names = body.names
        self.entries: list[EntryPoint] = []
        self.closures: dict[str, object] = {}  # function name -> closure
        self.mounts: list[Mount] = []
        self.included: list[_Included] = []
        self.built: set[tuple[str, str]] = set()  # (handler, constructor of the controller)

    def read(self, root) -> None:
        stack = [(root, _Group())]
        while stack:
            node, group = stack.pop()
            if node.type in {*_METHOD_CALLS, "scoped_call_expression"}:
                chain = self._chain(node)
                if chain is not None:
                    stack += [(body, inner) for body, inner in self._route(chain, group) if body is not None]
                    continue
                if _text(_field(node, "name")) == "withRouting":
                    self._with_routing(node)
            elif node.type in _INCLUDES and node.named_children and group != _Group():
                self._include(node, node.named_children[0], group)
            stack += [(child, group) for child in reversed(node.named_children)]

    def _chain(self, node) -> list[tuple[str, object]] | None:
        """[(method, call), ...] of `Route::a()->b()->c()`, or None for any other call."""
        out = []
        while node is not None and node.type in _METHOD_CALLS:
            out.append((_text(_field(node, "name")), node))
            node = _field(node, "object")
        if node is None or node.type != "scoped_call_expression":
            return None
        scope = self.names.cls(_text(_field(node, "scope"))).lower()
        facade = scope == "illuminate\\support\\facades\\route" or (scope == "route" and self.program.laravel)
        if not facade or self.program.declared(scope):
            return None
        out.append((_text(_field(node, "name")), node))
        return out[::-1]

    def _string(self, node) -> str:
        return self.body.strings(node)[0]

    def _route(self, chain: list[tuple[str, object]], group: _Group) -> list[tuple[object, _Group]]:
        """Read one `Route::` statement; returns the group bodies inside it."""
        inner: list[tuple[object, _Group]] = []
        added: list[EntryPoint] = []
        for method, call in chain:
            args = _positional(call)
            first = args[0] if args else None
            if method == "prefix" and first is not None:
                if added:
                    for ep in added:
                        ep.path = _join(self._string(first), ep.path)
                else:
                    group = replace(group, prefix=_join(group.prefix, self._string(first)))
            elif method == "middleware":
                names = tuple(_middleware_names(args, self.names))
                for ep in added:
                    ep.middleware += [n for n in names if n not in ep.middleware]
                if not added:
                    group = replace(group, middleware=(*group.middleware, *names))
            elif method == "withoutMiddleware":
                dropped = set(_middleware_names(args, self.names))
                for ep in added:
                    ep.middleware = [m for m in ep.middleware if m not in dropped]
                if not added:
                    group = replace(group, middleware=tuple(m for m in group.middleware if m not in dropped))
            elif method == "controller" and first is not None and not added:
                group = replace(group, controller=self._class_name(first, group))
            elif method == "namespace" and first is not None:
                group = replace(group, namespace=f"{group.namespace}\\{self._string(first)}".strip("\\"))
            elif method == "group" and first is not None:
                if len(args) > 1:
                    group = self._group_options(args[0], group)
                inner += self._group_body(call, args[-1], group)
            elif method in {*_VERBS, "any", "match"} and len(args) > (2 if method == "match" else 1):
                added = self._verb(call, method, args, group)
                self.entries += added
            elif method in {"resource", "apiResource"} and len(args) > 1:
                options = dict(self._options(args[2])) if len(args) > 2 else {}
                added = self._resource(chain, call, args[0], args[1], group, method == "apiResource", options)
                self.entries += added
            elif method in {"resources", "apiResources"} and first is not None:
                for key, value in _array_items(first):
                    added += self._resource(chain, call, key, value, group, method == "apiResources", {})
                self.entries += added
        for ep in added:
            ep.name = f"{ep.method} {ep.path}"
        return inner

    @staticmethod
    def _options(node) -> Iterator[tuple[str, object]]:
        for key, value in _array_items(node):
            if key is not None and (name := _literal(key)):
                yield name, value

    def _group_options(self, node, group: _Group) -> _Group:
        for name, value in self._options(node):
            if name == "prefix":
                group = replace(group, prefix=_join(group.prefix, self._string(value)))
            elif name == "middleware":
                group = replace(group, middleware=(*group.middleware, *_middleware_names([value], self.names)))
            elif name == "namespace":
                group = replace(group, namespace=f"{group.namespace}\\{self._string(value)}".strip("\\"))
        return group

    def _group_body(self, call, target, group: _Group) -> list[tuple[object, _Group]]:
        if target.type in _CLOSURES:
            return [(_field(target, "body"), group)]
        self._include(call, target, group)
        return []

    def _include(self, node, target, group: _Group) -> None:
        file = self._file(target)
        if file is None:
            return
        self.included.append(_Included(file, group.middleware))
        if group.prefix.strip("/"):
            self.mounts.append(Mount("laravel", _route_path(group.prefix), file, self.unit.rel, _line(node)))

    def _file(self, node) -> str | None:
        """The route file named by `base_path('routes/api.php')` or `__DIR__.'/api.php'`."""
        here = posixpath.dirname(self.unit.rel)
        if node.type == "function_call_expression" and _text(_field(node, "function")) == "base_path":
            args = _positional(node)
            path = _literal(args[0]) if args else None
        else:
            path = self._string(node).removeprefix(_PLACEHOLDER)
            if "__DIR__" in _text(node):
                found = posixpath.normpath(posixpath.join(here, path.lstrip("/")))
                return found if found in self.program.files else None
        while path and _PLACEHOLDER not in path:  # base_path() is some folder above this file
            found = posixpath.normpath(posixpath.join(here, path.lstrip("/")))
            if found in self.program.files:
                return found
            if not here:
                break
            here = posixpath.dirname(here)
        return None

    def _with_routing(self, node) -> None:
        """Laravel 11's `bootstrap/app.php`: the `api` file is served under `/api`."""
        named = dict(_args(node))
        if "api" in named and (file := self._file(named["api"])) is not None:
            prefix = self._string(named["apiPrefix"]) if "apiPrefix" in named else "api"
            if prefix.strip("/"):
                self.mounts.append(Mount("laravel", _route_path(prefix), file, self.unit.rel, _line(node)))
            self.included.append(_Included(file, ()))

    def _class_name(self, node, group: _Group) -> str:
        """The controller named by `X::class` or by a string, which Laravel looks
        up in the group's namespace below `App\\Http\\Controllers`."""
        if node.type == "class_constant_access_expression":
            return self.names.cls(_text(node.named_children[0]))
        name = self._string(node).lstrip("\\")
        inside = f"{group.namespace}\\{name}".strip("\\")
        options = [inside, f"App\\Http\\Controllers\\{inside}", name]
        return next((option for option in options if self.program.declared(option)), options[1])

    def _handler(self, node, group: _Group, label: str) -> tuple[str, list[str]]:
        """(handler, constructor middleware) for what a route is given to run."""
        if node.type in _CLOSURES:
            name = label
            while name in self.closures:
                name = f"{label[:-1]} line {_line(node)}>" if name == label else f"{name}'"
            self.closures[name] = node
            return f"{self.unit.rel}::{name}", []
        cls, method = "", "__invoke"
        if node.type == "array_creation_expression":
            named = dict(self._options(node))
            if "uses" in named:
                handler, middleware = self._handler(named["uses"], group, label)
                own = _middleware_names([named["middleware"]], self.names) if "middleware" in named else []
                return handler, own + middleware
            items = [value for _, value in _array_items(node)]
            if items:
                cls = self._class_name(items[0], group)
            if len(items) > 1:
                method = _literal(items[1]) or "<dynamic>"
        elif node.type == "class_constant_access_expression":
            cls = self._class_name(node, group)
        elif (text := _literal(node)) is not None:
            if group.controller and "@" not in text:
                cls, method = group.controller, text
            else:
                cls = self._class_name(node, group).partition("@")[0]
                if "@" in text:
                    method = text.partition("@")[2]
                    whole = text.partition("@")[0].lstrip("\\")
                    inside = f"{group.namespace}\\{whole}".strip("\\")
                    options = [inside, f"App\\Http\\Controllers\\{inside}", whole]
                    cls = next((option for option in options if self.program.declared(option)), options[1])
        if not cls:
            return self.body.callee(node), []
        return self._method(cls, method)

    def _method(self, cls: str, method: str) -> tuple[str, list[str]]:
        info = self.program.cls(cls)
        found = self.program.method(info, method) if info is not None else None
        middleware = _constructor_middleware(self.program, info, method) if info is not None else []
        if found is None or found.abstract:
            return f"{cls}.{method}".replace("\\", "."), middleware
        if (constructor := self.program.method(info, "__construct")) is not None:
            self.built.add((found.key, constructor.key))
        return found.key, middleware

    def _entry(self, call, verb: str, path: str, handler: str, middleware: Iterable[str]) -> EntryPoint:
        # A chain is one statement over several lines: point at its first one.
        first = call
        while first.type in _METHOD_CALLS:
            first = _field(first, "object")
        return EntryPoint(kind="http_route", framework="laravel", handler=handler, file=self.unit.rel,
                          line=_line(first), name=f"{verb} {path}", method=verb, path=path,
                          middleware=list(dict.fromkeys(middleware)))

    def _verb(self, call, method: str, args: list, group: _Group) -> list[EntryPoint]:
        verbs = [method.upper()]
        if method == "match":
            verbs = [v.upper() for v in _string_list([args[0]])] or ["ANY"]
            args = args[1:]
        path = _route_path(_join(group.prefix, self._string(args[0])))
        handler, middleware = self._handler(args[1], group, f"<{verbs[0]} {path}>")
        return [self._entry(call, verb, path, handler, (*group.middleware, *middleware)) for verb in verbs]

    def _resource(self, chain, call, name_node, controller, group: _Group, api: bool,
                  options: dict[str, object]) -> list[EntryPoint]:
        if name_node is None:
            return []
        cls = self._class_name(controller, group)
        for method, later in chain:
            if method in {"only", "except", "parameters"}:
                options = {**options, method: _positional(later)}
        only = self._listed(options.get("only"))
        excepted = self._listed(options.get("except")) or []
        renamed: dict[str, str] = {}
        given = options.get("parameters")
        for node in given if isinstance(given, list) else [given] if given is not None else []:
            renamed |= {key: _literal(value) or "id" for key, value in self._options(node)}
        path = group.prefix
        parts = self._string(name_node).strip("/").split(".")
        for part in parts[:-1]:
            path = _join(path, f"{part}/{{{renamed.get(part, _singular(part.rpartition('/')[2]))}}}")
        path = _join(path, parts[-1])
        param = renamed.get(parts[-1], _singular(parts[-1].rpartition("/")[2]))
        out = []
        for action, verb, suffix in _RESOURCE_ACTIONS:
            if (api and action in {"create", "edit"}) or (only is not None and action not in only) \
                    or action in excepted:
                continue
            handler, middleware = self._method(cls, action)
            where = _route_path(path + suffix.replace("{id}", f"{{{param}}}"))
            out.append(self._entry(call, verb, where, handler, (*group.middleware, *middleware)))
        return out

    @staticmethod
    def _listed(value) -> list[str] | None:
        if value is None:
            return None
        return _string_list(value if isinstance(value, list) else [value])


def _constructor_middleware(program: _Program, info: _ClassInfo, method: str) -> list[str]:
    """Middleware the controller, or a parent in the repo, puts on `method`."""
    return [name for part in program.lineage(info) for names, only, excepted in part.middleware
            if (only is None or method.lower() in only) and method.lower() not in excepted for name in names]


class _SymfonyRoutes:
    """`#[Route]` attributes and `@Route` annotations of one class."""

    def __init__(self, unit: PhpUnit, names: _Names):
        self.unit = unit
        self.names = names

    def _is_route(self, node) -> bool:
        name = self.names.cls(_text(node.named_children[0]))
        return name.lower() in {"symfony\\component\\routing\\attribute\\route",
                                "symfony\\component\\routing\\annotation\\route"}

    def _routes(self, node) -> list[tuple[int, list[str], list[str] | None]]:
        """(line, paths, methods or None) of each route on a class or method."""
        out = []
        for attr in _attributes(node):
            if not self._is_route(attr):
                continue
            paths, methods = [""], None
            for index, (name, value) in enumerate(_args(attr)):
                if name == "path" or (not name and index == 0):
                    paths = _string_list([value]) or ["<dynamic>"]
                elif name == "methods":
                    methods = self._methods(value)
            out.append((_line(attr), paths, methods))
        doc = _doc_above(node)
        if not out and "@Route(" in doc and any(t.lower().endswith("annotation\\route")
                                                for t in self.names.classes.values()):
            start = _line(node.prev_named_sibling)
            for match in _ANNOTATION_PATH_RE.finditer(doc):
                listed = _ANNOTATION_METHODS_RE.search(match.group(2))
                methods = re.findall(r"\"([^\"]+)\"", listed.group(1)) if listed else None
                out.append((start + doc.count("\n", 0, match.start()), [match.group(1)], methods))
        return out

    @staticmethod
    def _methods(node) -> list[str]:
        values = [v for _, v in _array_items(node)] if node.type == "array_creation_expression" else [node]
        out = []
        for value in values:
            text = _literal(value)
            if text is None and "::METHOD_" in _text(value):
                text = _text(value).rpartition("::METHOD_")[2]
            out.append((text or "ANY").upper())
        return ["ANY"] if "ANY" in out else out

    def _granted(self, node) -> list[str]:
        roles = []
        for attr in _attributes(node):
            if _short(_text(attr.named_children[0])) == "IsGranted":
                args = _args(attr)
                roles.append((_literal(args[0][1]) if args else None) or "role")
        roles += _ANNOTATION_GRANTED_RE.findall(_doc_above(node))
        return [IS_GRANTED] if any(role not in _PUBLIC_ATTRIBUTES for role in roles) else []

    def read(self, node, info: _ClassInfo) -> list[EntryPoint]:
        body = _field(node, "body")
        prefixes = self._routes(node)
        methods = [m for m in body.named_children if m.type == "method_declaration"] if body is not None else []
        routed = [(m, self._routes(m)) for m in methods]
        out = []
        if prefixes and not any(routes for _, routes in routed):
            # An invokable controller carries its route on the class.
            routed = [(m, prefixes) for m in methods if _text(_field(m, "name")).lower() == "__invoke"]
            prefixes = []
        _, prefix_paths, prefix_methods = prefixes[0] if prefixes else (0, [""], None)
        for method, routes in routed:
            found = info.methods.get(_text(_field(method, "name")).lower())
            granted = self._granted(node) or self._granted(method)
            for line, paths, verbs in routes:
                for path in (_route_path(_join(a, b)) for a in prefix_paths for b in paths):
                    for verb in verbs or prefix_methods or ["ANY"]:
                        verb = verb.upper()
                        out.append(EntryPoint(kind="http_route", framework="symfony", handler=found.key,
                                              file=self.unit.rel, line=line, name=f"{verb} {path}", method=verb,
                                              path=path, middleware=list(granted)))
        return out


# -- the analyzer and the link step -----------------------------------------


def _parser():
    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_php.language_php()))


class PhpAnalyzer:
    languages = ("php",)

    def __init__(self) -> None:
        self._parser = None

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        """What the file declares. `link_php` adds functions and entry points."""
        module = Module(path=source.rel, language="php", name=source.rel.removesuffix(".php"),
                        lines=text.count("\n") + (0 if text.endswith("\n") or not text else 1))
        unit = PhpUnit(source.rel, text.encode("utf-8", errors="replace"))
        if self._parser is None:
            self._parser = _parser()
        root = self._parser.parse(unit.source).root_node
        if root.has_error:
            # tree-sitter recovers from errors; keep going but say so.
            module.parse_error = "syntax errors (partial parse)"
            unit.broken = _first_error(root)
        unit.scopes = _scopes(root)
        taken: set[str] = set()
        for node in _walk(root):
            if node.type in _CLASS_NODES:
                info = _declare_class(node, unit.names(node), source.rel, taken)
                if info is not None:
                    unit.classes[node.start_byte] = info
                    module.classes.append(Class(
                        name=info.qualname, line=info.line, bases=[b for b in (info.parent, *info.interfaces) if b],
                        methods=[m.name for m in info.methods.values()], docstring=_doc_line(_doc_above(node))))
            elif node.type == "function_definition":
                name = _text(_field(node, "name"))
                full = f"{unit.names(node).namespace}\\{name}".lstrip("\\")
                unit.functions[node.start_byte] = (full, name)
                around = node.parent
                if around.type == "compound_statement":
                    around = around.parent
                if around.type not in {"program", "namespace_definition"}:
                    unit.conditional.add(full.lower())
        return FileResult(module=module, php=unit)


def link_php(results: list[FileResult]) -> None:
    """Resolve calls, side effects and entry points across the repo's PHP files."""
    linked = [r for r in results if r.php is not None]
    if not linked:
        return
    program = _Program([r.php for r in linked])
    parser = _parser()
    included: dict[str, list[tuple[str, ...]]] = {}
    built: set[tuple[str, str]] = set()
    for result in linked:
        files, controllers = _link_file(program, result, parser.parse(result.php.source).root_node)
        built |= controllers
        for item in files:
            included.setdefault(item.file, []).append(item.middleware)
        result.php = None
    for result in linked:
        # A route file is guarded by a group only if every place that loads it is.
        groups = included.get(result.module.path, [])
        shared = [m for m in groups[0] if all(m in g for g in groups)] if groups else []
        for ep in result.entry_points:
            if ep.framework == "laravel" and ep.kind == "http_route":
                ep.middleware = list(dict.fromkeys([*shared, *ep.middleware]))
    functions = {f"{r.module.path}::{f.qualname}": f for r in linked for f in r.module.functions}
    for handler, constructor in sorted(built):
        _run_constructor(functions, handler, constructor)


def _run_constructor(functions: dict[str, Function], handler: str, constructor: str) -> None:
    """A controller is built for each request, so what its constructor does is
    part of the flow. Most only store what they are given, which adds nothing."""
    action, setup = functions.get(handler), functions.get(constructor)
    if action is None or setup is None or handler == constructor or constructor in action.calls:
        return
    if setup.side_effects or any(call in functions for call in setup.calls):
        action.calls = sorted([*action.calls, constructor])
        action.call_sites[constructor] = action.line


def _function_of(body: _Body, qualname: str, node, docstring: str = "", decorators: list[str] | None = None) -> Function:
    body.scan()
    return Function(
        qualname=qualname, line=_line(node), end_line=node.end_point[0] + 1, params=list(body.params.values()),
        decorators=decorators or [], calls=sorted(body.calls), side_effects=body.effects, docstring=docstring,
        call_sites=dict(sorted(body.calls.items())))


def _link_file(program: _Program, result: FileResult, root) -> tuple[list[_Included], set[tuple[str, str]]]:
    """Fill in one file; returns the route files it loads and the controllers it routes to."""
    module, unit = result.module, result.php
    main = _Body(program, unit, root, None)
    main.names = unit.scopes[-1][1]
    routes = _LaravelRoutes(program, unit, main)
    if b"Route" in unit.source or b"withRouting" in unit.source:
        routes.read(root)
    result.entry_points += routes.entries
    result.mounts += routes.mounts
    if routes.closures:
        main = _Body(program, unit, root, None, skip=[node.id for node in routes.closures.values()])
        main.names = unit.scopes[-1][1]
    for qualname, closure in routes.closures.items():
        module.functions.append(_function_of(_Body(program, unit, closure, None), qualname, closure))

    for node in _walk(root):
        if node.type == "function_definition" and node.start_byte in unit.functions:
            qualname = unit.functions[node.start_byte][1]
            module.functions.append(_function_of(_Body(program, unit, node, None), qualname, node,
                                                 _doc_line(_doc_above(node))))
        elif node.type in _CLASS_NODES and node.start_byte in unit.classes:
            info = unit.classes[node.start_byte]
            _link_class(program, module, unit, node, info)
            routed = _SymfonyRoutes(unit, unit.names(node)).read(node, info)
            result.entry_points += routed
            if (constructor := program.method(info, "__construct")) is not None:
                routes.built |= {(ep.handler, constructor.key) for ep in routed}
            result.entry_points += _command_entry(program, module, info)
    result.entry_points += _schedule_entries(program, unit, root)

    page = _page_entry(unit, root)
    top = _function_of(main, MAIN, root)
    if page is not None:
        page.params = list(top.params)
        result.entry_points.append(page)
    if page is not None or top.side_effects or any("::" in call and "/" in call for call in top.calls):
        module.functions.append(top)
    module.functions.sort(key=lambda f: (f.line, f.qualname))
    module.imports = _imports(program, unit)
    imported = [t for _, names in unit.scopes for t in names.classes.values()]
    if any(t.startswith("Illuminate\\") for t in imported):
        result.frameworks.add("laravel")
    result.frameworks |= {ep.framework for ep in result.entry_points}
    return routes.included, routes.built


def _link_class(program: _Program, module: Module, unit: PhpUnit, node, info: _ClassInfo) -> None:
    body = _field(node, "body")
    for member in body.named_children if body is not None else ():
        if member.type != "method_declaration":
            continue
        name = _text(_field(member, "name"))
        attributes = [_text(a.named_children[0]).lstrip("\\") for a in _attributes(member)]
        module.functions.append(_function_of(
            _Body(program, unit, member, info), f"{info.qualname}.{name}", member, _doc_line(_doc_above(member)),
            sorted({a.replace("\\", ".") for a in attributes if _short(a) not in {"Route", "IsGranted"}})))


def _imports(program: _Program, unit: PhpUnit) -> dict[str, str]:
    """`use` targets: the file's module for a class in the repo, else a dotted name."""
    out = {}
    for _, names in unit.scopes:
        for target in names.classes.values():
            info = program.cls(target)
            out[_short(target)] = info.file.removesuffix(".php") if info is not None else target.replace("\\", ".")
    return dict(sorted(out.items()))


def _signature_params(signature: str) -> list[Param]:
    """`orders:purge {store} {--days=30 : How many}` -> store, --days."""
    out = []
    for text in re.findall(r"\{([^{}]*)\}", signature):
        name = text.split(" : ", 1)[0].strip()
        optional = name.startswith("--") or "=" in name or name.endswith(("?", "*?"))
        name = name.split("=", 1)[0].rstrip("?*").split("|")[-1]
        out.append(Param(name=f"--{name}" if text.strip().startswith("--") and not name.startswith("--") else name,
                         required=not optional))
    return out


def _command_entry(program: _Program, module: Module, info: _ClassInfo) -> list[EntryPoint]:
    if info.kind != "class" or info.abstract or program.base(info) != "command":
        return []
    runner = program.runner(info)
    params = _signature_params(info.strings.get("$signature", ""))
    handler = runner.key if runner is not None else f"{info.name}.handle".replace("\\", ".")
    for function in module.functions:
        if handler == f"{module.path}::{function.qualname}":
            function.params = params  # the pipeline reads a flow's inputs off its handler
    name = program.command_name(info) or info.qualname
    return [EntryPoint(kind="cli_command", framework="laravel", handler=handler, file=info.file, line=info.line,
                       name=f"artisan {name}", params=params)]


def _schedule_entries(program: _Program, unit: PhpUnit, root) -> list[EntryPoint]:
    """`$schedule->command('orders:purge')->daily()` and `->job(new SyncStock)`."""
    if b"chedule" not in unit.source:
        return []
    out = []
    for node in _walk(root):
        if node.type not in {*_METHOD_CALLS, "scoped_call_expression"}:
            continue
        method = _text(_field(node, "name"))
        names = unit.names(node)
        if node.type == "scoped_call_expression":
            scope = names.cls(_text(_field(node, "scope"))).lower()
            scheduled = scope == "illuminate\\support\\facades\\schedule"
        else:
            scheduled = _text(_field(node, "object")) == "$schedule"
        args = _positional(node)
        if not scheduled or method not in {"command", "job"} or not args:
            continue
        target = args[0]
        name_node = _new_class(target) if target.type == "object_creation_expression" else None
        if target.type == "class_constant_access_expression":
            name_node = target.named_children[0]
        info = program.cls(names.cls(_text(name_node))) if name_node is not None else None
        label = _text(name_node) or _literal(target) or _text(target)
        runner = program.runner(info) if info is not None else program.command(_literal(target) or "")
        outer = node.parent
        when = ""
        if outer is not None and outer.type in _METHOD_CALLS:
            when = " ".join([_text(_field(outer, "name")), *_string_list(_positional(outer))])
        out.append(EntryPoint(
            kind="scheduled_job", framework="laravel",
            handler=runner.key if runner is not None else _short(label).replace("::", "."), file=unit.rel,
            line=_line(node), name=f"job {_short(label)}" + (f" ({when})" if when else "")))
    return out


def _page_entry(unit: PhpUnit, root) -> EntryPoint | None:
    """A file that reads request data and has code of its own to run. One that
    only declares classes or functions does nothing when it is requested, and a
    Blade template is not requested at all."""
    if unit.rel.endswith(".blade.php"):
        return None
    read = {_text(n) for n in _walk(root) if n.type == "variable_name" and _text(n) in _SUPERGLOBALS}
    read |= {"$_POST" if _text(n) == "INPUT_POST" else "$_GET"
             for n in _walk(root) if n.type == "name" and _text(n) in _FILTER_INPUT}
    quiet = {*_DECLARATIONS, "php_tag", "comment", "namespace_use_declaration", "declare_statement",
             "const_declaration", "empty_statement", "php_end_tag"}
    statements = list(root.named_children)
    for node in root.named_children:
        if node.type == "namespace_definition" and (body := _field(node, "body")) is not None:
            statements += body.named_children
    runs = any(s.type not in {*quiet, "namespace_definition"} and _text(s).strip() and not _only_includes(s)
               for s in statements)
    if not read or not runs:
        return None
    method = "POST" if "$_POST" in read else "GET"
    path = f"/{unit.rel}"
    return EntryPoint(kind="http_route", framework="php", handler=f"{unit.rel}::{MAIN}", file=unit.rel, line=1,
                      name=f"{method} {path}", method=method, path=path)


def _only_includes(node) -> bool:
    return node.type == "expression_statement" and bool(node.named_children) \
        and node.named_children[0].type in _INCLUDES
