"""
Ruby analyzer for `legacy2mcp analyze`, built on tree-sitter. Nothing from
the scanned repo is executed, and no Ruby toolchain is needed.

Per file it extracts the constant path of every class and module, each
method with the calls it makes and its side effects (db, outbound HTTP,
email, payment, queue, file, auth), the `params[...]` inputs a method reads,
and the entry points:

- Rails `config/routes.rb`: `get`/`post`/`put`/`patch`/`delete`, `match` and
  `root`; `resources`/`resource` expanded to their standard actions
  (honouring `only:`/`except:`); `namespace` and `scope` prefixes, also inside
  a resource, nested resources, `member`/`collection` and `constraints`
  blocks. A route's handler is the
  controller constant the route names (`Admin::OrdersController.index`),
  and the class is found in whichever file defines it: Ruby has no imports,
  and Rails links routes to controllers by naming convention rather than by
  a reference. Prefixes are applied while walking the route table, so
  `Mount` is not used -- a `namespace` block sits in the same file as the
  routes it wraps.
- Sinatra: `get "/x" do ... end` (and the other verbs) at the top level or
  inside a `Sinatra::Base` subclass.
- ActiveJob and Sidekiq `perform` methods, Rake `task` blocks, and `whenever`
  `every ... do runner "Class.method" end` schedules.

Devise-style `before_action` / `skip_before_action` filters are recorded as
the wrapping middleware of the actions they cover, which is how the pipeline
decides whether a route is authenticated.

Ruby has no declared types, so call resolution stays pragmatic. A call is
qualified through the constant path it was written with
(`OrderService.new(o).refund` -> `OrderService.refund`), a class file
registers its methods as `exports` so `Resolver` can find them from another
file, and a call through a variable whose type isn't visible is recorded but
not followed.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import Class, EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_ruby
except ImportError:  # pragma: no cover - exercised only without the extra installed
    tree_sitter = None

HTTP_METHODS = ("get", "post", "put", "patch", "delete")
_ROUTE_VERBS = (*HTTP_METHODS, "head", "options")
_CALL_TYPES = {"call", "command", "command_call"}
_SCOPE_TYPES = {"method", "singleton_method", "class", "module"}

# Rails `resources`/`resource` standard actions: action -> [(verb, path suffix)].
_RESOURCE_ACTIONS = {
    "index": (("GET", ""),),
    "create": (("POST", ""),),
    "new": (("GET", "/new"),),
    "edit": (("GET", "/{id}/edit"),),
    "show": (("GET", "/{id}"),),
    "update": (("PATCH", "/{id}"), ("PUT", "/{id}")),
    "destroy": (("DELETE", "/{id}"),),
}
_SINGULAR_RESOURCE_ACTIONS = {
    "create": (("POST", ""),),
    "new": (("GET", "/new"),),
    "edit": (("GET", "/edit"),),
    "show": (("GET", ""),),
    "update": (("PATCH", ""), ("PUT", "")),
    "destroy": (("DELETE", ""),),
}
# Blocks around routes that only say when they apply.
_TRANSPARENT_ROUTE_BLOCKS = {
    "constraints", "defaults", "shallow", "authenticate", "authenticated", "unauthenticated", "devise_scope", "as",
}
_MAX_ROUTE_BLOCKS = 10_000
_MAX_ROUTE_DEPTH = 128
_RESOURCE_ACTION_ORDER = ("index", "create", "new", "edit", "show", "update", "destroy")

_PAYMENT_ROOTS = {"Stripe", "Braintree", "Paypal", "PayPal", "Razorpay", "Adyen", "Square"}
_PAYMENT_READ = {"retrieve", "list", "search", "all", "get"}
_EMAIL_ROOTS = {"Postmark", "SendGrid", "Mailgun", "Resend"}
_MAIL_DELIVER = {"deliver_now", "deliver_later", "deliver_now_later", "deliver"}
_ENQUEUE_CALLS = {"perform_later", "perform_async", "perform_in", "perform_at", "perform_bulk", "enqueue"}
_AUTH_WRITE_CALLS = {
    "sign_in", "sign_out", "sign_up", "reset_password", "send_reset_password_instructions",
    "bypass_sign_in", "update_password", "invalidate_all_sessions", "change_password",
}
_AUTH_READ_CALLS = {
    "authenticate", "authenticate_user", "authenticate_admin", "require_login", "valid_password",
    "authenticated", "user_signed_in",
}
_HTTP_ROOTS = {"Net", "Faraday", "HTTParty", "RestClient", "HTTP", "Typhoeus", "Excon", "HTTPX"}
_HTTP_READ = {"get", "head", "get_response", "get_print"}
_HTTP_WRITE = {"post", "put", "patch", "delete", "post_form", "request"}
_RAW_SQL_CALLS = {"execute", "exec_query", "exec_update", "exec_insert", "exec_delete", "find_by_sql",
                  "select_all", "select_one", "select_value", "select_values", "select_rows"}
# `SELECT 1; #{more}`: a whole statement that can't be seen.
_HIDDEN_STATEMENT_RE = re.compile(r";\s*\{\}")
_SQL_WRAPPERS = {"sql", "format", "sprintf", "String"}
_AR_READ = {
    "find", "find_by", "where", "all", "first", "last", "take", "pluck", "count", "exists",
    "sum", "average", "minimum", "maximum", "order", "limit", "offset", "includes", "joins",
    "find_each", "find_in_batches", "select", "distinct", "group", "reorder", "none", "sole",
}
_AR_WRITE = {
    "create", "save", "update", "update_attribute", "update_attributes", "update_all", "upsert",
    "insert", "insert_all", "destroy", "destroy_all", "delete", "delete_all", "touch",
    "increment", "increment_counter", "decrement", "decrement_counter", "find_or_create_by",
    "find_or_initialize_by", "first_or_create",
}
_PASSWORD_WRITE_CALLS = {"update", "update_attribute", "update_attributes"}
_NOT_MODELS = {
    "Rails", "URI", "JSON", "Time", "Date", "SecureRandom", "Logger", "Kernel", "Struct", "Set",
    "Hash", "Array", "String", "Integer", "Float", "File", "Dir", "ENV", "Regexp", "Range",
    "Math", "Process", "Thread", "GC", "Object", "ApplicationRecord", "ActiveRecord",
}
_PATH_PARAM_RE = re.compile(r":([A-Za-z_]\w*)")
_CANONICAL_ACTIONS = frozenset({"index", "create", "new", "show", "update", "destroy"})
# Rails' own rules (active_support/inflections.rb). The first that matches is used.
_UNCOUNTABLE_RE = re.compile(r"\b(?:equipment|information|rice|money|species|series|fish|sheep|jeans|police)$")
_PLURAL_RULES = [(re.compile(singular), plural) for singular, plural in (
    (r"zombies?$", "zombies"), (r"moves?$", "moves"), (r"sex(es)?$", "sexes"), (r"child(ren)?$", "children"),
    (r"m[ae]n$", "men"), (r"(person|people)$", "people"),
    (r"(quiz)$", r"\1zes"), (r"^(oxen)$", r"\1"), (r"^(ox)$", r"\1en"), (r"^(m|l)(ouse|ice)$", r"\1ice"),
    (r"(matr|vert|ind)(?:ix|ex)$", r"\1ices"), (r"(x|ch|ss|sh)$", r"\1es"), (r"([^aeiouy]|qu)y$", r"\1ies"),
    (r"(hive)$", r"\1s"), (r"([^f])fe$", r"\1ves"), (r"([lr])f$", r"\1ves"), (r"sis$", "ses"), (r"([ti])(a|um)$", r"\1a"),
    (r"(buffal|tomat)o$", r"\1oes"), (r"(bu)s$", r"\1ses"), (r"(alias|status)$", r"\1es"),
    (r"(octop|vir)(i|us)$", r"\1i"), (r"^(ax|test)is$", r"\1es"), (r"s$", "s"), (r"$", "s"),
)]
_SINGULAR_RULES = [(re.compile(plural), singular) for plural, singular in (
    (r"zombies$", "zombie"), (r"moves$", "move"), (r"sexes$", "sex"), (r"children$", "child"),
    (r"men$", "man"), (r"people$", "person"),
    (r"(database)s$", r"\1"), (r"(quiz)zes$", r"\1"), (r"(matr)ices$", r"\1ix"), (r"(vert|ind)ices$", r"\1ex"),
    (r"^(ox)en", r"\1"), (r"(alias|status)(es)?$", r"\1"), (r"(octop|vir)(us|i)$", r"\1us"),
    (r"^(a)x[ie]s$", r"\1xis"), (r"(cris|test)(is|es)$", r"\1is"), (r"(shoe)s$", r"\1"), (r"(o)es$", r"\1"),
    (r"(bus)(es)?$", r"\1"), (r"^(m|l)ice$", r"\1ouse"), (r"(x|ch|ss|sh)es$", r"\1"), (r"(m)ovies$", r"\1ovie"),
    (r"(s)eries$", r"\1eries"), (r"([^aeiouy]|qu)ies$", r"\1y"), (r"([lr])ves$", r"\1f"), (r"(tive)s$", r"\1"),
    (r"(hive)s$", r"\1"), (r"([^f])ves$", r"\1fe"), (r"(^analy)(sis|ses)$", r"\1sis"),
    (r"(analy|ba|diagno|parenthe|progno|synop|the)(sis|ses)$", r"\1sis"), (r"([ti])a$", r"\1um"),
    (r"(n)ews$", r"\1ews"), (r"(ss)$", r"\1"), (r"s$", ""),
)]
_FORMAT_SUFFIX_RE = re.compile(r"\(\.:format\)$")
# Sinatra writes an optional trailing slash as `/?`; it is not part of the path.
_TRAILING_SLASH_OPTIONAL_RE = re.compile(r"/\?$")


def available() -> bool:
    return tree_sitter is not None


# -- small tree helpers -----------------------------------------------------


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _line(node) -> int:
    return node.start_point[0] + 1


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.named_children))


def _walk_outside_methods(node):
    """Every node except the inside of a `def`: a route verb in a method body
    is an HTTP client call, not a route."""
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        if n.type in ("method", "singleton_method"):
            continue
        stack.extend(reversed(n.named_children))


_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "s": " ", "\n": "", "\r\n": ""}
_CODE_ESCAPE_RE = re.compile(r"\\(?:u\{(?P<many>[^}]*)\}|u(?P<hex4>[0-9a-fA-F]{4})|x(?P<hex>[0-9a-fA-F]{1,2})|(?P<octal>[0-7]{1,3}))\Z")
_MAX_STEPS = 500
# These change only the whitespace of a text: `<<~SQL.squish`.
_WHITESPACE_CALLS = {"squish", "strip", "lstrip", "rstrip", "chomp", "strip_heredoc", "freeze"}


def _escape_value(text: str) -> str:
    """What an escape in a double-quoted string stands for: `\\n` is a line break, `\\"` a quote."""
    match = _CODE_ESCAPE_RE.match(text)
    if match is None:
        # An unknown one, such as a control character, still separates two words.
        return _ESCAPES.get(text[1:], text[1:] if len(text) == 2 and not text[1:].isalnum() else " ")
    if match["many"] is not None:
        codes = [int(c, 16) for c in match["many"].split() if re.fullmatch(r"[0-9a-fA-F]{1,6}", c)]
    elif match["octal"]:
        codes = [int(match["octal"], 8)]
    else:
        codes = [int(match["hex4"] or match["hex"], 16)]
    return "".join(_character(code) for code in codes)


def _character(code: int) -> str:
    if code < 32:
        return chr(code) if chr(code) in "\n\r\t" else " "
    return "\ufffd" if 0xD800 <= code <= 0xDFFF or code > 0x10FFFF else chr(code)


def _heredoc_body(start):
    """The body of a `<<~SQL`. It begins at the end of that line, after the bodies of
    the heredocs before it on the line, and is a later sibling of a node around `start`."""
    row = start.start_point[0]
    steps = _MAX_STEPS  # a generated line can be very long
    scope = start
    while True:
        body = scope.next_sibling
        while body is not None and body.type != "heredoc_body" and body.start_point[0] == row and steps > 0:
            body = body.next_sibling
            steps -= 1
        if body is not None and body.type == "heredoc_body" and body.start_point[0] == row:
            break
        scope = scope.parent
        if scope is None or steps <= 0:
            return None
    stack = []
    before = body.prev_sibling
    while before is not None and before.end_point[0] >= row and steps > 0:
        stack.append(before)
        before = before.prev_sibling
        steps -= 1
    while stack:
        n = stack.pop()
        steps -= 1
        if steps <= 0:
            return None
        if n.end_point[0] < row or n.start_byte >= start.start_byte or n.type == "heredoc_body":
            continue
        if n.type == "heredoc_beginning" and n.start_point[0] == row:
            body = body.next_sibling
            if body is None or body.type != "heredoc_body":
                return None
        stack.extend(n.children)
    end = next((c for c in body.children if c.type == "heredoc_end"), None)
    tag = _text(start).lstrip("<~-").strip("\"'`")
    return body if tag and _text(end).strip() == tag else None


def _string_value(node) -> str | None:
    """Literal value of a string node; `#{...}` interpolations become `{}`."""
    if node is None or node.type != "string":
        return None
    return _joined(node)


def _joined(node, sql: bool = False) -> str:
    out = []
    for c in node.named_children:
        if c.type in ("string_content", "heredoc_content"):
            out.append(_text(c))
        elif c.type == "escape_sequence":
            # `sql_effect` reads `\\n` in a query as it is written in most languages, so `\\\\` stays two.
            out.append("\\\\" if sql and _text(c) == "\\\\" else _escape_value(_text(c)))
        elif c.type == "interpolation":
            inner = _sql_value(c.named_children[0]) if sql and c.named_child_count == 1 else None
            out.append("{}" if inner is None else inner)
    return "".join(out)


def _sql_value(node) -> str | None:
    """The text of a query: a string, `"a" "b"`, or a heredoc, also with `.squish`."""
    if node is None:
        return None
    if node.type == "string":
        return _joined(node, sql=True)
    if node.type == "chained_string":
        return "".join(_sql_value(c) or "" for c in node.named_children)
    if node.type == "heredoc_beginning" and not _text(node).endswith("`"):
        body = _heredoc_body(node)
        return None if body is None else _joined(body, sql=True)
    if node.type == "call" and _text(node.child_by_field_name("method")) in _WHITESPACE_CALLS:
        value = _sql_value(node.child_by_field_name("receiver"))
        if value is not None and _text(node.child_by_field_name("method")) == "squish":
            return " ".join(value.split())  # a `-- comment` now goes on to the end
        return value
    return None


def _symbol_value(node) -> str | None:
    """`:orders` -> `orders`, `"orders"` -> `orders`, a constant as written."""
    if node is None:
        return None
    if node.type in ("simple_symbol", "bare_symbol", "hash_key_symbol"):
        return _text(node).lstrip(":")
    if node.type == "string":
        return _string_value(node)
    if node.type in ("constant", "scope_resolution", "identifier"):
        return _text(node)
    return None


def _key_name(node) -> str | None:
    """A hash key as written, without the trailing colon: `only:` -> `only`."""
    if node is None:
        return None
    if node.type in ("hash_key_symbol", "simple_symbol", "bare_symbol", "identifier"):
        return _text(node).lstrip(":")
    if node.type == "string":
        return _string_value(node)
    return None


def _method_name(call) -> str:
    return _text(call.child_by_field_name("method")) if call is not None else ""


def _args(call) -> list:
    args = call.child_by_field_name("arguments")
    return list(args.named_children) if args is not None else []


def _receiver(node) -> str:
    """`a.b.c` as written, with `X.new(...)` collapsed to `X` so that
    `OrderService.new(o).refund` reads as `OrderService.refund`."""
    if node is None:
        return ""
    t = node.type
    if t in _CALL_TYPES:
        name = _method_name(node)
        inner = _receiver(node.child_by_field_name("receiver"))
        if not name:
            return inner
        if name == "new":
            return inner
        return f"{inner}.{name}" if inner else name
    if t in ("constant", "scope_resolution", "identifier", "instance_variable", "class_variable",
             "global_variable", "self", "super", "integer", "float"):
        return _text(node)
    if t == "element_reference":
        return _receiver(node.child_by_field_name("object")) + "[]"
    if t in ("parenthesized_statements", "begin"):
        return _receiver(node.named_children[0]) if node.named_children else ""
    return ""


def _call_name(call) -> str:
    name = _method_name(call)
    if not name:
        return ""
    recv = _receiver(call.child_by_field_name("receiver"))
    return f"{recv}.{name}" if recv else name


def _statements(node) -> list:
    """Statements of a program, class body, or block."""
    if node is None:
        return []
    if node.type in ("program", "body_statement", "block_body", "then", "else", "begin",
                     "when", "elsif"):
        return list(node.named_children)
    return _block_statements(node)


def _conditional_bodies(node) -> list:
    """Branches of a route table that depend on config (`if ENV[...]`, `case`).

    Both branches are analyzed: which one a deployment takes is a runtime
    decision, and a route that only exists in one of them is still a route
    someone can call."""
    if node is None:
        return []
    bodies = []
    if node.type == "case":
        bodies = [child.child_by_field_name("body") if child.type == "when" else child
                  for child in node.named_children if child.type in ("when", "else")]
    while node is not None and node.type in ("if", "unless", "elsif"):
        bodies.append(node.child_by_field_name("consequence"))
        node = node.child_by_field_name("alternative")
        if node is not None and node.type != "elsif":
            bodies.append(node)
    return [body for body in bodies if body is not None]


def _block_statements(block) -> list:
    """Statements of a `do ... end` / `{ ... }` block, or of a class body."""
    if block is None:
        return []
    body = block.child_by_field_name("body")
    if body is None:
        return []
    return list(body.named_children)


def _options(nodes) -> dict:
    """Hash options passed either braced or as trailing keyword pairs."""
    out: dict = {}
    for node in nodes:
        if node.type == "hash":
            items = node.named_children
        elif node.type == "pair":
            items = [node]
        else:
            continue
        for pair in items:
            if pair.type != "pair":
                continue
            key = _key_name(pair.child_by_field_name("key"))
            if key:
                out.setdefault(key, pair.child_by_field_name("value"))
    return out


def _split_args(args) -> tuple:
    """(first positional argument or None, options dict)."""
    first = None
    for node in args:
        if node.type in ("pair", "hash"):
            continue
        if first is None:
            first = node
    return first, _options(args)


def _literal(node, interpolated: bool = False) -> str | None:
    """A string or symbol, but not a variable. `"#{x}/a"` only counts with interpolated."""
    if node is None or node.type not in ("string", "simple_symbol", "bare_symbol"):
        return None
    if not interpolated and any(c.type == "interpolation" for c in node.named_children):
        return None
    return _symbol_value(node)


def _name_list(node) -> list[str] | None:
    """`:show` / `[:show, :edit]` / `%i[show edit]` / `%w[show edit]` -> names, or None if absent."""
    if node is None:
        return None
    if node.type == "array":
        return [n for n in (_symbol_value(c) for c in node.named_children) if n]
    if node.type == "string_array":
        return [_text(c) for c in node.named_children]
    if node.type == "symbol_array":
        names = [_text(c).lstrip(":") for c in node.named_children if c.type in ("bare_symbol", "simple_symbol")]
        if names:
            return names
        return [n for n in (_symbol_value(c) for c in node.named_children) if n]
    value = _symbol_value(node)
    return [value] if value else None


def _superclass(node) -> str:
    sup = node.child_by_field_name("superclass")
    if sup is None:
        return ""
    if sup.named_children:
        return _text(sup.named_children[0])
    return _text(sup).lstrip("< ").strip()


def _comment_above(node) -> str:
    prev = node.prev_named_sibling
    if prev is None or prev.type != "comment":
        return ""
    for line in _text(prev).splitlines():
        line = line.strip().lstrip("#").strip()
        if line and not line.startswith(("frozen_string_literal", "encoding", "typed:")):
            return line
    return ""


# -- side effects -----------------------------------------------------------


class _Context:
    """What the enclosing class tells a call: whether it is a mailer (a bare
    `mail(...)` sends), a model (`where(...)` reads its own table), and whether
    it uses `has_secure_password` (its own `update(password: ...)` is a
    credential change)."""

    __slots__ = ("class_name", "is_model", "is_mailer", "secure_password")

    def __init__(self, class_name: str = "", is_model: bool = False, is_mailer: bool = False,
                 secure_password: bool = False):
        self.class_name = class_name
        self.is_model = is_model
        self.is_mailer = is_mailer
        self.secure_password = secure_password


def _literal_arg(call, index: int) -> str | None:
    args = _args(call)
    if len(args) <= index:
        return None
    node = args[index]
    value = _string_value(node)
    if value is not None:
        return value
    # `URI("https://x")` / `Addressable::URI.parse("https://x")`
    if node.type in _CALL_TYPES:
        for inner in _args(node):
            value = _string_value(inner)
            if value is not None:
                return value
    return None


def _sql_literal(call) -> str | None:
    """The query a raw SQL call runs, or None if it isn't known. An inner call gives its
    own text only if it is `Arel.sql("...")` or the like, not `build("SELECT 1")`."""
    args = _args(call)
    node = args[0] if args else None
    if node is not None and node.type == "pair":  # `exec_query(sql: "...")`
        node = next((a.child_by_field_name("value") for a in args if a.type == "pair" and _key_name(a.child_by_field_name("key")) == "sql"), None)
    value = _sql_value(node)
    if value is None and node is not None and node.type in _CALL_TYPES:
        name = _text(node.child_by_field_name("method"))
        if name in _SQL_WRAPPERS or name.startswith("sanitize_sql") or _text(node).startswith("String.new("):
            value = next((v for v in map(_sql_value, _args(node)) if v is not None), None)
    return value


def _option_literal(call, key: str) -> str | None:
    for node in _args(call):
        if node.type != "pair":
            continue
        if _key_name(node.child_by_field_name("key")) != key:
            continue
        return _symbol_value(node.child_by_field_name("value"))
    return None


def _has_password_key(call) -> bool:
    for node in _args(call):
        if node.type == "pair" and _key_name(node.child_by_field_name("key")) in {"password", "password_confirmation"}:
            return True
    return False


def classify_ruby_call(call, name: str, ctx: _Context) -> SideEffect | None:
    """(kind, op, detail) for one call, or None when it isn't a side effect."""
    if not name:
        return None
    segs = name.split(".")
    last = segs[-1].rstrip("!?")
    root = segs[0].split("::")[0]
    line = _line(call)

    def effect(kind: str, op: str, detail: str = "", verb: str | None = None) -> SideEffect:
        return SideEffect(kind=kind, op=op, call=name, line=line, detail=detail,
                          verb=verb if verb is not None else last)

    # Payments: Stripe::Charge.create, Braintree::Transaction.sale, ...
    if root in _PAYMENT_ROOTS:
        return effect("payment", "read" if last in _PAYMENT_READ else "write", root.lower())

    # Email: ActionMailer delivery, Mail.deliver, a mailer's own `mail(...)`.
    if last in _MAIL_DELIVER or root in _EMAIL_ROOTS:
        return effect("email", "write")
    if last == "mail" and ctx.is_mailer:
        return effect("email", "write")

    # Queues: ActiveJob/Sidekiq enqueue, Sidekiq::Client.push, Bunny publish.
    if last in _ENQUEUE_CALLS:
        return effect("queue", "write", segs[0] if len(segs) > 1 else "")
    if last == "push" and segs[0] == "Sidekiq::Client":
        return effect("queue", "write", "Sidekiq")
    if last == "publish" and root == "Bunny":
        return effect("queue", "write", "Bunny")

    # Auth: Devise sign-in/out, password changes, credential checks.
    if last in _AUTH_WRITE_CALLS:
        return effect("auth", "write")
    if last in _AUTH_READ_CALLS:
        return effect("auth", "read")
    if _has_password_key(call) and last in _PASSWORD_WRITE_CALLS:
        return effect("auth", "write")
    if ctx.secure_password and last in _PASSWORD_WRITE_CALLS and (len(segs) == 1 or segs[0] == "self"):
        return effect("auth", "write", ctx.class_name)

    # Outbound HTTP.
    if root in _HTTP_ROOTS:
        if last == "execute" and root == "RestClient":
            method = (_option_literal(call, "method") or "").lower()
            op = "read" if method in _HTTP_READ else ("write" if method in _HTTP_WRITE else "unknown")
            return effect("http_out", op, _option_literal(call, "url") or _literal_arg(call, 0) or "")
        op = "read" if last in _HTTP_READ else ("write" if last in _HTTP_WRITE else "unknown")
        return effect("http_out", op, _literal_arg(call, 0) or "")

    # Files: File/FileUtils/Dir, and ActiveStorage `attach`.
    if root == "File":
        if last in {"write", "delete", "unlink", "truncate", "rename"}:
            return effect("file", "write", _literal_arg(call, 0) or "")
        if last == "open":
            mode = _literal_arg(call, 1) or _option_literal(call, "mode") or ""
            if any(ch in mode for ch in "wa+"):
                return effect("file", "write", _literal_arg(call, 0) or "")
        return None
    if root in ("FileUtils", "Dir") and last in {
        "rm", "rm_rf", "rm_r", "remove", "remove_file", "mv", "cp", "mkdir", "mkdir_p", "touch",
        "rmdir", "delete", "chmod",
    }:
        return effect("file", "write", _literal_arg(call, 0) or "")
    if last == "attach" and segs[0] not in ("", "params"):
        return effect("file", "write", "attachment")

    # Raw SQL: connection.execute("DELETE ..."), Model.find_by_sql("SELECT ...").
    if last in _RAW_SQL_CALLS:
        sql = _sql_literal(call)
        parsed = sql_effect(sql) if sql else None
        if parsed and not (parsed[0] == "read" and _HIDDEN_STATEMENT_RE.search(sql)):
            return effect("db", parsed[0], parsed[1], verb=parsed[2])
        if parsed or last in {"execute", "exec_query", "exec_update", "exec_insert", "exec_delete"} or _literal_arg(call, 0):
            return effect("db", "unknown")
        return None

    # ActiveRecord: a model constant, `self`, an instance variable, or a
    # relation chain rooted at one of those.
    if last in _AR_READ or last in _AR_WRITE:
        op = "read" if last in _AR_READ else "write"
        if len(segs) == 1:
            # `where(...)` inside a model runs on `self`; elsewhere the receiver
            # is a variable whose type Ruby doesn't declare.
            return effect("db", op, ctx.class_name) if ctx.is_model else None
        head = segs[0]
        if head[:1].isupper() and head not in _NOT_MODELS:
            return effect("db", op, head)
        if head == "self":
            return effect("db", op, ctx.class_name) if ctx.is_model else effect("db", op)
        if head.startswith(("@", "@@", "$")):
            return effect("db", op)
        if head[:1].islower() and op == "write":
            # `order.update!` on a local: a write we can't name, but a write.
            return effect("db", op)
    return None


# -- filters (Devise-style before_action) -----------------------------------

_FILTER_CALLS = {"before_action", "prepend_before_action", "append_before_action",
                 "before_filter", "prepend_before_filter"}
_ANY_FILTER = "*"  # skipped by a name that can't be read
_SKIP_FILTERS = {"skip_before_action", "skip_before_filter", "skip_filter"}


def _filter_rules(stmts: list) -> tuple[list, list]:
    """(applied, skipped) filters declared on the class body, as
    (name, only names or None, except names or None).

    A login filter that may not run must not make an action look protected, so one with
    `if:`, `unless:` or options that can't be read is left out. A skip counts even inside
    an `if`, and for every action when it has a condition or can't be read."""
    applied: list[tuple[str, list[str] | None, list[str] | None]] = []
    skipped: list[tuple[str, list[str] | None, list[str] | None]] = []
    for call, conditional in _class_calls(stmts):
        method = _method_name(call)
        args = _args(call)
        if method == "skip_callback" and [_symbol_value(arg) for arg in args[:2]] == ["process_action", "before"]:
            # it doesn't know `only:`
            method, args = "skip_before_action", [arg for arg in args[2:] if arg.type not in ("pair", "hash")]
        if method not in _SKIP_FILTERS and method not in _FILTER_CALLS:
            continue
        if not args:
            continue
        # a block filter has no name to record
        names = [name for arg in args if arg.type not in ("pair", "hash") and (name := _symbol_value(arg))]
        opts = _options(args)
        only, except_ = _name_list(opts.get("only")), _name_list(opts.get("except"))
        # `*NAMES`, `**OPTIONS` or `:login, OPTIONS`; a class alone is a filter object
        unknown = [arg for arg in args if arg.type not in ("simple_symbol", "string", "pair", "hash", "comment")
                   and not (arg is args[0] and arg.type in ("constant", "scope_resolution"))]
        may_change = bool({"if", "unless"} & opts.keys() or unknown)
        if method in _SKIP_FILTERS:
            if any(arg.type != "hash_splat_argument" for arg in unknown):
                names.append(_ANY_FILTER)
            if may_change or only is not None and except_ is not None or not _is_readable(opts, "only"):
                only = except_ = None
            skipped += [(name, only, except_) for name in names]
            continue
        # As in Rails, a filter declared again replaces the first one.
        applied = [rule for rule in applied if rule[0] not in names]
        unreadable = not _is_readable(opts, "except") or not _is_readable(opts, "only")
        if not (conditional or may_change or unreadable):
            applied += [(name, only, except_) for name in names]
    return applied, skipped


def _class_calls(stmts: list, conditional: bool = False) -> Iterator[tuple]:
    """The calls in a class body, and whether each is inside an `if` or `case`."""
    for stmt in stmts:
        if stmt.type in _CALL_TYPES:
            yield stmt, conditional
        elif stmt.type in ("if_modifier", "unless_modifier"):
            yield from _class_calls([stmt.child_by_field_name("body")], True)
        else:
            for body in _conditional_bodies(stmt):
                yield from _class_calls(_statements(body), True)


def _is_readable(opts: dict, key: str) -> bool:
    """Whether `_name_list` sees all names of an option: not for a constant, `only:` without
    a value, or a list with a constant or `#{...}` in it."""
    if key not in opts:
        return True
    node = opts[key]
    if node is None or node.type not in ("nil", "simple_symbol", "string", "symbol_array", "string_array", "array"):
        return False
    if node.type == "array" and any(c.type not in ("simple_symbol", "string") for c in node.named_children):
        return False
    return not any(n.type == "interpolation" for n in _walk(node))


def _filter_applies(action: str, only: list[str] | None, except_: list[str] | None) -> bool:
    if only is not None and action not in only:
        return False
    if except_ is not None and action in except_:
        return False
    return True


def _filters_for(action: str, applied: list, skipped: list) -> list[str]:
    removed = {name for name, only, except_ in skipped if _filter_applies(action, only, except_)}
    out: list[str] = []
    for name, only, except_ in applied:
        if name in removed or _ANY_FILTER in removed or not _filter_applies(action, only, except_):
            continue
        if name not in out:
            out.append(name)
    return out


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _primary_class(scopes: list, rel: str) -> str:
    """The constant a file is named after: `login_controller.rb` -> LoginController.

    A controller file often declares helper classes too (error types, value
    objects), so the first class in the file is not a safe guess. Ruby has no
    imports, and this name is how another file's call finds this one."""
    stem = posixpath.basename(rel).split(".", 1)[0]
    classes = [path for kind, _, path in scopes if kind == "class"]
    for path in classes:
        if _snake(path.split("::")[-1]) == stem:
            return path
    return classes[0] if classes else ""


def _module_name(rel: str) -> str:
    for ext in (".rb", ".rake", ".ru"):
        if rel.endswith(ext):
            return rel[: -len(ext)]
    return rel


def _scopes(root) -> list[tuple[str, object, str]]:
    """(kind, node, constant path) for every class and module, outermost first."""
    out: list[tuple[str, object, str]] = []

    stack = [(root, "")]
    while stack:
        node, prefix = stack.pop()
        if node.type in ("method", "singleton_method"):
            continue  # a class defined inside a method body is not a constant we can follow
        if node.type in ("class", "module"):
            name = _text(node.child_by_field_name("name")).strip()
            prefix = f"{prefix}::{name}" if prefix and name else (prefix or name)
            out.append((node.type, node, prefix))
            node = node.child_by_field_name("body")
            if node is None:
                continue
        stack.extend((child, prefix) for child in reversed(node.named_children))
    return out


def _enclosing_class(node, scopes: list) -> str:
    """Innermost class/module constant path that contains `node`, or ""."""
    best = ""
    for _kind, scope, path in scopes:
        if scope.start_byte <= node.start_byte and node.end_byte <= scope.end_byte:
            if len(path) >= len(best):
                best = path
    return best


def _params(node) -> list[Param]:
    params_node = node.child_by_field_name("parameters")
    if params_node is None:
        return []
    out: list[Param] = []
    for p in params_node.named_children:
        t = p.type
        if t == "identifier":
            out.append(Param(name=_text(p)))
        elif t in ("optional_parameter", "keyword_parameter"):
            name = _text(p.child_by_field_name("name")) or _text(p).split("=", 1)[0].strip().rstrip(":")
            has_default = p.child_by_field_name("value") is not None
            out.append(Param(name=name, required=(t == "keyword_parameter" and not has_default)))
        elif t in ("splat_parameter", "hash_splat_parameter", "block_parameter"):
            name = _text(p.child_by_field_name("name"))
            out.append(Param(name=f"*{name}" if name else "*", required=False))
        elif t == "destructured_parameter":
            out.append(Param(name=_text(p)))
    return out


class _BodyScanner:
    """Calls, side effects and `params[...]` reads for one method body.
    Nested `def`/`class` bodies are their own functions and are skipped;
    blocks run inline, so their statements belong to this body."""

    def __init__(self, ctx: _Context):
        self.ctx = ctx
        self.calls: set[str] = set()
        self.call_sites: dict[str, int] = {}
        self.effects: list[SideEffect] = []
        self.params: dict[str, Param] = {}
        self._covered: set[tuple[int, int]] = set()

    def scan(self, node) -> None:
        stack = [node]
        while stack:
            n = stack.pop()
            if n is not node and n.type in _SCOPE_TYPES:
                continue
            if n.type in _CALL_TYPES:
                self._call(n)
            elif n.type == "element_reference":
                self._params_index(n)
            stack.extend(reversed(n.named_children))

    def _call(self, n) -> None:
        name = _call_name(n)
        if not name:
            return
        qualified = self._qualify(name)
        self.calls.add(qualified)
        self.call_sites.setdefault(qualified, _line(n))
        key = (n.start_byte, n.end_byte)
        if key not in self._covered:
            effect = classify_ruby_call(n, name, self.ctx)
            if effect is not None:
                self.effects.append(effect)
                self._cover_receiver(n)
        self._strong_params(n)

    def _cover_receiver(self, call) -> None:
        """`Order.where(x).delete_all` is one write, not a read plus a write:
        the calls its receiver is built from are part of the same chain."""
        node = call.child_by_field_name("receiver")
        while node is not None:
            if node.type not in _CALL_TYPES:
                break
            self._covered.add((node.start_byte, node.end_byte))
            node = node.child_by_field_name("receiver")

    def _qualify(self, name: str) -> str:
        """A bare call runs on `self`, so it is recorded under the enclosing
        class: `set_order` inside `OrdersController#show` becomes
        `OrdersController.set_order` and resolves to that method."""
        if "." in name or not self.ctx.class_name:
            return name
        if not (name[:1].islower() or name[:1] == "_"):
            return name
        return f"{self.ctx.class_name}.{name}"

    def _params_index(self, n) -> None:
        obj = n.child_by_field_name("object")
        if obj is None or _text(obj) != "params":
            return
        key = next((c for c in n.named_children
                    if c.start_byte != obj.start_byte or c.end_byte != obj.end_byte), None)
        name = _symbol_value(key)
        if name:
            self.params.setdefault(name, Param(name=name, required=False))

    def _strong_params(self, n) -> None:
        """`params.require(:order).permit(:name)` -> `order`, `name`."""
        method = _method_name(n)
        recv = n.child_by_field_name("receiver")
        if method == "require" and recv is not None and _text(recv) == "params":
            args = _args(n)
            name = _symbol_value(args[0]) if args else None
            if name:
                self.params.setdefault(name, Param(name=name))
            return
        if method != "permit" or recv is None:
            return
        if recv.type in _CALL_TYPES and _method_name(recv) in {"require", "fetch"} \
                and _text(recv.child_by_field_name("receiver")) == "params":
            args = _args(recv)
            name = _symbol_value(args[0]) if args else None
            if name:
                self.params.setdefault(name, Param(name=name, required=_method_name(recv) == "require"))
        elif _text(recv) != "params":
            return
        for arg in _args(n):
            key = _symbol_value(arg)
            if key:
                self.params.setdefault(key, Param(name=key, required=False, location="body"))


@dataclass(frozen=True)
class _Resource:
    """The `resources :posts, param: :slug` that a route is declared in."""

    path: str
    param: str
    name: str
    singular: bool

    @property
    def nested_param(self) -> str:
        return f"{_singular(self.name)}_{self.param}"


@dataclass(frozen=True)
class _RouteScope:
    """What the blocks around a route add to it, as in Rails' own mapper. The path of
    `resource` isn't part of `path` yet: it depends on how the route uses the resource."""

    path: str = ""
    module: str = ""
    controller: str | None = None
    action: str | None = None
    to: str | None = None  # "" for a `redirect(...)` or a Rack app
    via: tuple[str, ...] | None = None
    resource: _Resource | None = None
    # Inside `member`, `collection` or `new`, where `get :show` adds nothing to the path.
    in_method_block: bool = False
    depth: int = 0
    path_names: dict[str, str] = field(default_factory=dict)
    only: tuple[str, ...] | None = None  # for `resources` that don't say it themselves
    except_: tuple[str, ...] = ()
    # Shared by all scopes of a route table: `resources :a, :b do` walks its block twice,
    # so a few nested ones would take far too long.
    budget: Iterator[int] = field(default_factory=lambda: iter(range(_MAX_ROUTE_BLOCKS)))

    def _in_resource(self, param: str | None) -> _RouteScope:
        if self.resource is None:
            return self
        path = _join_path(self.path, self.resource.path)
        if param and not self.resource.singular:
            path = _join_path(path, f":{param}")
        return replace(self, path=path, resource=None, in_method_block=False)

    def collection(self) -> _RouteScope:
        return replace(self._in_resource(None), in_method_block=True)

    def member(self) -> _RouteScope:
        return replace(self._in_resource(self.resource and self.resource.param), in_method_block=True)

    def nested(self) -> _RouteScope:
        return self._in_resource(self.resource and self.resource.nested_param)

    def with_path_names(self, opts: dict) -> _RouteScope:
        names = opts.get("path_names")
        if names is None or names.type != "hash":
            return self
        paths = self.path_names.copy()
        for pair in names.named_children:
            # Rails looks for a symbol: `new: "neu"` counts, `"new" => "neu"` doesn't
            if pair.type != "pair" or _text(pair).startswith(("'", '"')) and any(c.type == "=>" for c in pair.children):
                continue
            path = _literal(pair.child_by_field_name("value"))
            if path is not None:
                paths[_key_name(pair.child_by_field_name("key"))] = path
        return replace(self, path_names=paths)

    def new(self) -> _RouteScope:
        scope = self.collection()
        return replace(scope, path=_join_path(scope.path, scope.path_names.get("new", "new")))

    def action_path(self, action: str) -> str:
        """The path that `get :preview` adds."""
        if self.in_method_block and action in _CANONICAL_ACTIONS:
            return ""
        return self.path_names.get(action, action)

    def handler(self, target: str) -> str:
        """`orders#index` -> `Admin::OrdersController.index`; `/orders#index` ignores the module."""
        controller, _, action = target.partition("#")
        module = "" if controller.startswith("/") else self.module
        return f"{_controller_constant(_join_segment(module, controller))}.{action}"

    def handler_of(self, path: str, to: str | None, controller: str | None, action: str | None) -> str | None:
        """The action of a route, found in the order Rails uses: its own `to:`, that of the
        blocks around it, and their `controller:` and `action:`. A route that names none of
        these says it with its path: `get "orders/list"` is `orders#list`, and `get :recent`
        belongs to the controller around it, or is `settings#recent` in `namespace :settings`."""
        if to is None:
            to = self.to
        if to is None and self.controller and self.action:
            to = f"{self.controller}#{self.action}"
        if to is not None and (not to or "#" in to):
            return self.handler(to) if to else None
        path = _FORMAT_SUFFIX_RE.sub("", path).strip("/")
        before, _, last = path.rpartition("/")
        if not to and not action and re.fullmatch(r"[\w-]+(/[\w-]+)+", path):
            return self.handler(f"{before}#{last}".replace("-", "_"))
        action = to or action or self.action or last.replace("-", "_")
        controller = controller or self.controller
        if not re.fullmatch(r"\w+", action) or not (controller or self.module):
            return None
        return self.handler(f"{controller or ''}#{action}")


def _action_filter(opts: dict) -> dict:
    """The `only:` or `except:` of a call. One of them replaces what the scope around it says."""
    only, except_ = _name_list(opts.get("only")), _name_list(opts.get("except"))
    if only is None and except_ is None:
        return {}
    return {"only": None if only is None else tuple(only), "except_": tuple(except_ or ())}


def _scoped_action_filter(opts: dict) -> dict:
    """The same for `scope` and `namespace`, where Rails only knows symbols: `except: ["show"]`
    does nothing and `only: ["show"]` leaves no action. A constant isn't followed."""
    known = {}
    for key in ("only", "except"):
        node = opts.get(key)
        if node is not None and node.type == "nil":
            known[key] = None  # lifts what the scope around it says
            continue
        if node is None or node.type not in ("simple_symbol", "string", "array", "symbol_array", "string_array"):
            continue
        items = node.named_children if node.type in ("array", "symbol_array") else [node]
        known[key] = tuple(name for c in items if c.type in ("simple_symbol", "bare_symbol") and (name := _symbol_value(c)))
    return {"only": known.get("only"), "except_": known.get("except") or ()} if known else {}


def _set_by(opts: dict, key: str, around, unknown=None):
    """An option of a scope: its own value, None for `nil`, or else that of the scope around it."""
    if key not in opts:
        return around
    if opts[key] is not None and opts[key].type == "nil":
        return None
    return _symbol_value(opts[key]) or unknown


def _inner_scope(call, scope: _RouteScope) -> _RouteScope | None:
    """The scope inside a block of the route table, or None for a block that holds no routes."""
    name = _method_name(call)
    first, opts = _split_args(_args(call))
    if name in _TRANSPARENT_ROUTE_BLOCKS:
        return scope
    if name in ("member", "collection", "nested", "new"):
        return getattr(scope, name)()
    if name == "controller":
        return replace(scope, controller=_symbol_value(first))
    if name not in ("namespace", "scope"):
        return None
    names = [part for arg in _args(call) if arg.type not in ("pair", "hash") for part in _name_list(arg) or [""]]
    module = _symbol_value(opts.get("module"))
    path = opts.get("path")
    literal = "" if path is not None and path.type == "nil" else _literal(path, interpolated=True)
    if name == "namespace":
        scope = scope.nested()
        segment = (names[0] if names else "") if literal is None else literal
        if module is None and (opts.get("module") is None or opts["module"].type != "nil"):
            module = names[0] if names else ""
    else:  # `scope :api, :v1`
        segment = "/".join(filter(None, names)) if names else literal or ""
    scope = scope.with_path_names(opts)
    via = _name_list(opts.get("via"))
    return replace(scope, path=_join_path(scope.path, segment), module=_join_segment(scope.module, module or ""),
                   controller=_set_by(opts, "controller", scope.controller),
                   action=_set_by(opts, "action", scope.action), to=_set_by(opts, "to", scope.to, unknown=""),
                   via=scope.via if "via" not in opts else tuple(via) if via else None,
                   **_scoped_action_filter(opts))


def _route_names(args: list) -> list[str]:
    """The names or paths a route call starts with. A variable is left out."""
    return [name for arg in args if arg.type in ("string", "simple_symbol") and (name := _symbol_value(arg)) is not None]


def _rocket(call) -> tuple[str | None, str | None]:
    """`get "about" => "pages#about"` or `get "about" => :about` -> its path, and its target or action."""
    for arg in _args(call):
        for pair in arg.named_children if arg.type == "hash" else [arg]:
            if pair.type != "pair":
                continue
            key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
            target = _string_value(value)
            if target and "#" in target and _key_name(key) != "to":
                return _key_name(key), target
            if value is not None and value.type == "simple_symbol" and key.type == "string":
                return _key_name(key), _symbol_value(value)
    return None, None


def _verbs(via: list[str] | tuple[str, ...] | None) -> list[str]:
    return ["ANY"] if not via or "all" in via else [verb.upper() for verb in via]


class RubyAnalyzer:
    languages = ("ruby",)

    def __init__(self) -> None:
        if tree_sitter is None:
            raise RuntimeError("tree-sitter is not installed")
        self._parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_ruby.language()))
        self._pending: list[Function] = []

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        rel = source.rel
        module = Module(path=rel, language="ruby", name=_module_name(rel),
                        lines=text.count("\n") + (0 if text.endswith("\n") or not text else 1))
        result = FileResult(module=module)
        tree = self._parser.parse(text.encode("utf-8", errors="replace"))
        root = tree.root_node
        if root.has_error:
            # tree-sitter recovers from errors; keep going but say so.
            module.parse_error = "syntax errors (partial parse)"

        scopes = _scopes(root)
        exports: dict[str, str] = {}
        module.name = (_primary_class(scopes, rel)
                       or next((path for _, _, path in scopes), "")
                       or _module_name(rel))
        for kind, node, path in scopes:
            self._class(module, node, kind, path, rel, exports)
        module.exports = dict(sorted(exports.items()))
        module.functions.sort(key=lambda f: (f.line, f.qualname))

        self._pending = []
        result.entry_points.extend(self._rails_routes(root, rel))
        result.entry_points.extend(self._sinatra_routes(root, rel, scopes))
        result.entry_points.extend(self._job_entry_points(rel, scopes))
        result.entry_points.extend(self._rake_tasks(root, rel))
        result.entry_points.extend(self._whenever_schedules(root, rel))
        # Block bodies (Sinatra routes, Rake tasks) are functions too: the
        # pipeline reaches an entry point through its handler's function.
        module.functions.extend(self._pending)
        module.functions.sort(key=lambda f: (f.line, f.qualname))
        self._pending = []

        result.frameworks |= self._frameworks(root, rel, scopes, result.entry_points)
        return result

    def _class(self, module: Module, node, kind: str, path: str, rel: str, exports: dict[str, str]) -> None:
        body = node.child_by_field_name("body")
        stmts = list(body.named_children) if body is not None else []
        superclass = _superclass(node) if kind == "class" else ""
        class_calls = [s for s in stmts if s.type in _CALL_TYPES]
        bare = [_text(s) for s in stmts if s.type == "identifier"]
        ctx = _Context(
            path,
            is_model=superclass in {"ApplicationRecord", "ActiveRecord::Base"} or rel.startswith("app/models/"),
            is_mailer=superclass.endswith("Mailer") or superclass in {"ActionMailer::Base", "ActionMailer::MailDeliveryJob"},
            secure_password="has_secure_password" in bare
            or any(_method_name(c) == "has_secure_password" for c in class_calls),
        )
        applied, skipped = _filter_rules(stmts)
        methods: list[str] = []
        for stmt in stmts:
            if stmt.type not in ("method", "singleton_method"):
                continue
            name = _text(stmt.child_by_field_name("name"))
            if not name:
                continue
            qualname = f"{path}.{name}"
            module.functions.append(self._function(qualname, stmt, ctx, _filters_for(name, applied, skipped)))
            methods.append(name)
            if path == module.name:
                exports.setdefault(name, qualname)
        if kind == "class" and path:
            module.classes.append(Class(name=path, line=_line(node), bases=[superclass] if superclass else [],
                                        methods=methods, docstring=_comment_above(node)))

    def _function(self, qualname: str, node, ctx: _Context, filters: list[str]) -> Function:
        params = _params(node)
        scanner = _BodyScanner(ctx)
        body = node.child_by_field_name("body")
        if body is not None:
            scanner.scan(body)
        signature = {p.name for p in params}
        extra = [p for name, p in sorted(scanner.params.items()) if name not in signature]
        return Function(
            qualname=qualname,
            line=_line(node),
            end_line=node.end_point[0] + 1,
            params=params + extra,
            decorators=list(filters),
            calls=sorted(scanner.calls),
            side_effects=sorted(scanner.effects, key=lambda e: (e.line, e.kind, e.call)),
            docstring=_comment_above(node),
            call_sites=dict(sorted(scanner.call_sites.items())),
        )

    # -- frameworks ---------------------------------------------------------

    def _frameworks(self, root, rel: str, scopes: list, entry_points: list[EntryPoint]) -> set[str]:
        found = {ep.framework for ep in entry_points}
        for node in _walk(root):
            if node.type not in _CALL_TYPES or _method_name(node) != "require":
                continue
            args = _args(node)
            spec = _string_value(args[0]) if args else None
            if spec in {"sinatra", "rails", "sidekiq", "activejob"}:
                found.add(spec)
        if "rails" not in found and rel.startswith(("app/controllers/", "app/models/", "app/jobs/")):
            for kind, node, _ in scopes:
                if kind == "class" and _superclass(node) in {
                    "ApplicationController", "ActionController::Base", "ApplicationRecord", "ActiveRecord::Base",
                }:
                    found.add("rails")
        return found & {"rails", "sinatra", "sidekiq", "activejob"}

    # -- Sinatra, jobs, Rake, whenever --------------------------------------

    def _sinatra_routes(self, root, rel: str, scopes: list) -> list[EntryPoint]:
        """`get "/x" do ... end` at the top level or inside a Sinatra class.

        Three things have to hold, because a route verb with a block is also
        what an HTTP client call looks like (`connection.post("/x") do ...`):
        the call has no receiver, it sits outside any `def`, and it is at the
        file's top level or in a class of a Sinatra app. The block body becomes
        the handler function."""
        sinatra_classes = {
            path for kind, node, path in scopes
            if kind == "class" and _superclass(node) in {"Sinatra::Base", "Sinatra::Application"}
        }
        sinatra_file = bool(sinatra_classes) or any(
            node.type in _CALL_TYPES and _method_name(node) == "require"
            and _string_value(_args(node)[0] if _args(node) else None) == "sinatra"
            for node in _walk_outside_methods(root)
        )
        filters = self._sinatra_filters(root, scopes)
        eps: list[EntryPoint] = []
        for node in _walk_outside_methods(root):
            if node.type not in _CALL_TYPES or _method_name(node) not in _ROUTE_VERBS:
                continue
            if node.child_by_field_name("receiver") is not None:
                continue  # `connection.post("/x") do ... end` is an HTTP client call
            owner = _enclosing_class(node, scopes)
            if owner and owner not in sinatra_classes and not sinatra_file:
                continue  # a verb call in some other class is not a Sinatra route
            block = node.child_by_field_name("block")
            args = _args(node)
            if block is None or not args:
                continue
            raw_path = _string_value(args[0])
            if raw_path is None:
                continue  # a regexp or a named pattern: no static path to report
            method = _method_name(node).upper()
            path = _braced(raw_path)
            qualname = f"<{method} {path}>"
            self._inline_function(qualname, block, _Context(owner), node)
            eps.append(EntryPoint(kind="http_route", framework="sinatra",
                                  handler=f"{rel}::{qualname}", file=rel, line=_line(node),
                                  name=f"{method} {path}", method=method, path=path,
                                  middleware=list(filters.get(owner, []))))
        return eps

    def _sinatra_filters(self, root, scopes: list) -> dict[str, list[str]]:
        """Auth-looking calls each `before do ... end` filter runs, keyed by the
        class that declares it ("" for the file's top level). The pipeline reads
        those names as the route's middleware."""
        found: dict[str, list[str]] = {}
        for node in _walk_outside_methods(root):
            if node.type not in _CALL_TYPES or _method_name(node) not in {"before", "before_filter"}:
                continue
            if node.child_by_field_name("receiver") is not None:
                continue
            block = node.child_by_field_name("block")
            if block is None:
                continue
            owner = _enclosing_class(node, scopes)
            for inner in _walk(block):
                if inner.type not in _CALL_TYPES:
                    continue
                name = _call_name(inner).split(".")[-1].rstrip("!?")
                if name and re.search(r"(auth|login|signin|permission|require_?user|verify|admin)", name, re.I) \
                        and not re.search(r"(not_?required|exempt|public|anonymous)", name, re.I):
                    names = found.setdefault(owner, [])
                    if name not in names:
                        names.append(name)
        return found

    def _job_entry_points(self, rel: str, scopes: list) -> list[EntryPoint]:
        eps: list[EntryPoint] = []
        for kind, node, path in scopes:
            if kind != "class":
                continue
            body = node.child_by_field_name("body")
            stmts = list(body.named_children) if body is not None else []
            includes = {
                _text(arg) for stmt in stmts if stmt.type in _CALL_TYPES and _method_name(stmt) == "include"
                for arg in _args(stmt)
            }
            superclass = _superclass(node)
            sidekiq = bool(includes & {"Sidekiq::Job", "Sidekiq::Worker"})
            active_job = superclass in {"ApplicationJob", "ActiveJob::Base"}
            if not (sidekiq or active_job):
                continue
            for stmt in stmts:
                if stmt.type != "method" or _text(stmt.child_by_field_name("name")) != "perform":
                    continue
                eps.append(EntryPoint(kind="message_handler",
                                      framework="sidekiq" if sidekiq else "activejob",
                                      handler=f"{rel}::{path}.perform", file=rel, line=_line(stmt),
                                      name=f"job {path}"))
                break
        return eps

    def _rake_tasks(self, root, rel: str) -> list[EntryPoint]:
        """`task :name do ... end`, including the tasks inside `namespace :x`."""
        if not (rel.endswith(".rake") or posixpath.basename(rel) == "Rakefile"):
            return []
        eps: list[EntryPoint] = []

        def visit(block, namespace: str) -> None:
            for stmt in _statements(block):
                if stmt.type not in _CALL_TYPES:
                    continue
                name = _method_name(stmt)
                inner_block = stmt.child_by_field_name("block")
                if inner_block is None:
                    continue
                args = _args(stmt)
                first, _ = _split_args(args)
                label = _symbol_value(first)
                if label is None:
                    # `task :cleanup => :environment do`
                    for arg in args:
                        if arg.type == "pair" and arg.child_by_field_name("key") is not None:
                            label = _symbol_value(arg.child_by_field_name("key"))
                            break
                if name == "namespace" and label:
                    visit(inner_block, f"{namespace}{label}:")
                elif name == "task" and label:
                    task = f"{namespace}{label}"
                    qualname = f"task {task}"
                    self._inline_function(qualname, inner_block, _Context(), stmt)
                    eps.append(EntryPoint(kind="cli_command", framework="rake",
                                          handler=f"{rel}::{qualname}", file=rel, line=_line(stmt),
                                          name=f"rake {task}"))

        visit(root, "")
        return eps

    def _whenever_schedules(self, root, rel: str) -> list[EntryPoint]:
        """`every 1.day do runner "Order.prune" end` from `whenever`'s schedule."""
        eps: list[EntryPoint] = []
        for node in _walk(root):
            if node.type not in _CALL_TYPES or _method_name(node) != "every":
                continue
            block = node.child_by_field_name("block")
            if block is None:
                continue
            args = _args(node)
            spec = _text(args[0]).strip() if args else ""
            for stmt in _walk(block):
                if stmt.type not in _CALL_TYPES or _method_name(stmt) != "runner":
                    continue
                target_args = _args(stmt)
                target = _string_value(target_args[0]) if target_args else None
                if not target or "." not in target:
                    continue
                eps.append(EntryPoint(kind="scheduled_job", framework="whenever", handler=target,
                                      file=rel, line=_line(stmt),
                                      name=f"job {target}" + (f" ({spec})" if spec else "")))
        return eps

    def _inline_function(self, qualname: str, block, ctx: _Context, declaration) -> Function:
        """A block body (Sinatra route, Rake task) as a function of its own."""
        scanner = _BodyScanner(ctx)
        body = block.child_by_field_name("body")
        if body is not None:
            scanner.scan(body)
        # The function is attached by the caller through module.functions.
        fn = Function(
            qualname=qualname,
            line=_line(declaration),
            end_line=declaration.end_point[0] + 1,
            params=[param for _, param in sorted(scanner.params.items())],
            calls=sorted(scanner.calls),
            side_effects=sorted(scanner.effects, key=lambda e: (e.line, e.kind, e.call)),
            docstring=_comment_above(declaration),
            call_sites=dict(sorted(scanner.call_sites.items())),
        )
        self._pending.append(fn)
        return fn


    # -- Rails routes -------------------------------------------------------

    def _rails_routes(self, root, rel: str) -> list[EntryPoint]:
        eps: list[EntryPoint] = []
        for node in _walk(root):
            if node.type not in _CALL_TYPES or _method_name(node) != "draw":
                continue
            if not _text(node.child_by_field_name("receiver")).endswith("routes"):
                continue
            block = node.child_by_field_name("block")
            if block is None:
                continue
            self._routes(_statements(block), _RouteScope(), rel, eps)
        return eps

    def _routes(self, statements: list, scope: _RouteScope, rel: str, eps: list[EntryPoint]) -> None:
        if scope.depth >= _MAX_ROUTE_DEPTH or next(scope.budget, None) is None:
            return
        scope = replace(scope, depth=scope.depth + 1)
        for stmt in statements:
            if stmt.type not in _CALL_TYPES:
                if stmt.type in ("if_modifier", "unless_modifier"):
                    self._routes([stmt.child_by_field_name("body")], scope, rel, eps)
                for body in _conditional_bodies(stmt):
                    self._routes(_statements(body), scope, rel, eps)
                continue
            name = _method_name(stmt)
            if name in ("resources", "resource"):
                self._resources(stmt, scope.nested(), rel, eps)
            elif name in _ROUTE_VERBS or name == "match":
                self._verb_routes(stmt, scope, rel, eps)
            elif name == "root":
                first, opts = _split_args(_args(stmt))
                target = _string_value(first) or _string_value(opts.get("to")) or _rocket(stmt)[1]
                handler = scope.handler(target) if target and "#" in target else None
                if first is None and "to" not in opts and not target:
                    handler = scope.handler_of("", None, _symbol_value(opts.get("controller")),
                                               _symbol_value(opts.get("action")))
                for verb in _verbs(_name_list(opts.get("via"))) if "via" in opts else ["GET"]:
                    if handler:
                        self._emit(eps, rel, stmt, verb, scope.collection().path, handler)
            elif (block := stmt.child_by_field_name("block")) is not None and (inner := _inner_scope(stmt, scope)):
                self._routes(_statements(block), inner, rel, eps)

    def _verb_routes(self, call, scope: _RouteScope, rel: str, eps: list[EntryPoint]) -> None:
        """`post :upvote`, `post "hide", to: "hidden#create"`, `get "/health" => "health#check"`."""
        name = _method_name(call)
        args = _args(call)
        opts = _options(args)
        target_node = opts.get("to")
        target = _symbol_value(target_node)
        action = _symbol_value(opts.get("action"))
        paths = _route_names(args)
        symbols = {_symbol_value(arg) for arg in args if arg.type == "simple_symbol"}
        if not paths:
            path, target = _rocket(call)
            if path is None or not target:
                return
            paths = [path]
            if "#" not in target:
                target, action = None, target
        elif target_node is not None and target_node.type not in ("string", "simple_symbol"):
            return  # `to: redirect(...)` and other Rack endpoints have no action
        on = _symbol_value(opts.get("on"))
        if on in ("collection", "new"):
            scope = scope.collection() if on == "collection" else scope.new()
        elif on == "member" or scope.resource and scope.resource.singular:
            scope = scope.member()
        else:
            scope = scope.nested()
        controller = _symbol_value(opts.get("controller"))
        verbs = [name.upper()]
        if name == "match":
            verbs = _verbs(_name_list(opts["via"]) if "via" in opts else scope.via)
        for path in paths:
            handler = scope.handler_of(path, target, controller, action)
            if path in symbols:  # `get :preview, path: "preview-image"`
                own_path = _literal(opts.get("path"), interpolated=True)
                path = scope.action_path(path) if own_path is None else own_path
            if handler:
                for verb in verbs:
                    self._emit(eps, rel, call, verb, _join_path(scope.path, path), handler)

    @staticmethod
    def _emit(eps: list[EntryPoint], rel: str, node, method: str, path: str, handler: str) -> None:
        path = _braced(path)
        eps.append(EntryPoint(kind="http_route", framework="rails", handler=handler, file=rel, line=_line(node),
                              name=f"{method} {path}", method=method, path=path))

    def _resources(self, stmt, scope: _RouteScope, rel: str, eps: list[EntryPoint]) -> None:
        args = _args(stmt)
        opts = _options(args)
        singular = _method_name(stmt) == "resource"
        scope = scope.with_path_names(opts)
        chosen = replace(scope, **_action_filter(opts))
        actions = _SINGULAR_RESOURCE_ACTIONS if singular else _RESOURCE_ACTIONS
        param = _symbol_value(opts.get("param")) or "id"
        if module := _symbol_value(opts.get("module")):
            scope = replace(scope, module=_join_segment(scope.module, module))
        for name in _route_names(args):
            path = _symbol_value(opts.get("path"))
            resource = _Resource(path=name if path is None else path, param=param, singular=singular,
                                 name=_symbol_value(opts.get("as")) or name)
            controller = _symbol_value(opts.get("controller")) or (_plural(name) if singular else name)
            inside = replace(scope, controller=controller, resource=resource, in_method_block=False)
            collection = inside.collection().path
            for action in _RESOURCE_ACTION_ORDER:
                if action not in actions or action in chosen.except_ or chosen.only is not None and action not in chosen.only:
                    continue
                handler = inside.handler_of(action, None, None, inside.action or action)
                for verb, suffix in actions[action] if handler else ():
                    path = _join_path(collection, suffix.replace("{id}", f":{param}"))
                    if action in ("new", "edit") and action in inside.path_names:
                        path = _join_path(path.rpartition("/")[0], inside.path_names[action])
                    self._emit(eps, rel, stmt, verb, path, handler)
            self._routes(_statements(stmt.child_by_field_name("block")), inside, rel, eps)


# -- path and constant helpers ----------------------------------------------


def _camel_word(word: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[_\-]", word) if part)


def _controller_constant(controller: str) -> str:
    """`admin/order_reports` -> `Admin::OrderReportsController`."""
    segments = [_camel_word(seg) for seg in controller.split("/") if seg]
    if not segments:
        return "ApplicationController"
    return "::".join(segments) + "Controller"


def _join_segment(prefix: str, segment: str) -> str:
    head = (prefix or "").strip("/")
    tail = (segment or "").strip("/")
    if not tail:
        return head
    return f"{head}/{tail}" if head else tail


def _join_path(prefix: str, segment: str) -> str:
    head = (prefix or "").rstrip("/")
    tail = (segment or "").strip("/")
    joined = f"{head}/{tail}" if tail else head
    return joined or "/"


def _braced(path: str) -> str:
    """Rails `:id` segments become `{id}` so the pipeline marks them as path
    params, and the optional `(.:format)` suffix is dropped: it is on nearly
    every route and says nothing about which path the route serves."""
    cleaned = _TRAILING_SLASH_OPTIONAL_RE.sub("", _FORMAT_SUFFIX_RE.sub("", path))
    return _PATH_PARAM_RE.sub(r"{\1}", cleaned) or "/"


def _plural(name: str) -> str:
    """The controller name Rails gives a singular `resource :profile`."""
    return _inflect(name, _PLURAL_RULES)


def _singular(name: str) -> str:
    """The parameter name Rails gives a nested resource (`posts` -> `post_id`)."""
    return _inflect(name, _SINGULAR_RULES)


def _inflect(name: str, rules: list[tuple[re.Pattern[str], str]]) -> str:
    if _UNCOUNTABLE_RE.search(name):
        return name
    for pattern, replacement in rules:
        if pattern.search(name):
            return pattern.sub(replacement, name, count=1)
    return name
