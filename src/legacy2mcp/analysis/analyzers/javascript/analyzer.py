"""
JavaScript / TypeScript analyzer for `legacy2mcp analyze`, built on
tree-sitter. Nothing from the scanned repo is executed or installed.

Per file it extracts imports (ES modules and CommonJS `require`), exports,
top-level functions (declarations, arrow/function expressions assigned to a
name, class methods), each function's calls and side effects (db, outbound
HTTP, email, payment, queue, file, auth), and entry points:

- Express: `app.get(...)`, `router.post(...)`, `router.route("/x").get(...)`,
  with `app.use("/prefix", router)` recorded as a mount.
- Fastify: `fastify.get(...)` on an instance made by `fastify()` / `Fastify()`,
  `fastify.route({ method, url, handler })`, with
  `fastify.register(plugin, { prefix })` recorded as a mount.
- Next.js API routes: `pages/api/**` default-export handlers and
  `app/**/route.(js|ts)` exported `GET`/`POST`/... functions.
- Next.js server actions: one `POST` entry point per exported async function
  in a module whose leading directive prologue contains `"use server"`.
- node-cron / node-schedule jobs, BullMQ workers, amqplib consumers,
  kafkajs consumers and commander CLI commands.

Local import specifiers ("./services/pay") are resolved to repo-relative
module names without extension ("src/services/pay"); package imports stay as
written ("stripe"). Linking those names to functions in other files happens
later, in `graph/resolve.py`.
"""

from __future__ import annotations

import posixpath
import re

from legacy2mcp.analysis.analyzers.base import (
    FileResult,
    Mount,
    NestJSGlobalPrefix,
)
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
    import tree_sitter_javascript
    import tree_sitter_typescript
except ImportError:  # pragma: no cover - exercised only without the extra installed
    tree_sitter = None

HTTP_METHODS = ("get", "post", "put", "patch", "delete")
_ROUTER_METHODS = (*HTTP_METHODS, "all", "options", "head")
_JS_EXTS = (".tsx", ".ts", ".jsx", ".mjs", ".cjs", ".js")
_ROUTER_NAME_RE = re.compile(r"^(app|server|router|api|routes?|\w+Router)$")
# Koa apps and routers are constructed with `new`, so their receivers resolve
# from the imported constructor name rather than a `_ROUTER_NAME_RE` match.
_KOA_APP_CTORS = {"koa"}
_KOA_ROUTER_CTORS = {"@koa/router", "koa-router"}
_EXPRESS_PATH_PARAM_RE = re.compile(r":(\w+)\??")
_NEXT_SEGMENT_RE = re.compile(r"^\[(?:\.\.\.)?(\w+)\]$|^\[\[\.\.\.(\w+)\]\]$")
_REQ_NAMES = {"req", "request"}
_FUNCTION_TYPES = {"arrow_function", "function_expression", "function", "generator_function"}

_HTTP_PACKAGES = ("axios", "node-fetch", "got", "superagent", "ky", "undici", "http", "https", "cross-fetch")
_HTTP_READ = {"get", "head", "options"}
_HTTP_CLIENT_FACTORIES = {
    "axios.create",
    "got.extend",
    "ky.create",
    "ky.extend",
    "superagent.agent",
    "undici.Agent",
    "undici.Client",
    "undici.Pool",
    "undici.Dispatcher",
}
_HTTP_NON_CLIENT_FACTORIES = {"http.Agent", "https.Agent"}
_HTTP_BASE_URL_KEYS = ("baseURL", "prefixUrl")
_ABSOLUTE_URL_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://|//)")
_PAYMENT_PACKAGES = (
    "stripe",
    "braintree",
    "@paypal/",
    "paypal-rest-sdk",
    "square",
    "razorpay",
    "@adyen/",
    "@mollie/api-client",
    "@paddle/",
    "@lemonsqueezy/",
)
_PAYMENT_READ = {"retrieve", "list", "search", "get", "find"}
_EMAIL_PACKAGES = ("nodemailer", "@sendgrid/mail", "resend", "postmark", "mailgun", "mailgun.js", "@aws-sdk/client-ses", "sendmail")
_EMAIL_CALLS = {"sendMail", "sendEmail", "sendmail", "sendTemplate", "sendTransacEmail"}
_QUEUE_CALLS = {"sendToQueue", "sendMessage", "publishMessage", "enqueue"}
_PRISMA_READ = {"findMany", "findUnique", "findUniqueOrThrow", "findFirst", "findFirstOrThrow", "count", "aggregate", "groupBy"}
_PRISMA_WRITE = {
    "create", "createMany", "createManyAndReturn", "update", "updateMany", "updateManyAndReturn",
    "upsert", "delete", "deleteMany",
}
# Names a Prisma client goes by besides `prisma`: ctx.db.order.create(), tx.order.delete()
_PRISMA_HANDLE_RE = re.compile(r"\w*[pP]risma\w*|db|database|tx|trx|\w+(?:Db|DB|Database|Tx|Trx)")
_ORM_READ = {"find", "findOne", "findById", "findAll", "findByPk", "findAndCountAll", "countDocuments", "aggregate", "findOneBy", "findBy"}
_ORM_WRITE = {
    "create", "insertMany", "updateOne", "updateMany", "deleteOne", "deleteMany", "findByIdAndUpdate",
    "findByIdAndDelete", "findOneAndUpdate", "findOneAndDelete", "destroy", "bulkCreate", "upsert", "insert", "remove",
}
# MongoDB driver and Mongoose writes: specific enough to count on any receiver
_MONGO_WRITE = {
    "insertOne", "insertMany", "updateOne", "updateMany", "replaceOne", "deleteOne", "deleteMany", "bulkWrite",
    "findOneAndUpdate", "findOneAndReplace", "findOneAndDelete", "dropDatabase", "dropCollection",
}
# These only count on a collection: db.collection("orders").find()
_MONGO_COLLECTION_WRITE = {"drop", "rename", "createIndex", "createIndexes", "dropIndex", "dropIndexes"}
_MONGO_READ = {"find", "findOne", "aggregate", "countDocuments", "estimatedDocumentCount", "distinct"}
_MONGO_STAGE_WRITE_RE = re.compile(r"[{,]\s*[\"']?\$(?:out|merge)[\"']?\s*:")
_FS_WRITE = {
    "writeFile", "writeFileSync", "appendFile", "appendFileSync", "unlink", "unlinkSync", "rm", "rmSync",
    "rename", "renameSync", "mkdir", "mkdirSync", "rmdir", "rmdirSync", "copyFile", "copyFileSync", "createWriteStream",
}
_AUTH_WRITE = {"jwt.sign", "jsonwebtoken.sign", "bcrypt.hash", "bcryptjs.hash", "argon2.hash"}
_AUTH_READ = {"jwt.verify", "jsonwebtoken.verify", "bcrypt.compare", "bcryptjs.compare", "argon2.verify", "passport.authenticate"}
_JS_BUILTINS = {
    "Object", "Array", "Promise", "JSON", "Math", "Date", "Reflect", "Number", "String", "Map", "Set",
    "WeakMap", "Buffer", "URL", "Intl", "Symbol", "Error", "Response", "Request", "NextResponse", "Headers",
}
_DB_RECEIVER_RE = re.compile(
    r"(pool|client|db|conn|connection|knex|sql|database|pg|mysql"
    r"|sequelize|data_?source|query_?runner|entity_?manager)",
    re.IGNORECASE,
)
# Methods whose first argument is SQL: pg, mysql2, mssql, sqlite3, better-sqlite3, Knex,
# Sequelize, TypeORM and pg-promise.
_SQL_CALLS = {
    "query", "execute", "run", "all", "get", "prepare", "exec", "each", "raw", "batch",
    "none", "one", "any", "many", "oneOrNone", "manyOrNone",
}
# Specific enough to count on any receiver, when the SQL names a table: t.none("DELETE FROM orders")
_SQL_ONLY_CALLS = {"query", "none", "oneOrNone", "manyOrNone"}
# These also run SQL that isn't a literal, but only a database handle's do: `dockerClient.run(image)`
_SQL_RUN_CALLS = {"run", "exec", "prepare", "raw"}
_DB_HANDLE_RE = re.compile(r"(?:db|database|conn|connection|knex|sqlite3?)$", re.IGNORECASE)
_NOT_SQL_ARGS = _FUNCTION_TYPES | {"object", "array", "number"}
# Query builders: Drizzle's db.delete(orders), Knex's trx("orders").del(), Kysely's
# db.deleteFrom("orders") and Supabase's supabase.from("orders").delete()
_BUILDER_HANDLE_RE = re.compile(
    r"(?:db|database|knex|trx|tx|transaction|supabase\w*|\w+(?:Db|DB|Database|Knex|Trx|Tx|Supabase))"
)
_BUILDER_WRITE = {
    "insert", "update", "upsert", "delete", "del", "truncate", "increment", "decrement",
    "insertInto", "replaceInto", "updateTable", "deleteFrom", "mergeInto",
}
_BUILDER_READ = {"select", "selectDistinct", "selectDistinctOn", "selectFrom"}
_KNEX_READ = _BUILDER_READ | {"where", "first", "pluck"}
_BUILDER_TABLE = {"from", "into", "table"}
_BUILDER_NAMES_TABLE = {"insertInto", "replaceInto", "updateTable", "deleteFrom", "mergeInto", "selectFrom"}
_DRIZZLE_NEXT = {"values", "set", "where", "returning"}
_BUILDER_START = _BUILDER_WRITE | _BUILDER_READ | _BUILDER_TABLE | {"with", "withSchema"}
_PRISMA_RAW = {"$queryRaw", "$executeRaw", "$queryRawUnsafe", "$executeRawUnsafe"}


def available() -> bool:
    return tree_sitter is not None


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _line(node) -> int:
    return node.start_point[0] + 1


def _fragment(node) -> str:
    """Part of a string as written. A backslash at the end of a line only continues the string."""
    text = _text(node)
    return "" if text in ("\\\n", "\\\r\n") else text


def _string_value(node) -> str | None:
    """Literal value of a string / template string without substitutions."""
    if node is None:
        return None
    if node.type == "string":
        return "".join(_fragment(c) for c in node.named_children if c.type in ("string_fragment", "escape_sequence"))
    if node.type == "template_string":
        if any(c.type == "template_substitution" for c in node.named_children):
            # `/api/${version}/x` -> "/api/{}/x": still useful for hosts and SQL tables.
            out = []
            for c in node.children:
                if c.type == "template_substitution":
                    out.append("{}")
                elif c.type in ("string_fragment", "escape_sequence"):
                    out.append(_fragment(c))
            return "".join(out)
        return "".join(_fragment(c) for c in node.named_children if c.type in ("string_fragment", "escape_sequence"))
    return None


def _dotted(node) -> str | None:
    """`a.b().c` style rendering of a callee / member expression."""
    if node is None:
        return None
    t = node.type
    if t in ("identifier", "property_identifier", "this", "super", "shorthand_property_identifier"):
        return _text(node)
    if t == "member_expression":
        obj = _dotted(node.child_by_field_name("object"))
        prop = node.child_by_field_name("property")
        return f"{obj}.{_text(prop)}" if obj and prop is not None else None
    if t == "call_expression":
        fn = _dotted(node.child_by_field_name("function"))
        return f"{fn}()" if fn else None
    if t == "await_expression":
        return _dotted(node.named_children[0]) if node.named_children else None
    if t == "parenthesized_expression":
        return _dotted(node.named_children[0]) if node.named_children else None
    if t == "subscript_expression":
        obj = _dotted(node.child_by_field_name("object"))
        return f"{obj}[]" if obj else None
    if t in ("non_null_expression", "instantiation_expression"):  # x!, sql<Order[]>`...`
        return _dotted(node.named_children[0]) if node.named_children else None
    return None


def _args(call) -> list:
    args = call.child_by_field_name("arguments")
    return list(args.named_children) if args is not None else []


def _first_line_of_jsdoc(node) -> str:
    prev = node.prev_named_sibling
    if prev is not None and prev.type == "comment":
        raw = _text(prev)
        if raw.startswith("/**"):
            for line in raw[3:-2].splitlines():
                line = line.strip().lstrip("*").strip()
                if line and not line.startswith("@"):
                    return line
    return ""


def module_name_for(rel: str) -> str:
    for ext in _JS_EXTS:
        if rel.endswith(ext):
            return rel[: -len(ext)]
    return rel


def resolve_specifier(spec: str, importer_rel: str) -> str:
    """'./pay' from 'src/routes/x.js' -> 'src/routes/pay'; packages unchanged."""
    if spec.startswith("."):
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(importer_rel), spec))
        return module_name_for(joined)
    return module_name_for(spec) if spec.startswith(("@/", "~/")) else spec


class _Imports:
    def __init__(self, rel: str):
        self.rel = rel
        self.map: dict[str, str] = {}
        self.instances: dict[str, str] = {}  # var -> constructed-from, e.g. stripe -> "stripe()"
        # var -> literal baseURL / prefixUrl, or None when cleared / unreadable / conflicted.
        self.base_urls: dict[str, str | None] = {}
        self.local_modules: set[str] = set()  # resolved targets that are repo modules
        # `orders` or `this.orders` -> [(start, end, "orders")], the bytes where it is a MongoDB collection
        self.collections: dict[str, list[tuple[int, int, str]]] = {}

    def _target(self, spec: str) -> str:
        target = resolve_specifier(spec, self.rel)
        if spec.startswith((".", "@/", "~/")):
            self.local_modules.add(target)
        return target

    def add_es(self, node) -> None:
        source = _string_value(node.child_by_field_name("source"))
        if source is None:
            return
        target = self._target(source)
        local = target in self.local_modules
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        if clause is None:
            return
        for c in clause.named_children:
            if c.type == "identifier":  # default import
                self.map[_text(c)] = f"{target}.default" if local else target
            elif c.type == "namespace_import":
                ident = next((x for x in c.named_children if x.type == "identifier"), None)
                if ident is not None:
                    self.map[_text(ident)] = target
            elif c.type == "named_imports":
                for spec in c.named_children:
                    if spec.type != "import_specifier":
                        continue
                    name = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias")
                    self.map[_text(alias or name)] = f"{target}.{_text(name)}"

    def add_require(self, pattern, call) -> bool:
        """`const x = require("m")`, `const {a, b: c} = require("m")`,
        `const stripe = require("stripe")(key)`. Returns True if handled."""
        inner = call
        while inner is not None and inner.type == "call_expression" and _text(inner.child_by_field_name("function")) != "require":
            fn = inner.child_by_field_name("function")
            inner = fn if fn is not None and fn.type == "call_expression" else None
        if inner is None:
            return False
        args = _args(inner)
        spec = _string_value(args[0]) if args else None
        if spec is None:
            return False
        target = self._target(spec)
        if pattern.type == "identifier":
            self.map[_text(pattern)] = target
        elif pattern.type == "object_pattern":
            for prop in pattern.named_children:
                if prop.type == "shorthand_property_identifier_pattern":
                    self.map[_text(prop)] = f"{target}.{_text(prop)}"
                elif prop.type == "pair_pattern":
                    key, value = prop.child_by_field_name("key"), prop.child_by_field_name("value")
                    if key is not None and value is not None and value.type == "identifier":
                        self.map[_text(value)] = f"{target}.{_text(key)}"
        return True

    def is_imported(self, name: str) -> bool:
        return bool(name) and name.split(".")[0].rstrip("()[]") in self.map

    def qualify(self, name: str) -> str:
        head, sep, rest = name.partition(".")
        bare = head.rstrip("()[]")
        target = self.map.get(bare) or self.instances.get(bare)
        if target is None:
            return name
        return f"{target}{head[len(bare):]}{sep}{rest}"


_PROCESS_MODULES = {"child_process", "node:child_process"}
_PROCESS_CALLS = {"exec", "execSync", "execFile", "execFileSync", "spawn", "spawnSync", "fork"}


def _literal_js(node) -> str | None:
    """The text of a string literal with no `${...}`, else None."""
    if node is None or (node.type == "template_string"
                        and any(c.type == "template_substitution" for c in node.named_children)):
        return None
    return _string_value(node)


def _js_process_effect(segs: list[str], args: list) -> tuple[str, str] | None:
    """(verb, detail) when the call runs another program: child_process, execa or shelljs."""
    root, last = segs[0], segs[-1]
    module_call = root in _PROCESS_MODULES and last in _PROCESS_CALLS and len(segs) <= 3
    if not (module_call or root == "execa" or (root == "shelljs" and last == "exec")):
        return None
    parts = []
    for arg in args[:2]:
        if arg.type == "array":
            items = [_literal_js(item) for item in arg.named_children]
            if any(item is None for item in items):
                return "dynamic", " ".join(parts)[:120]
            parts.extend(items)
        elif arg.type in ("string", "template_string"):
            literal = _literal_js(arg)
            if literal is None:
                return "dynamic", " ".join(parts)[:120]
            parts.append(literal)
        elif arg is args[0] or arg.type not in ("object", "function_expression", "arrow_function", "function"):
            # The command, or an argument list held in a variable, is built at run time.
            return "dynamic", " ".join(parts)[:120]
    if not parts:
        return "dynamic", ""
    return last, " ".join(parts)[:120]


def _call_chain(call) -> list[tuple[str, list | None]]:
    """`db.from("t").del()` as [("db", None), ("from", [args]), ("del", [])]: each name
    with its arguments, or None when it isn't called. Empty when it starts with something else."""
    chain = []
    node, args = call, None
    while node is not None:
        if node.type == "call_expression":
            args = _args(node)
            node = node.child_by_field_name("function")
        elif node.type == "member_expression":
            chain.append((_text(node.child_by_field_name("property")), args))
            args = None
            node = node.child_by_field_name("object")
        elif node.type in ("identifier", "this"):
            chain.append((_text(node), args))
            return chain[::-1]
        elif node.type in ("await_expression", "parenthesized_expression", "non_null_expression",
                           "instantiation_expression") and node.named_children:
            node = node.named_children[0]
        else:
            return []
    return []


def _table_arg(args: list | None) -> str:
    """The table a query builder is given: "orders as o", orders or schema.orders."""
    if not args:
        return ""
    if args[0].type == "member_expression":
        return _text(args[0].child_by_field_name("property"))
    text = _text(args[0]) if args[0].type == "identifier" else _string_value(args[0]) or ""
    return text.split()[0] if text.strip() else ""


def _collection_name(chain: list[tuple[str, list | None]]) -> str | None:
    """`orders` when the chain ends in .collection("orders"), "" when the name isn't a literal."""
    if len(chain) < 2 or chain[-1][0] != "collection" or not chain[-1][1]:
        return None
    return _literal_js(chain[-1][1][0]) or ""


def _collect_collections(root, imports: _Imports) -> None:
    """Record `const orders = db.collection("orders")` and `this.orders = db.collection("orders")`."""
    stack = [root]
    while stack:
        n = stack.pop()
        stack.extend(n.named_children)
        if n.type == "variable_declarator":
            target, value = n.child_by_field_name("name"), n.child_by_field_name("value")
        elif n.type == "assignment_expression":
            target, value = n.child_by_field_name("left"), n.child_by_field_name("right")
        else:
            continue
        name = _dotted(target)
        found = _collection_name(_call_chain(value)) if name and value is not None else None
        if found is None:
            continue
        # this.orders is known in the whole class, a variable in the block that declares it
        scopes = {"class_body", "program"} if name.startswith("this.") else {"statement_block", "program"}
        if n.type == "assignment_expression" and not name.startswith("this."):
            scopes = {"program"}  # let orders; function connect() { orders = db.collection("orders"); }
        scope = n
        while scope.type not in scopes and scope.parent is not None:
            scope = scope.parent
        imports.collections.setdefault(name, []).append((scope.start_byte, scope.end_byte, found))


def _mongo_effect(call, imports: _Imports) -> tuple[str, str, str] | None:
    """(op, collection, verb) of a MongoDB driver call, or of a Mongoose write at the end of a chain."""
    chain = _call_chain(call)
    if len(chain) < 2:
        return None
    (verb, args), receiver = chain[-1], chain[:-1]
    if verb not in _MONGO_WRITE | _MONGO_COLLECTION_WRITE | _MONGO_READ:
        return None
    collection = _collection_name(receiver)
    if collection is None and all(a is None for _, a in receiver):
        known = imports.collections.get(".".join(name for name, _ in receiver), ())
        around = [c for c in known if c[0] <= call.start_byte < c[1]]
        if around:
            collection = min(around, key=lambda c: c[1] - c[0])[2]
    if verb in ("dropDatabase", "dropCollection"):
        return "write", (_literal_js(args[0]) if args else None) or "", "drop"
    if verb in _MONGO_WRITE:
        if collection is None:  # this.orders.deleteMany(), Order.find().deleteMany()
            collection = next((name for name, a in reversed(receiver) if a is None and name != "this"), "")
        return "write", collection, verb
    if collection is None or (args and args[0].type in _FUNCTION_TYPES):  # rows.find((row) => ...)
        return None
    stage_write = verb == "aggregate" and args and _MONGO_STAGE_WRITE_RE.search(_text(args[0]))
    return "write" if verb in _MONGO_COLLECTION_WRITE or stage_write else "read", collection, verb


def _is_transaction_client(call, name: str) -> bool:
    """True when `name` is the client a surrounding prisma.$transaction(async (name) => ...) passes in."""
    node = call.parent
    while node is not None:
        if node.type in _FUNCTION_TYPES and node.parent is not None and node.parent.type == "arguments":
            outer = node.parent.parent
            fn = outer.child_by_field_name("function") if outer is not None else None
            if (_dotted(fn) or "").endswith(".$transaction"):
                param = node.child_by_field_name("parameter")  # tx => ...
                params = node.child_by_field_name("parameters")
                if param is None and params is not None and params.named_children:
                    param = params.named_children[0]
                    param = param.child_by_field_name("pattern") or param  # (tx: Prisma.TransactionClient)
                if _text(param) == name:
                    return True
        node = node.parent
    return False


def _prisma_model(call, name: str, args: list) -> str | None:
    """`order` in tx.order.delete({ where }), for a client that isn't called `prisma`."""
    parts = name.split(".")
    if len(parts) < 3 or parts[-1] not in _PRISMA_READ | _PRISMA_WRITE:
        return None
    handle, model = parts[-3], parts[-2]
    if not model.isidentifier():  # db.collection("orders").deleteMany()
        return None
    if _is_transaction_client(call, handle):
        return model
    # Prisma takes an object, maybe in a variable, so db.cache.delete("key") is something else
    takes_object = not args or args[0].type in ("object", "identifier")
    return model if takes_object and _PRISMA_HANDLE_RE.fullmatch(handle) else None


def _query_builder_effect(call, qualified: str) -> tuple[str, str, str] | None:
    """(op, table, verb) of a query built with Drizzle, Knex, Kysely or Supabase. The write can
    be anywhere in the chain: knex("orders").del().where({ id })."""
    chain = _call_chain(call)
    imported = qualified.split(".")[0] in {"knex()", "db()"}  # const q = require("knex")(config)
    at = next((i for i, (name, _) in enumerate(chain)
               if _BUILDER_HANDLE_RE.fullmatch(name) or (i == 0 and imported)), None)
    if at is None:
        return None
    handle_args = chain[at][1]
    steps = chain[at + 1:]
    reads = _KNEX_READ if handle_args else _BUILDER_READ
    if not handle_args and (not steps or steps[0][1] is None or steps[0][0] not in _BUILDER_START):
        return None  # db.collection("orders"), tx.order.delete(), db.query("...")
    calls = [(name, args) for name, args in steps if args is not None]
    verb, args = next((c for c in calls if c[0] in _BUILDER_WRITE), (None, None))
    op = "write"
    if verb is None:
        verb, args = next((c for c in calls if c[0] in reads), (None, None))
        op = "read"
    if verb is None:
        return None
    named = next((a for name, a in calls if name in _BUILDER_TABLE), None)
    # db.insert(orders).values(row) names the table, but db.insert(row) alone may be any library
    if verb not in _BUILDER_NAMES_TABLE and not any(name in _DRIZZLE_NEXT for name, _ in calls):
        args = None
    table = _table_arg(handle_args or named or (args if verb not in _BUILDER_READ - _BUILDER_NAMES_TABLE else None))
    return op, table, "delete" if verb == "deleteFrom" else verb


def _is_http_factory_call(segs: list[str]) -> bool:
    """True for HTTP client / agent factory calls that construct an object rather than sending a request."""
    if len(segs) < 2 or segs[0] not in _HTTP_PACKAGES:
        return False
    rest = segs[1:]
    if rest[0] == "default":
        rest = rest[1:]
    if not rest:
        return False
    if len(rest) == 1:
        canonical = f"{segs[0]}.{rest[0]}"
        return canonical in _HTTP_CLIENT_FACTORIES or canonical in _HTTP_NON_CLIENT_FACTORIES
    return segs[0] in {"ky", "got"} and all(s in {"create", "extend"} for s in rest)


def _http_factory_name(qualified: str) -> str:
    segs = [s.rstrip("()[]") for s in qualified.split(".")]
    if len(segs) >= 3 and segs[1] == "default":
        segs = [segs[0], *segs[2:]]
    return f"{segs[0]}.{segs[-1]}" if len(segs) >= 2 else qualified


def _object_prop_state(obj, keys: tuple[str, ...]) -> tuple[str, str | None]:
    """Return ('absent', None), ('literal', value), or ('dynamic', None) for object keys."""
    if obj is None or obj.type != "object":
        return "dynamic", None
    state = "absent"
    value: str | None = None
    for pair in obj.named_children:
        if pair.type == "spread_element":
            state, value = "dynamic", None
            continue
        if pair.type == "shorthand_property_identifier":
            if _text(pair) in keys:
                state, value = "dynamic", None
            continue
        if pair.type == "method_definition":
            if _text(pair.child_by_field_name("name")) in keys:
                state, value = "dynamic", None
            continue
        if pair.type != "pair":
            continue
        key_node = pair.child_by_field_name("key")
        if key_node is not None and key_node.type == "computed_property_name":
            state, value = "dynamic", None
            continue
        key = _text(key_node).strip("'\"")
        if key in keys:
            lit = _string_value(pair.child_by_field_name("value"))
            if lit is not None:
                state, value = "literal", lit
            else:
                state, value = "dynamic", None
    return state, value


def _http_factory_base_url_state(node, qualified: str) -> tuple[str, str | None]:
    if not qualified:
        return "absent", None
    name = _http_factory_name(qualified)
    if name not in _HTTP_CLIENT_FACTORIES:
        return "absent", None
    args = _args(node)
    if not args:
        return "absent", None
    if name in {"undici.Client", "undici.Pool"}:
        lit = _string_value(args[0])
        return ("literal", lit) if lit is not None else ("dynamic", None)
    if args[0].type != "object":
        return "dynamic", None
    return _object_prop_state(args[0], _HTTP_BASE_URL_KEYS)


def _join_http_url(base_url: str | None, detail: str) -> str:
    if not base_url:
        return detail
    if detail and _ABSOLUTE_URL_RE.match(detail):
        return detail
    # Joining a relative base onto an unknown or template-prefixed URL could hide an external host.
    if not _ABSOLUTE_URL_RE.match(base_url) and (not detail or detail.startswith("{}")):
        return detail
    if not detail:
        return base_url
    return f"{base_url.rstrip('/')}/{detail.lstrip('/')}"


def _require_member(node) -> str | None:
    """Resolve `require('pkg').Member` to `'pkg.Member'` when pkg is an HTTP package."""
    if node is None:
        return None
    if node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    if node.type == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is not None and prop is not None and obj.type == "call_expression" \
                and _text(obj.child_by_field_name("function")) == "require":
            args = _args(obj)
            spec = _string_value(args[0]) if args else None
            member = f"{spec}.{_text(prop)}"
            if member in _HTTP_CLIENT_FACTORIES or member in _HTTP_NON_CLIENT_FACTORIES:
                return member
    return None


def _object_request_base(obj) -> str | None:
    base_state, base_val = _object_prop_state(obj, ("baseURL", "prefixUrl", "origin"))
    if base_state == "literal" and base_val:
        return base_val
    host_state, host_val = _object_prop_state(obj, ("hostname", "host"))
    if host_state == "literal" and host_val:
        return host_val if _ABSOLUTE_URL_RE.match(host_val) else f"https://{host_val}"
    return None


def _request_object_effect(args: list, root: str = "") -> tuple[str, str]:
    """Extract (op, detail) from `.request(...)` or a direct client call. Fail closed to 'unknown'."""
    if not args:
        return "unknown", ""
    if args[0].type == "object":
        method_state, raw_method = _object_prop_state(args[0], ("method",))
        if method_state == "absent":
            method = "GET"
        elif method_state == "literal" and raw_method:
            method = raw_method.upper()
        else:
            method = "UNKNOWN"
        _, raw_detail = _object_prop_state(args[0], ("url", "path"))
        detail = raw_detail or ""
        obj_base = _object_request_base(args[0])
        detail = _join_http_url(obj_base, detail)
        if root in {"http", "https"} and not obj_base and detail.startswith("/"):
            detail = ""
    else:
        first_lit = _string_value(args[0])
        detail = first_lit or ""
        if len(args) == 1 or (len(args) == 2 and args[1].type in _FUNCTION_TYPES):
            method = "GET" if first_lit is not None else "UNKNOWN"
        elif len(args) >= 2 and args[1].type == "object":
            method_state, raw_method = _object_prop_state(args[1], ("method",))
            if method_state == "absent":
                method = "GET"
            elif method_state == "literal" and raw_method:
                method = raw_method.upper()
            else:
                method = "UNKNOWN"
        else:
            method = "UNKNOWN"
    op = "read" if method.lower() in _HTTP_READ else ("unknown" if method == "UNKNOWN" else "write")
    return op, detail


def classify_js_call(call, name: str, qualified: str, base_url: str | None = None) -> SideEffect | None:
    segs = [s.rstrip("()[]") for s in qualified.split(".")]
    last = segs[-1]
    receiver = ".".join(segs[:-1])
    root = segs[0]
    args = _args(call)
    first = _string_value(args[0]) if args else None
    # sql`DELETE FROM orders`: the template takes the place of the argument list
    template = call.child_by_field_name("arguments")
    tagged = _string_value(template) if template is not None and template.type == "template_string" else None
    line = _line(call)

    def effect(kind: str, op: str, detail: str | None = "", verb: str | None = None) -> SideEffect:
        return SideEffect(kind=kind, op=op, call=qualified, line=line, detail=detail or "",
                          verb=verb if verb is not None else qualified.split(".")[-1].rstrip("()[]"))

    def pkg(prefixes) -> bool:
        return any(root == p.rstrip("/") or (p.endswith("/") and root.startswith(p)) for p in prefixes)

    orig = [s.rstrip("()[]") for s in name.split(".")]

    process = _js_process_effect(segs, args)
    if process is not None:
        return effect("process", "write", process[1], verb=process[0])

    if pkg(_PAYMENT_PACKAGES) or root.lower() == "stripe":
        return effect("payment", "read" if last in _PAYMENT_READ else "write", root.split("/")[0].lstrip("@").lower() or root)

    if pkg(_EMAIL_PACKAGES) or last in _EMAIL_CALLS or (last == "send" and re.search(r"mail|email|resend|sgMail", receiver, re.I)):
        return effect("email", "write")

    if last in _QUEUE_CALLS or (last == "publish" and re.search(r"channel|publisher|sns|pubsub|topic", receiver, re.I)) \
            or (last == "add" and re.search(r"queue", receiver, re.I)) or (last == "send" and re.search(r"producer", receiver, re.I)):
        return effect("queue", "write", segs[-2] if len(segs) > 1 else "")

    if qualified in _AUTH_WRITE or last in {"login", "logIn"} and root in _REQ_NAMES:
        return effect("auth", "write")
    if qualified in _AUTH_READ:
        return effect("auth", "read")

    # fetch(url, { method: "POST" })
    if name == "fetch" or qualified in {"node-fetch", "cross-fetch", "undici.fetch"}:
        method = "GET"
        if len(args) > 1 and args[1].type == "object":
            for pair in args[1].named_children:
                if pair.type == "pair" and _text(pair.child_by_field_name("key")).strip("'\"") == "method":
                    method = (_string_value(pair.child_by_field_name("value")) or "UNKNOWN").upper()
        op = "read" if method.lower() in _HTTP_READ else ("unknown" if method == "UNKNOWN" else "write")
        return effect("http_out", op, first or "")
    if root in _HTTP_PACKAGES:
        is_direct_instance_call = qualified.endswith("()") and _is_http_factory_call(segs)
        if _is_http_factory_call(segs) and not is_direct_instance_call:
            return None
        if last == "request" or is_direct_instance_call:
            op, detail = _request_object_effect(args, root=root)
        else:
            op = "read" if last in _HTTP_READ else ("write" if last in HTTP_METHODS else "unknown")
            detail = first or ""
        return effect("http_out", op, _join_http_url(base_url, detail))

    # Prisma: prisma.<model>.<op>(...)
    if "prisma" in segs or any("PrismaClient" in s for s in segs):
        if last in _PRISMA_READ or last in _PRISMA_WRITE:
            model = segs[-2] if len(segs) >= 2 else ""
            return effect("db", "read" if last in _PRISMA_READ else "write", model)
    model = _prisma_model(call, name, args)
    if model:
        return effect("db", "read" if last in _PRISMA_READ else "write", model)
    if last in _PRISMA_RAW:  # also on the `tx` of a transaction
        sql = first if tagged is None else tagged
        parsed = sql_effect(sql) if sql else None
        # $queryRaw can write too: DELETE ... RETURNING
        if parsed and (parsed[0] != "read" or "query" in last):
            return effect("db", parsed[0], parsed[1], verb=parsed[2])
        return effect("db", "read" if "query" in last else "write")

    # Before raw SQL, as a built query can also end in .execute() or .all()
    built = _query_builder_effect(call, qualified)
    if built:
        return effect("db", built[0], built[1], verb=built[2])

    # Raw SQL: pool.query("SELECT ..."), db.execute(`UPDATE ...`), sql`DELETE ...`
    if tagged is not None:
        parsed = sql_effect(tagged) if orig[-1].lower() == "sql" else None
        return effect("db", parsed[0], parsed[1], verb=parsed[2]) if parsed else None
    if last in _SQL_CALLS and receiver:
        parsed = sql_effect(first) if first else None
        is_db = _DB_RECEIVER_RE.search(receiver)
        if parsed and (is_db or (last in _SQL_ONLY_CALLS and parsed[1] != parsed[2])):
            return effect("db", parsed[0], parsed[1], verb=parsed[2])
        if is_db and last in {"query", "execute"}:
            return effect("db", "unknown")
        if last in _SQL_RUN_CALLS and args and _literal_js(args[0]) is None \
                and args[0].type not in _NOT_SQL_ARGS \
                and any(len(s) > 1 and _DB_HANDLE_RE.search(s[-2]) for s in (orig, segs)):
            return effect("db", "unknown")

    # Mongoose / Sequelize / TypeORM: Order.find(...), Order.create(...) -- judged
    # on the name as written, since `Order` usually resolves to a module path.
    if len(orig) >= 2 and orig[-2][:1].isupper() and orig[-2] not in _JS_BUILTINS \
            and (last in _ORM_READ or last in _ORM_WRITE):
        return effect("db", "read" if last in _ORM_READ else "write", orig[-2])
    if last == "save" and len(orig) >= 2 and not args:
        model = next((s for s in orig[:-1] if s[:1].isupper() and s not in _JS_BUILTINS), orig[-2])
        return effect("db", "write", model)

    # Filesystem writes
    if root in {"fs", "fs/promises", "node:fs", "node:fs/promises", "fs-extra"} and last in _FS_WRITE:
        return effect("file", "write", first or "")

    return None


class _FunctionScanner:
    """Collects calls, side effects, request params and req.method checks for
    one function body, skipping nested functions registered as their own
    route handlers (so they aren't counted twice)."""

    def __init__(self, imports: _Imports, skip: set[tuple[int, int]], req_names: set[str]):
        self.imports = imports
        self.skip = skip
        self.req_names = req_names | _REQ_NAMES
        self.calls: set[str] = set()
        self.call_sites: dict[str, int] = {}
        self.effects: list[SideEffect] = []
        self.params: dict[str, Param] = {}
        self.eq_methods: set[str] = set()
        self.neq_methods: set[str] = set()
        self.switch_methods: set[str] = set()
        self.branches: list[MethodBranch] = []
        self._chained: set[tuple[int, int]] = set()

    def scan(self, node) -> None:
        stack = [node]
        while stack:
            n = stack.pop()
            key = (n.start_byte, n.end_byte)
            if n is not node and n.type in _FUNCTION_TYPES and key in self.skip:
                continue
            if n.type == "call_expression":
                self._call(n)
            elif n.type == "member_expression":
                self._member(n)
            elif n.type == "variable_declarator":
                self._destructure(n)
            elif n.type == "binary_expression":
                self._method_check(n)
            elif n.type == "switch_statement":
                self._switch(n)
            elif n.type == "if_statement":
                self._if_branch(n)
            stack.extend(reversed(n.children))

    def _call(self, n) -> None:
        name = _dotted(n.child_by_field_name("function"))
        if not name:
            return
        qualified = self.imports.qualify(name)
        self.calls.add(qualified)
        self.call_sites.setdefault(qualified, _line(n))
        key = (n.start_byte, n.end_byte)
        eff = None
        if key not in self._chained:
            base_url = self._http_base_url(n.child_by_field_name("function"))
            eff = classify_js_call(n, name, qualified, base_url=base_url)
            if eff:
                self.effects.append(eff)
        # Apart from the other rules, as it needs the collections of the whole file
        mongo = _mongo_effect(n, self.imports) if eff is None and key not in self._chained else None
        if mongo:
            eff = SideEffect(kind="db", op=mongo[0], call=qualified, line=_line(n), detail=mongo[1], verb=mongo[2])
            self.effects.append(eff)
        # Suppress inner calls of a chain only once some outer call matched a rule.
        inner = n.child_by_field_name("function") if (eff is not None or key in self._chained) else None
        while inner is not None:
            if inner.type == "call_expression":
                self._chained.add((inner.start_byte, inner.end_byte))
                inner = inner.child_by_field_name("function")
            elif inner.type == "member_expression":
                inner = inner.child_by_field_name("object")
            elif inner.type == "await_expression" and inner.named_children:
                inner = inner.named_children[0]
            else:
                break
        # searchParams.get("q") / request.nextUrl.searchParams.get("q")
        if name.endswith("searchParams.get"):
            args = _args(n)
            key_name = _string_value(args[0]) if args else None
            if key_name:
                self.params.setdefault(key_name, Param(name=key_name, required=False, location="query"))

    def _http_base_url(self, node) -> str | None:
        """Base URL of the client `node` is, or is reached through; the nearest override wins."""
        while node is not None:
            if node.type == "identifier":
                return self.imports.base_urls.get(_text(node))
            if node.type == "member_expression":
                node = node.child_by_field_name("object")
            elif node.type in ("parenthesized_expression", "await_expression", "non_null_expression") and node.named_children:
                node = node.named_children[0]
            elif node.type == "call_expression":
                fn = node.child_by_field_name("function")
                qualified = self.imports.qualify(_dotted(fn) or "")
                if not qualified.endswith("()"):
                    state, value = _http_factory_base_url_state(node, qualified)
                    if state != "absent":
                        return value or None
                node = fn
            else:
                return None
        return None

    def _member(self, n) -> None:
        # req.body.x / req.query.x / req.params.x
        obj = n.child_by_field_name("object")
        prop = n.child_by_field_name("property")
        if obj is None or prop is None or obj.type != "member_expression":
            return
        base = _dotted(obj) or ""
        root, _, container = base.partition(".")
        location = {"body": "body", "query": "query", "params": "path"}.get(container)
        if root in self.req_names and location:
            name = _text(prop)
            self.params.setdefault(name, Param(name=name, required=location == "path", location=location))

    def _destructure(self, n) -> None:
        # const { a, b } = req.body   /   const { q } = await request.json()
        pattern, value = n.child_by_field_name("name"), n.child_by_field_name("value")
        if pattern is None or value is None or pattern.type != "object_pattern":
            return
        source = _dotted(value) or ""
        root, _, container = source.partition(".")
        location = None
        if root in self.req_names:
            location = {"body": "body", "query": "query", "params": "path", "json()": "body"}.get(container)
        if location is None:
            return
        for prop in pattern.named_children:
            if prop.type == "shorthand_property_identifier_pattern":
                name = _text(prop)
            elif prop.type == "pair_pattern":
                name = _text(prop.child_by_field_name("key"))
            elif prop.type == "object_assignment_pattern":
                left = prop.child_by_field_name("left")
                name = _text(left)
            else:
                continue
            self.params.setdefault(name, Param(name=name, required=location == "path", location=location))

    def _method_check(self, n) -> None:
        left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
        op = _text(n.child_by_field_name("operator"))
        for a, b in ((left, right), (right, left)):
            d = _dotted(a) or ""
            if not (d.endswith(".method") and d.split(".")[0] in self.req_names):
                continue
            value = _string_value(b)
            if not value:
                continue
            if op in ("===", "=="):
                self.eq_methods.add(value.upper())
            elif op in ("!==", "!="):
                self.neq_methods.add(value.upper())

    def _switch(self, n) -> None:
        value = n.child_by_field_name("value")
        if value is None or not (_dotted(value.named_children[0] if value.type == "parenthesized_expression" and value.named_children else value) or "").endswith(".method"):
            return
        body = n.child_by_field_name("body")
        pending: list[str] = []  # `case "GET": case "HEAD": ...` fall-through labels
        for case in (body.named_children if body is not None else []):
            if case.type not in ("switch_case", "switch_default"):
                continue
            v = _string_value(case.child_by_field_name("value")) if case.type == "switch_case" else None
            if v:
                self.switch_methods.add(v.upper())
                pending.append(v.upper())
            if case.children_by_field_name("body"):
                for method in pending:
                    self.branches.append(MethodBranch(method=method, start=_line(case), end=case.end_point[0] + 1))
                pending = []

    def _if_branch(self, n) -> None:
        cond = n.child_by_field_name("condition")
        inner = cond.named_children[0] if cond is not None and cond.type == "parenthesized_expression" and cond.named_children else cond
        if inner is None or inner.type != "binary_expression" or _text(inner.child_by_field_name("operator")) not in ("===", "=="):
            return
        left, right = inner.child_by_field_name("left"), inner.child_by_field_name("right")
        for a, b in ((left, right), (right, left)):
            d = _dotted(a) or ""
            value = _string_value(b)
            if d.endswith(".method") and d.split(".")[0] in self.req_names and value:
                body = n.child_by_field_name("consequence")
                if body is not None:
                    self.branches.append(MethodBranch(method=value.upper(), start=_line(body), end=body.end_point[0] + 1))
                return

    def http_methods(self) -> list[str]:
        methods = self.switch_methods | self.eq_methods | self.neq_methods
        if self.eq_methods and not self.neq_methods and not self.switch_methods:
            methods.add("GET")
        return sorted(methods)


def _params(fn) -> list[Param]:
    params_node = fn.child_by_field_name("parameters")
    if params_node is None:
        single = fn.child_by_field_name("parameter")  # `x => ...`
        return [Param(name=_text(single))] if single is not None else []
    out = []
    for p in params_node.named_children:
        type_ann = None
        required = True
        node = p
        if p.type in ("required_parameter", "optional_parameter"):
            node = p.child_by_field_name("pattern")
            ann = p.child_by_field_name("type")
            type_ann = _text(ann).lstrip(":").strip() if ann is not None else None
            required = p.type == "required_parameter" and p.child_by_field_name("value") is None
        if node is None:
            continue
        if node.type == "assignment_pattern":
            node = node.child_by_field_name("left")
            required = False
        if node is None:
            continue
        if node.type == "identifier":
            out.append(Param(name=_text(node), type=type_ann, required=required))
        elif node.type == "rest_pattern":
            out.append(Param(name="..." + _text(node).lstrip("."), type=type_ann, required=False))
        else:  # destructured: ({ params }) -> keep as one opaque param
            out.append(Param(name=_text(node), type=type_ann, required=required))
    return out


def _is_async(fn) -> bool:
    return any(c.type == "async" for c in fn.children)


def _express_path(raw: str) -> str:
    path = _EXPRESS_PATH_PARAM_RE.sub(r"{\1}", raw)
    return path if path.startswith("/") else "/" + path


def _koa_router_prefix(value) -> str | None:
    """The statically known `prefix` of a `new Router({ prefix: "/api" })`, or None."""
    args = _args(value)
    if not args or args[0].type != "object":
        return None
    for pair in args[0].named_children:
        if pair.type != "pair":
            continue
        key_node = pair.child_by_field_name("key")
        key = _string_value(key_node) if key_node is not None and key_node.type == "string" else _text(key_node)
        if key == "prefix":
            return _string_value(pair.child_by_field_name("value"))
    return None


def _join_koa_prefix(prefix: str, path: str) -> str:
    base = prefix.rstrip("/")
    rest = path.lstrip("/")
    return (base + "/" + rest) if rest else (base or "/")

def _controller_options_path(options) -> str | None:
    """Extract a statically known path from NestJS controller options.

    Returns an empty string when no path is specified, the path when it is
    a string literal, or None when the path cannot be determined safely.
    """
    path = None

    for child in options.named_children:
        if child.type == "comment":
            continue

        if child.type != "pair":
            # Ignore unrelated shorthand properties, but reject spreads
            # and other constructs that could make the path ambiguous.
            if child.type == "shorthand_property_identifier" and _text(child) != "path":
                continue
            return None

        key = child.child_by_field_name("key")
        value = child.child_by_field_name("value")

        name = _string_value(key) if key is not None and key.type == "string" else _text(key)

        if key is not None and key.type == "computed_property_name":
            return None

        if name != "path":
            continue

        # Reject duplicate path keys rather than guessing which one wins.
        if path is not None:
            return None

        if value is None:
            return None

        # Reject template literals containing dynamic expressions.
        if value.type == "template_string" and any(
            child.type == "template_substitution"
            for child in value.named_children
        ):
            return None

        path = _string_value(value)

        if path is None:
            return None

    return path or ""

def next_route_path(rel: str) -> tuple[str, str] | None:
    """('pages'|'app', '/api/orders/{id}') for a Next.js route file, else None."""
    parts = rel.split("/")
    if parts and parts[0] == "src":
        parts = parts[1:]
    if len(parts) < 2:
        return None
    stem = module_name_for(parts[-1])
    if parts[0] == "pages" and len(parts) >= 2 and parts[1] == "api":
        segs = parts[:-1][1:] + ([] if stem == "index" else [stem])
        kind = "pages"
    elif parts[0] == "app" and stem == "route":
        segs = [s for s in parts[1:-1] if not (s.startswith("(") and s.endswith(")")) and not s.startswith("@")]
        kind = "app"
    else:
        return None
    out = []
    for s in segs:
        m = _NEXT_SEGMENT_RE.match(s)
        out.append("{" + (m.group(1) or m.group(2)) + "}" if m else s)
    return kind, "/" + "/".join(out)


def use_server_directive(root) -> bool:
    """True when `"use server"` is one of the module's leading directives.

    Next.js reads that directive at the top of a file as "every exported async
    function here is a server action". Comments above it are allowed, and so is
    any other directive in the same prologue: ECMAScript puts every leading
    string-literal statement in one prologue, so `'use strict'; 'use server';`
    still marks the module (verified against a real Next.js build).
    """
    for stmt in root.named_children:
        if stmt.type == "comment":
            continue
        if stmt.type != "expression_statement" or len(stmt.named_children) != 1:
            return False
        value = _string_value(stmt.named_children[0])
        if value == "use server":
            return True
        if value is None:
            return False
    return False


# A NestJS exclude path with a wildcard or regex group (`users/(.*)`, `*`):
# matching those is not attempted, so the global prefix is left unapplied
# rather than guessed.
_NEST_EXCLUDE_PATTERN = re.compile(r"[*()?+]")


class JavaScriptAnalyzer:
    languages = ("javascript", "typescript")

    def __init__(self) -> None:
        if tree_sitter is None:
            raise RuntimeError("tree-sitter is not installed")
        self._parsers = {
            "js": tree_sitter.Parser(tree_sitter.Language(tree_sitter_javascript.language())),
            "ts": tree_sitter.Parser(tree_sitter.Language(tree_sitter_typescript.language_typescript())),
            "tsx": tree_sitter.Parser(tree_sitter.Language(tree_sitter_typescript.language_tsx())),
        }

    def _parser_for(self, rel: str):
        if rel.endswith(".tsx"):
            return self._parsers["tsx"]
        if rel.endswith(".ts") or rel.endswith(".mts") or rel.endswith(".cts"):
            return self._parsers["ts"]
        return self._parsers["js"]

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        rel = source.rel
        module = Module(path=rel, language=source.language, name=module_name_for(rel),
                        lines=text.count("\n") + (0 if text.endswith("\n") or not text else 1))
        result = FileResult(module=module)
        tree = self._parser_for(rel).parse(text.encode("utf-8"))
        root = tree.root_node
        if root.has_error:
            # tree-sitter recovers from errors; keep going but say so.
            module.parse_error = "syntax errors (partial parse)"

        imports = _Imports(rel)
        apps: set[str] = set()  # identifiers holding an express app/router
        fastify_apps: set[str] = set()  # identifiers holding a fastify instance
        koa_apps: set[str] = set()  # identifiers holding a koa app (new Koa())
        koa_routers: set[str] = set()  # identifiers holding a koa router
        koa_prefixes: dict[str, str] = {}  # koa router name -> static { prefix }
        self._collect_imports(root, imports)
        module.imports = dict(sorted(imports.map.items()))
        result.nestjs_global_prefixes.extend(
            self._nestjs_global_prefixes(root, imports)
        )
        # Variables bound to a constructed client (`const stripe = new Stripe(key)`,
        # `const mailer = nodemailer.createTransport()`) resolve like their source
        # for side-effect classification, but aren't imports.
        self._collect_bindings(root, imports, apps, fastify_apps, koa_apps, koa_routers, koa_prefixes)
        _collect_collections(root, imports)
        result.frameworks |= self._frameworks(imports)

        # Pass 1: entry points declared by calls (express routes, cron, workers...).
        handlers: dict[tuple[int, int], str] = {}  # inline handler fn node -> synthetic qualname
        inline_nodes: dict[tuple[int, int], object] = {}
        eps, mounts = self._call_entry_points(
            root, rel, imports, apps, fastify_apps, koa_apps, koa_routers, koa_prefixes, handlers, inline_nodes
        )
        eps.extend(self._nestjs_entry_points(root, rel, imports))
        result.mounts.extend(mounts)

        # Pass 2: functions.
        skip = set(handlers)
        exports: dict[str, str] = {}
        for qualname, fn, decl in self._top_level_functions(root, exports):
            module.functions.append(self._function(qualname, fn, decl, imports, skip))
        for key, qualname in handlers.items():
            fn = inline_nodes[key]
            module.functions.append(self._function(qualname, fn, fn, imports, skip - {key}))
        for cls_name, cls_node, methods in self._classes(root, exports):
            module.classes.append(Class(name=cls_name, line=_line(cls_node), methods=[m for m, _ in methods],
                                        bases=self._class_bases(cls_node, imports), docstring=_first_line_of_jsdoc(cls_node)))
            for mname, mnode in methods:
                module.functions.append(self._function(f"{cls_name}.{mname}", mnode, mnode, imports, skip))
        module.exports = dict(sorted(exports.items()))
        module.functions.sort(key=lambda f: (f.line, f.qualname))

        result.entry_points.extend(eps)
        result.entry_points.extend(self._next_entry_points(rel, module))
        result.entry_points.extend(self._server_action_entry_points(root, rel, module))
        if any(e.framework == "nextjs" for e in result.entry_points):
            result.frameworks.add("nextjs")
        if any(e.framework == "express" for e in result.entry_points) or any(m.framework == "express" for m in mounts):
            result.frameworks.add("express")
        if any(e.framework == "fastify" for e in result.entry_points):
            result.frameworks.add("fastify")
        if any(e.framework == "koa" for e in result.entry_points):
            result.frameworks.add("koa")
        return result

    # -- bindings -----------------------------------------------------------

    @staticmethod
    def _walk(root):
        stack = [root]
        while stack:
            n = stack.pop()
            yield n
            stack.extend(reversed(n.children))

    def _collect_imports(self, root, imports: _Imports) -> None:
        for n in self._walk(root):
            if n.type == "import_statement":
                imports.add_es(n)
            elif n.type == "variable_declarator":
                pattern, value = n.child_by_field_name("name"), n.child_by_field_name("value")
                if pattern is not None and value is not None and value.type == "call_expression":
                    imports.add_require(pattern, value)

    def _collect_bindings(
        self,
        root,
        imports: _Imports,
        apps: set[str],
        fastify_apps: set[str],
        koa_apps: set[str],
        koa_routers: set[str],
        koa_prefixes: dict[str, str],
    ) -> None:
        for n in self._walk(root):
            if n.type == "variable_declarator":
                pattern, value = n.child_by_field_name("name"), n.child_by_field_name("value")
                if pattern is None or value is None or pattern.type != "identifier" or _text(pattern) in imports.map:
                    continue
                if value.type == "await_expression" and value.named_children:
                    value = value.named_children[0]
                self._binding(_text(pattern), value, imports, apps, fastify_apps, koa_apps, koa_routers, koa_prefixes)
            elif n.type == "assignment_expression":
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                if left is not None and right is not None and left.type == "identifier" and _text(left) not in imports.map:
                    self._binding(_text(left), right, imports, apps, fastify_apps, koa_apps, koa_routers, koa_prefixes)

    @staticmethod
    def _record_base_url(
        imports: _Imports,
        name: str,
        node,
        callee: str,
        inherit_from: str | None = None,
    ) -> None:
        state, literal = _http_factory_base_url_state(node, callee)
        if state == "literal":
            resolved: str | None = literal or None
        elif state == "dynamic":
            resolved = None
        else:
            resolved = imports.base_urls.get(inherit_from) if inherit_from else None
        if name in imports.base_urls:
            if imports.base_urls[name] != resolved:
                imports.base_urls[name] = None
        else:
            imports.base_urls[name] = resolved

    def _binding(
        self,
        name: str,
        value,
        imports: _Imports,
        apps: set[str],
        fastify_apps: set[str],
        koa_apps: set[str],
        koa_routers: set[str],
        koa_prefixes: dict[str, str],
    ) -> None:
        if value.type == "call_expression":
            callee = imports.qualify(_dotted(value.child_by_field_name("function")) or "")
            if callee in {"express", "express.Router", "express.express", "express.default"} or callee.endswith("express.Router") \
                    or callee in {"Router", "express.Router()"}:
                apps.add(name)
                imports.base_urls[name] = None
            elif callee.startswith("express") and callee.split(".")[-1] == "Router":
                apps.add(name)
                imports.base_urls[name] = None
            elif callee in {"fastify", "fastify.default", "Fastify"}:
                fastify_apps.add(name)
                imports.base_urls[name] = None
            elif (inner := value.child_by_field_name("function")) is not None and inner.type == "call_expression" \
                    and _text(inner.child_by_field_name("function")) == "require":
                # `const app = require("fastify")()`: the instance is made in one step.
                required = _args(inner)
                if required and _string_value(required[0]) == "fastify":
                    fastify_apps.add(name)
                imports.base_urls[name] = None
            elif (req_callee := _require_member(value.child_by_field_name("function"))) is not None:
                if _http_factory_name(req_callee) not in _HTTP_NON_CLIENT_FACTORIES:
                    imports.instances[name] = req_callee + "()"
                    self._record_base_url(imports, name, value, req_callee)
                else:
                    imports.base_urls[name] = None
            elif (
                (raw_callee := _dotted(value.child_by_field_name("function")) or "")
                and (
                    imports.is_imported(raw_callee)
                    or (
                        raw_callee.split(".", 1)[0].rstrip("()[]") in imports.instances
                        and _is_http_factory_call([s.rstrip("()[]") for s in callee.split(".")])
                    )
                )
            ):
                # Only calls into an imported module or derived HTTP client instance.
                if _http_factory_name(callee) not in _HTTP_NON_CLIENT_FACTORIES:
                    imports.instances[name] = callee + "()"
                    head = raw_callee.split(".", 1)[0].rstrip("()[]")
                    inherit_from = head if head in imports.base_urls else None
                    self._record_base_url(imports, name, value, callee, inherit_from=inherit_from)
                else:
                    imports.base_urls[name] = None
            elif name in imports.base_urls:
                imports.base_urls[name] = None
        elif value.type == "new_expression":
            ctor_node = value.child_by_field_name("constructor")
            raw = _dotted(ctor_node) or ""
            req_ctor = _require_member(ctor_node)
            qualified = req_ctor if req_ctor is not None else imports.qualify(raw)
            if (req_ctor is not None or imports.is_imported(raw)) \
                    and _http_factory_name(qualified) not in _HTTP_NON_CLIENT_FACTORIES:
                imports.instances[name] = qualified + "()"
                self._record_base_url(imports, name, value, qualified)
            elif name in imports.base_urls:
                imports.base_urls[name] = None
            if qualified in _KOA_APP_CTORS:
                koa_apps.add(name)
            elif qualified in _KOA_ROUTER_CTORS:
                koa_routers.add(name)
                prefix = _koa_router_prefix(value)
                if prefix:
                    koa_prefixes[name] = prefix
        elif name in imports.base_urls:
            imports.base_urls[name] = None

    @staticmethod
    def _frameworks(imports: _Imports) -> set[str]:
        found = set()
        targets = set(imports.map.values())

        if any(t == "express" or t.startswith("express.") for t in targets):
            found.add("express")

        if any(t == "next" or t.startswith(("next/", "next.")) for t in targets):
            found.add("nextjs")

        if any(
            t == "@nestjs/common" or t.startswith("@nestjs/common.")
            for t in targets
        ):
            found.add("nestjs")

        if any(t == "fastify" or t.startswith("fastify.") for t in targets):
            found.add("fastify")

        if any(t in _KOA_APP_CTORS or t in _KOA_ROUTER_CTORS for t in targets):
            found.add("koa")

        return found

    # -- functions ----------------------------------------------------------

    def _top_level_functions(self, root, exports: dict[str, str]):
        """Yield (qualname, function node, declaration node for JSDoc)."""
        anon_default = 0
        for stmt in root.named_children:
            node = stmt
            exported = node.type == "export_statement"
            is_default = exported and any(c.type == "default" for c in node.children)
            if exported:
                decl = node.child_by_field_name("declaration")
                value = node.child_by_field_name("value")
                if decl is None and value is not None:
                    # export default <expr>
                    if value.type in _FUNCTION_TYPES:
                        anon_default += 1
                        exports["default"] = "default"
                        yield "default", value, stmt
                    elif value.type == "identifier":
                        exports["default"] = _text(value)
                    continue
                if decl is None:
                    # export { a, b as c }
                    clause = next((c for c in node.named_children if c.type == "export_clause"), None)
                    for spec in (clause.named_children if clause is not None else []):
                        name, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                        if name is not None:
                            exports[_text(alias or name)] = _text(name)
                    continue
                node = decl
            if node.type in ("function_declaration", "generator_function_declaration"):
                name = _text(node.child_by_field_name("name"))
                if exported:
                    exports["default" if is_default else name] = name
                yield name, node, stmt
            elif node.type in ("lexical_declaration", "variable_declaration"):
                for d in node.named_children:
                    if d.type != "variable_declarator":
                        continue
                    pattern, value = d.child_by_field_name("name"), d.child_by_field_name("value")
                    if pattern is None or value is None or pattern.type != "identifier":
                        continue
                    if value.type in _FUNCTION_TYPES:
                        name = _text(pattern)
                        if exported:
                            exports[name] = name
                        yield name, value, stmt
            elif node.type == "expression_statement":
                yield from self._commonjs_exports(node, exports)

    def _commonjs_exports(self, stmt, exports: dict[str, str]):
        expr = stmt.named_children[0] if stmt.named_children else None
        if expr is None or expr.type != "assignment_expression":
            return
        left = _dotted(expr.child_by_field_name("left")) or ""
        right = expr.child_by_field_name("right")
        if left == "module.exports":
            if right.type == "identifier":
                exports["default"] = _text(right)
            elif right.type == "object":
                for prop in right.named_children:
                    if prop.type == "shorthand_property_identifier":
                        exports[_text(prop)] = _text(prop)
                    elif prop.type == "pair":
                        key, value = _text(prop.child_by_field_name("key")).strip("'\""), prop.child_by_field_name("value")
                        if value.type == "identifier":
                            exports[key] = _text(value)
                        elif value.type in _FUNCTION_TYPES:
                            exports[key] = key
                            yield key, value, stmt
                    elif prop.type == "method_definition":
                        key = _text(prop.child_by_field_name("name"))
                        exports[key] = key
                        yield key, prop, stmt
            elif right.type in _FUNCTION_TYPES:
                exports["default"] = "default"
                yield "default", right, stmt
        elif left.startswith(("module.exports.", "exports.")):
            key = left.rsplit(".", 1)[-1]
            if right.type == "identifier":
                exports[key] = _text(right)
            elif right.type in _FUNCTION_TYPES:
                exports[key] = key
                yield key, right, stmt

    def _classes(self, root, exports: dict[str, str]):
        for stmt in root.named_children:
            node = stmt
            if node.type == "export_statement":
                decl = node.child_by_field_name("declaration")
                if decl is None:
                    continue
                if decl.type == "class_declaration":
                    name = _text(decl.child_by_field_name("name"))
                    exports["default" if any(c.type == "default" for c in node.children) else name] = name
                node = decl
            if node.type not in ("class_declaration", "abstract_class_declaration"):
                continue
            body = node.child_by_field_name("body")
            methods = []
            for m in (body.named_children if body is not None else []):
                if m.type == "method_definition":
                    methods.append((_text(m.child_by_field_name("name")), m))
            yield _text(node.child_by_field_name("name")), node, methods

    @staticmethod
    def _class_bases(cls_node, imports: _Imports) -> list[str]:
        heritage = next((c for c in cls_node.named_children if c.type == "class_heritage"), None)
        if heritage is None:
            return []
        out = []
        for c in heritage.named_children:
            target = c.named_children[0] if c.type == "extends_clause" and c.named_children else c
            name = _dotted(target)
            if name:
                out.append(imports.qualify(name))
        return out

    def _function(self, qualname: str, fn, decl, imports: _Imports, skip: set) -> Function:
        params = _params(fn)
        req_names = {p.name for p in params[:1] if p.name in _REQ_NAMES}
        scanner = _FunctionScanner(imports, skip, req_names)
        body = fn.child_by_field_name("body")
        if body is not None:
            scanner.scan(body)
        signature_names = {p.name for p in params}
        extra = [p for n, p in sorted(scanner.params.items()) if n not in signature_names]
        return Function(
            qualname=qualname,
            line=_line(fn),
            end_line=fn.end_point[0] + 1,
            params=params + extra,
            calls=sorted(scanner.calls),
            side_effects=sorted(scanner.effects, key=lambda e: (e.line, e.kind, e.call)),
            docstring=_first_line_of_jsdoc(decl),
            is_async=_is_async(fn),
            http_methods=scanner.http_methods(),
            call_sites=dict(sorted(scanner.call_sites.items())),
            method_branches=sorted(scanner.branches, key=lambda b: (b.start, b.method)),
        )

    def _nestjs_global_prefixes(
        self, root, imports: _Imports
    ) -> list[NestJSGlobalPrefix]:
        """Detect static NestJS global prefixes and excluded routes."""

        app_instances = set()
        configs = []

        http_methods = {
            "GET",
            "POST",
            "PUT",
            "DELETE",
            "PATCH",
            "OPTIONS",
            "HEAD",
            "ALL",
        }

        def static_string(node):
            if node is None:
                return None

            if node.type == "string":
                return _string_value(node)

            if node.type == "template_string":
                if any(
                    child.type == "template_substitution"
                    for child in node.named_children
                ):
                    return None

                return _string_value(node)

            return None

        def property_name(pair):
            key = pair.child_by_field_name("key")

            if key is None or key.type == "computed_property_name":
                return None

            if key.type == "string":
                return _string_value(key)

            if key.type in {"property_identifier", "identifier"}:
                return _text(key)

            return None

        def parse_exclusions(options):
            excluded = []
            seen_exclude = False

            for child in options.named_children:
                if child.type == "comment":
                    continue

                if child.type != "pair":
                    return None

                name = property_name(child)

                if name is None:
                    return None

                if name != "exclude":
                    continue

                if seen_exclude:
                    return None

                seen_exclude = True
                value = child.child_by_field_name("value")

                if value is None or value.type != "array":
                    return None

                for item in value.named_children:
                    if item.type == "comment":
                        continue

                    # String exclusion: applies to every HTTP method.
                    if item.type == "string":
                        path = static_string(item)

                        if path is None or _NEST_EXCLUDE_PATTERN.search(path):
                            return None

                        excluded.append((path, None))
                        continue

                    # Object exclusion: path plus optional method.
                    if item.type != "object":
                        return None

                    path = None
                    method = None
                    seen_path = False
                    seen_method = False

                    for prop in item.named_children:
                        if prop.type == "comment":
                            continue

                        if prop.type != "pair":
                            return None

                        prop_name = property_name(prop)
                        prop_value = prop.child_by_field_name("value")

                        if prop_name == "path":
                            if seen_path:
                                return None

                            seen_path = True
                            path = static_string(prop_value)

                        elif prop_name == "method":
                            if seen_method:
                                return None

                            seen_method = True

                            method = static_string(prop_value)

                            if method is not None:
                                method = method.upper()
                            else:
                                qualified = imports.qualify(
                                    _dotted(prop_value) or ""
                                )
                                method = qualified.rsplit(".", 1)[-1]

                            if method not in http_methods:
                                return None

                    if not seen_path or path is None or _NEST_EXCLUDE_PATTERN.search(path):
                        return None

                    excluded.append((path, method))

            return excluded

        # Find variables initialized with NestFactory.create().
        for node in self._walk(root):
            if node.type != "variable_declarator":
                continue

            name_node = node.child_by_field_name("name")
            value = node.child_by_field_name("value")

            if (
                name_node is None
                or name_node.type != "identifier"
                or value is None
            ):
                continue

            if value.type == "await_expression" and value.named_children:
                value = value.named_children[0]

            if value.type != "call_expression":
                continue

            function = value.child_by_field_name("function")
            qualified = imports.qualify(_dotted(function) or "")

            if qualified == "@nestjs/core.NestFactory.create":
                app_instances.add(_text(name_node))

        # Find setGlobalPrefix() calls on those application instances.
        for node in self._walk(root):
            if node.type != "call_expression":
                continue

            function = node.child_by_field_name("function")
            name = _dotted(function)

            if not name or "." not in name:
                continue

            receiver, method = name.rsplit(".", 1)

            if receiver not in app_instances or method != "setGlobalPrefix":
                continue

            args = _args(node)

            if not args:
                configs.append(
                    NestJSGlobalPrefix(prefix=None, valid=False)
                )
                continue

            # The prefix must be statically known.
            prefix = static_string(args[0])

            if prefix is None:
                configs.append(
                    NestJSGlobalPrefix(prefix=None, valid=False)
                )
                continue

            # Only the prefix and options arguments are supported.
            if len(args) > 2:
                configs.append(
                    NestJSGlobalPrefix(prefix=prefix, valid=False)
                )
                continue

            excluded = []

            if len(args) == 2:
                options = args[1]

                if options.type != "object":
                    configs.append(
                        NestJSGlobalPrefix(prefix=prefix, valid=False)
                    )
                    continue

                excluded = parse_exclusions(options)

                # Do not guess when exclusions are dynamic or unsupported.
                if excluded is None:
                    configs.append(
                        NestJSGlobalPrefix(prefix=prefix, valid=False)
                    )
                    continue

            configs.append(
                NestJSGlobalPrefix(
                    prefix=prefix,
                    excluded_routes=excluded,
                    valid=True,
                )
            )

        return configs


    def _nestjs_entry_points(self, root, rel: str, imports: _Imports) -> list[EntryPoint]:
        """Detect NestJS controller methods decorated with HTTP route decorators."""
        eps = []

        http_decorators = {
            "Get": "GET",
            "Post": "POST",
            "Put": "PUT",
            "Patch": "PATCH",
            "Delete": "DELETE",
            "Head": "HEAD",
            "Options": "OPTIONS",
            "All": "ANY",
        }

        def decorator_info(decorator):
            expression = decorator.named_children[0] if decorator.named_children else None
            if expression is None:
                return None

            if expression.type == "call_expression":
                name = _dotted(expression.child_by_field_name("function"))
                args = _args(expression)
            else:
                name = _dotted(expression)
                args = []

            if not name:
                return None

            qualified = imports.qualify(name)
            if not qualified.startswith("@nestjs/common."):
                return None

            return qualified.rsplit(".", 1)[-1], args

        def guard_expression(node):
            if node.type == "call_expression":
                function = node.child_by_field_name("function")
                name = _dotted(function)
                if not name:
                    return None
                arguments = node.child_by_field_name("arguments")
                return imports.qualify(name) + (_text(arguments) if arguments is not None else "()")

            name = _dotted(node)
            return imports.qualify(name) if name else None

        def guard_metadata(decorators):
            guards = []
            for decorator in decorators:
                info = decorator_info(decorator)
                if info is None or info[0] != "UseGuards":
                    continue
                for argument in info[1]:
                    guard = guard_expression(argument)
                    if guard and guard not in guards:
                        guards.append(guard)
            return guards

        def parameter_info(method_node):
            """Extract HTTP input parameters from NestJS parameter decorators."""
            params_node = method_node.child_by_field_name("parameters")
            if params_node is None:
                return []

            locations = {
                "Param": "path",
                "Query": "query",
                "Body": "body",
            }

            out = []

            for parameter in params_node.named_children:
                if parameter.type not in (
                    "required_parameter",
                    "optional_parameter",
                ):
                    continue

                pattern = parameter.child_by_field_name("pattern")
                if pattern is None:
                    continue

                annotation = parameter.child_by_field_name("type")
                type_name = (
                    _text(annotation).lstrip(":").strip()
                    if annotation is not None
                    else None
                )

                required = (
                    parameter.type == "required_parameter"
                    and parameter.child_by_field_name("value") is None
                )

                for decorator in parameter.named_children:
                    if decorator.type != "decorator":
                        continue

                    info = decorator_info(decorator)
                    if info is None:
                        continue

                    decorator_name, args = info
                    location = locations.get(decorator_name)

                    if location is None:
                        continue

                    # Use the decorator's literal property name when provided.
                    # Otherwise, fall back to the parameter's identifier.
                    name = _string_value(args[0]) if args else None
                    if name is None:
                        name = _text(pattern)

                    out.append(
                        Param(
                            name=name,
                            type=type_name,
                            required=required,
                            location=location,
                        )
                    )
                    break

            return out

        for stmt in root.named_children:
            declaration = (
                stmt.child_by_field_name("declaration")
                if stmt.type == "export_statement"
                else stmt
            )

            if declaration is None or declaration.type not in (
                "class_declaration",
                "abstract_class_declaration",
            ):
                continue

            class_name = _text(declaration.child_by_field_name("name"))
            if not class_name:
                continue

            class_decorators = [
                child for child in stmt.named_children
                if child.type == "decorator"
            ]
            class_decorators.extend(
                child for child in declaration.named_children
                if child.type == "decorator"
            )

            controller_prefix = None

            for decorator in class_decorators:
                info = decorator_info(decorator)
                if info is None or info[0] != "Controller":
                    continue

                args = info[1]

                if args and args[0].type == "object":
                    controller_prefix = _controller_options_path(args[0])
                    if controller_prefix is None:
                        break
                elif args:
                    controller_prefix = _string_value(args[0])
                    if controller_prefix is None:
                        break
                else:
                    controller_prefix = ""

                break

            if controller_prefix is None:
                continue

            controller_guards = guard_metadata(class_decorators)
            class_body = declaration.child_by_field_name("body")
            if class_body is None:
                continue

            pending_decorators = []

            for child in class_body.named_children:
                if child.type == "decorator":
                    pending_decorators.append(child)
                    continue

                if child.type == "comment":
                    continue

                if child.type != "method_definition":
                    pending_decorators = []
                    continue

                method_decorators = pending_decorators
                pending_decorators = []

                method_name_node = child.child_by_field_name("name")
                if method_name_node is None:
                    continue

                method_name = _text(method_name_node)

                for decorator in method_decorators:
                    info = decorator_info(decorator)
                    if info is None:
                        continue

                    decorator_name, args = info
                    method = http_decorators.get(decorator_name)

                    if method is None:
                        continue

                    raw_path = _string_value(args[0]) if args else ""

                    if raw_path is None:
                        continue

                    prefix = _express_path(controller_prefix) if controller_prefix else ""
                    suffix = _express_path(raw_path) if raw_path else ""

                    if prefix and suffix:
                        path = prefix.rstrip("/") + suffix
                    else:
                        path = prefix or suffix or "/"

                    handler = f"{rel}::{class_name}.{method_name}"

                    eps.append(
                        EntryPoint(
                            kind="http_route",
                            framework="nestjs",
                            handler=handler,
                            file=rel,
                            line=_line(decorator),
                            name=f"{method} {path}",
                            method=method,
                            path=path,
                            params=parameter_info(child),
                            middleware=list(
                                dict.fromkeys(
                                    [*controller_guards, *guard_metadata(method_decorators)]
                                )
                            ),
                        )
                    )
                    break

        return eps

    # -- entry points -------------------------------------------------------

    def _handler_ref(self, node, rel: str, imports: _Imports, label: str, handlers, inline_nodes) -> str | None:
        if node is None:
            return None
        if node.type in _FUNCTION_TYPES:
            key = (node.start_byte, node.end_byte)
            handlers.setdefault(key, label)
            inline_nodes[key] = node
            return f"{rel}::{handlers[key]}"
        name = _dotted(node)
        if not name or "()" in name:
            return None
        qualified = imports.qualify(name)
        if qualified == name and "." not in name:
            return f"{rel}::{name}"
        return qualified

    @staticmethod
    def _looks_like_handler(node, imports: _Imports) -> bool:
        """For a receiver matched only by its name: is the last argument really a
        request handler (a 2+-param function, or a function from a local module)?"""
        if node.type in _FUNCTION_TYPES:
            return len(_params(node)) >= 2
        name = _dotted(node)
        if not name or "()" in name:
            return False
        qualified = imports.qualify(name)
        return any(qualified.startswith(m + ".") or qualified == m for m in imports.local_modules)

    def _call_entry_points(
        self,
        root,
        rel,
        imports,
        apps,
        fastify_apps,
        koa_apps,
        koa_routers,
        koa_prefixes,
        handlers,
        inline_nodes,
    ):
        eps: list[EntryPoint] = []
        mounts: list[Mount] = []
        stack = [root]
        while stack:
            n = stack.pop()
            stack.extend(n.children)
            if n.type == "new_expression":
                ctor = imports.qualify(_dotted(n.child_by_field_name("constructor")) or "")
                args = _args(n)
                if ctor.endswith("Worker") and ctor.startswith("bullmq") and len(args) >= 2:
                    queue = _string_value(args[0]) or "queue"
                    ref = self._handler_ref(args[1], rel, imports, f"<worker {queue}>", handlers, inline_nodes)
                    if ref:
                        eps.append(EntryPoint(kind="message_handler", framework="bullmq", handler=ref, file=rel,
                                              line=_line(n), name=f"worker {queue}"))
                continue
            if n.type != "call_expression":
                continue
            fn = n.child_by_field_name("function")
            if fn is None or fn.type != "member_expression":
                continue
            obj = fn.child_by_field_name("object")
            prop = _text(fn.child_by_field_name("property"))
            args = _args(n)
            obj_name = _dotted(obj) or ""
            qualified_obj = imports.qualify(obj_name)
            is_fastify = obj_name in fastify_apps or obj_name == "fastify"
            is_koa = obj_name in koa_apps or obj_name in koa_routers

            # express: app.get("/p", mw, handler) / router.route("/p").get(handler)
            # fastify: fastify.get("/p", handler) on an instance, same verb shape
            # koa: router.get("/p", handler) on a `new Router()` / `new Koa()` app
            if prop in _ROUTER_METHODS and args:
                raw = _string_value(args[0])
                route_obj = obj.type == "identifier" and (
                    obj_name in apps or is_fastify or is_koa or _ROUTER_NAME_RE.match(obj_name)
                )
                if raw is None and obj.type == "call_expression":
                    # router.route("/p").get(h).post(h): walk back to the .route() call.
                    handler_args = []
                    inner = obj
                    while inner is not None and inner.type == "call_expression":
                        inner_fn = inner.child_by_field_name("function")
                        if inner_fn is None or inner_fn.type != "member_expression":
                            break
                        inner_prop = _text(inner_fn.child_by_field_name("property"))
                        if inner_prop == "route":
                            inner_args = _args(inner)
                            raw = _string_value(inner_args[0]) if inner_args else None
                            handler_args = args
                            route_obj = raw is not None
                            break
                        inner = inner_fn.child_by_field_name("object") if inner_prop in _ROUTER_METHODS else None
                else:
                    handler_args = args[1:]
                if route_obj and obj_name not in apps and not is_fastify and not is_koa \
                        and handler_args and not self._looks_like_handler(handler_args[-1], imports):
                    route_obj = False  # e.g. an axios instance named `api`: api.post("/x", data)
                if route_obj and raw is not None and handler_args and (raw.startswith("/") or raw == "*"):
                    method = prop.upper() if prop != "all" else "ANY"
                    path = _express_path(raw)
                    if is_koa:
                        prefix = koa_prefixes.get(obj_name)
                        if prefix:
                            path = _join_koa_prefix(prefix, path)
                    ref = self._handler_ref(handler_args[-1], rel, imports, f"<{method} {path}>", handlers, inline_nodes)
                    middleware = [imports.qualify(d) for d in (_dotted(a) for a in handler_args[:-1]) if d]
                    if ref:
                        framework = "fastify" if is_fastify else ("koa" if is_koa else "express")
                        eps.append(EntryPoint(kind="http_route", framework=framework,
                                              handler=ref, file=rel, line=_line(n), name=f"{method} {path}",
                                              method=method, path=path, middleware=middleware))
                    continue

            # fastify: fastify.route({ method: "GET", url: "/p", handler })
            if prop == "route" and is_fastify and args and args[0].type == "object":
                options: dict[str, object] = {}
                for pair in args[0].named_children:
                    if pair.type != "pair":
                        continue
                    key_node = pair.child_by_field_name("key")
                    key = _string_value(key_node) if key_node is not None and key_node.type == "string" else _text(key_node)
                    options[key] = pair.child_by_field_name("value")
                method = _string_value(options["method"]) if options.get("method") is not None else None
                url = _string_value(options.get("url")) if options.get("url") is not None else None
                handler_node = options.get("handler")
                if method and url and url.startswith("/") and handler_node is not None:
                    method = method.upper()
                    path = _express_path(url)
                    ref = self._handler_ref(handler_node, rel, imports, f"<{method} {path}>", handlers, inline_nodes)
                    if ref:
                        eps.append(EntryPoint(kind="http_route", framework="fastify", handler=ref, file=rel,
                                              line=_line(n), name=f"{method} {path}", method=method, path=path))
                continue

            # fastify mount: fastify.register(plugin, { prefix: "/api" })
            if prop == "register" and is_fastify and args:
                prefix = None
                if len(args) >= 2 and args[1].type == "object":
                    for pair in args[1].named_children:
                        if pair.type != "pair":
                            continue
                        key_node = pair.child_by_field_name("key")
                        key = _string_value(key_node) if key_node is not None and key_node.type == "string" else _text(key_node)
                        if key == "prefix":
                            prefix = _string_value(pair.child_by_field_name("value"))
                if prefix:
                    target_node = args[0]
                    target = None
                    if target_node.type == "identifier":
                        target = imports.map.get(_text(target_node))
                    elif target_node.type == "call_expression" and _text(target_node.child_by_field_name("function")) == "require":
                        spec_args = _args(target_node)
                        spec = _string_value(spec_args[0]) if spec_args else None
                        target = resolve_specifier(spec, rel) if spec and spec.startswith(".") else None
                    if target and target.endswith(".default"):
                        target = target[: -len(".default")]
                    if target and target in imports.local_modules:
                        mounts.append(Mount(framework="fastify", prefix=prefix, target=target, file=rel, line=_line(n)))
                continue

            # express mount: app.use("/api", router) / app.use("/api", require("./r"))
            if prop == "use" and len(args) >= 2 and (obj_name in apps or _ROUTER_NAME_RE.match(obj_name or "")):
                prefix = _string_value(args[0])
                if prefix is not None:
                    for target_node in args[1:]:
                        target = None
                        if target_node.type == "identifier":
                            target = imports.map.get(_text(target_node))
                        elif target_node.type == "call_expression" and _text(target_node.child_by_field_name("function")) == "require":
                            spec = _string_value(_args(target_node)[0]) if _args(target_node) else None
                            target = resolve_specifier(spec, rel) if spec and spec.startswith(".") else None
                        if target and target.endswith(".default"):
                            target = target[: -len(".default")]
                        if target and (target in imports.local_modules):
                            mounts.append(Mount(framework="express", prefix=prefix, target=target, file=rel, line=_line(n)))
                continue

            # node-cron: cron.schedule("0 9 * * *", fn) / node-schedule: schedule.scheduleJob(spec, fn)
            if (prop == "schedule" and qualified_obj.startswith("node-cron")) or (prop == "scheduleJob" and qualified_obj.startswith("node-schedule")):
                if len(args) >= 2:
                    spec = _string_value(args[0]) or ""
                    ref = self._handler_ref(args[-1], rel, imports, f"<cron {spec}>", handlers, inline_nodes)
                    if ref:
                        eps.append(EntryPoint(kind="scheduled_job", framework=qualified_obj.split(".")[0], handler=ref,
                                              file=rel, line=_line(n), name=f"job {spec}".strip()))
                continue

            # commander: program.command("name").action(fn)
            if prop == "action" and obj is not None and obj.type == "call_expression" and args:
                cmd_fn = obj.child_by_field_name("function")
                while cmd_fn is not None and cmd_fn.type == "member_expression" and _text(cmd_fn.child_by_field_name("property")) != "command":
                    inner = cmd_fn.child_by_field_name("object")
                    cmd_fn = inner.child_by_field_name("function") if inner is not None and inner.type == "call_expression" else None
                if cmd_fn is not None and cmd_fn.type == "member_expression":
                    call = cmd_fn.parent
                    cmd_args = _args(call)
                    cmd = (_string_value(cmd_args[0]) if cmd_args else None) or "command"
                    cmd = cmd.split()[0]
                    ref = self._handler_ref(args[0], rel, imports, f"<cli {cmd}>", handlers, inline_nodes)
                    if ref:
                        eps.append(EntryPoint(kind="cli_command", framework="commander", handler=ref, file=rel,
                                              line=_line(n), name=f"cli {cmd}"))
                continue

            # amqplib: channel.consume("queue", fn)
            if prop == "consume" and len(args) >= 2 and re.search(r"channel|ch$", obj_name, re.I):
                queue = _string_value(args[0]) or "queue"
                ref = self._handler_ref(args[1], rel, imports, f"<consumer {queue}>", handlers, inline_nodes)
                if ref:
                    eps.append(EntryPoint(kind="message_handler", framework="amqplib", handler=ref, file=rel,
                                          line=_line(n), name=f"consumer {queue}"))
                continue

            # kafkajs: consumer.run({ eachMessage: fn })
            if prop == "run" and args and args[0].type == "object" and re.search(r"consumer", obj_name, re.I):
                for pair in args[0].named_children:
                    if pair.type == "pair" and _text(pair.child_by_field_name("key")) in {"eachMessage", "eachBatch"}:
                        ref = self._handler_ref(pair.child_by_field_name("value"), rel, imports, "<kafka consumer>", handlers, inline_nodes)
                        if ref:
                            eps.append(EntryPoint(kind="message_handler", framework="kafkajs", handler=ref, file=rel,
                                                  line=_line(n), name="consumer kafka"))
        return eps, mounts

    def _next_entry_points(self, rel: str, module: Module) -> list[EntryPoint]:
        route = next_route_path(rel)
        if route is None:
            return []
        kind, path = route
        funcs = {f.qualname: f for f in module.functions}
        eps = []
        if kind == "pages":
            target = module.exports.get("default")
            func = funcs.get(target or "")
            if func is None:
                return []
            for method in func.http_methods or ["ANY"]:
                eps.append(EntryPoint(kind="http_route", framework="nextjs", handler=f"{rel}::{func.qualname}", file=rel,
                                      line=func.line, name=f"{method} {path}", method=method, path=path))
        else:
            for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
                local = module.exports.get(method)
                func = funcs.get(local or "")
                if func is None:
                    continue
                eps.append(EntryPoint(kind="http_route", framework="nextjs", handler=f"{rel}::{func.qualname}", file=rel,
                                      line=func.line, name=f"{method} {path}", method=method, path=path))
        return eps

    def _server_action_entry_points(self, root, rel: str, module: Module) -> list[EntryPoint]:
        """One `POST` entry point per exported async function in a `"use server"` module.

        A server action has no URL of its own -- the client calls the function
        by reference -- so `path` stays unset rather than inventing an endpoint
        `generate` would try to wire; the module is still carried by `file` and
        by the `<file>::<qualname>` handler. Route files already yield one entry
        point per exported method, so they are left to `_next_entry_points`.
        """
        if not use_server_directive(root) or next_route_path(rel) is not None:
            return []
        funcs = {f.qualname: f for f in module.functions}
        eps = []
        for local in sorted(set(module.exports.values())):
            func = funcs.get(local)
            if func is None or not func.is_async:
                continue
            label = func.qualname or local  # `export default async function () {}` has no name
            eps.append(EntryPoint(kind="http_route", framework="nextjs", handler=f"{rel}::{func.qualname}",
                                  file=rel, line=func.line, name=f"POST action {label}", method="POST"))
        return eps
