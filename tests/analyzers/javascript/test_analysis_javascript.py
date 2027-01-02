from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers.javascript import analyzer as javascript
from legacy2mcp.analysis.analyzers.javascript.analyzer import next_route_path, resolve_specifier
from legacy2mcp.analysis.risk.rules import is_authenticated
from legacy2mcp.analysis.walk import SourceFile

pytestmark = pytest.mark.skipif(not javascript.available(), reason="tree-sitter not installed")


def _analyze(rel: str, code: str):
    lang = "typescript" if rel.endswith((".ts", ".tsx")) else "javascript"
    analyzer = javascript.JavaScriptAnalyzer()
    return analyzer.analyze(SourceFile(path=Path(rel), rel=rel, language=lang), textwrap.dedent(code))


def _func(result, qualname):
    return next(f for f in result.module.functions if f.qualname == qualname)


def _effects(result, qualname):
    return [(e.kind, e.op, e.detail) for e in _func(result, qualname).side_effects]


def _nest_route_metadata(result):
    return sorted(
        (
            entry.method,
            entry.path,
            entry.middleware,
            is_authenticated(entry, False),
        )
        for entry in result.entry_points
    )


def test_specifier_and_next_paths():
    assert resolve_specifier("./pay.js", "src/routes/x.js") == "src/routes/pay"
    assert resolve_specifier("../db", "src/routes/x.js") == "src/db"
    assert resolve_specifier("stripe", "src/a.js") == "stripe"
    assert next_route_path("pages/api/orders/[id].ts") == ("pages", "/api/orders/{id}")
    assert next_route_path("src/pages/api/index.ts") == ("pages", "/api")
    assert next_route_path("app/(shop)/api/cart/[...slug]/route.ts") == ("app", "/api/cart/{slug}")
    assert next_route_path("app/about/page.tsx") is None


def test_es_and_commonjs_imports_and_exports():
    result = _analyze("src/a.js", """
        import axios from "axios";
        import def, { b as c } from "./b";
        import * as ns from "../lib/ns";
        const { Pool } = require("pg");
        const d = require("./d");
        export function one() {}
        export const two = () => {};
        function three() {}
        export default three;
    """)
    assert result.module.imports == {
        "Pool": "pg.Pool", "axios": "axios", "c": "src/b.b", "d": "src/d", "def": "src/b.default", "ns": "lib/ns",
    }
    assert result.module.exports == {"default": "three", "one": "one", "two": "two"}
    assert [f.qualname for f in result.module.functions] == ["one", "two", "three"]


def test_module_exports_object_and_assignments():
    result = _analyze("svc.js", """
        function a() {}
        const b = async () => {};
        module.exports = { a, renamed: b, inline() {} };
        exports.extra = function () {};
    """)
    assert result.module.exports == {"a": "a", "extra": "extra", "inline": "inline", "renamed": "b"}


def test_side_effects():
    result = _analyze("svc.js", """
        const Stripe = require("stripe");
        const axios = require("axios");
        const fs = require("fs");
        const jwt = require("jsonwebtoken");
        const stripe = new Stripe("k");
        async function f(db, prisma) {
          await fetch("https://api.example.com/x");
          await fetch("https://api.example.com/y", { method: "POST" });
          await axios.get("https://a.example.com");
          await stripe.refunds.create({});
          await stripe.customers.retrieve("c");
          await db.query("UPDATE accounts SET x = 1");
          await prisma.user.findMany();
          await prisma.user.delete({});
          await Order.findById(1);
          await Order.create({});
          Object.create(null);
          fs.writeFileSync("out.txt", "x");
          jwt.sign({}, "s");
          await queue.add("job", {});
        }
    """)
    assert _effects(result, "f") == [
        ("http_out", "read", "https://api.example.com/x"),
        ("http_out", "write", "https://api.example.com/y"),
        ("http_out", "read", "https://a.example.com"),
        ("payment", "write", "stripe"),
        ("payment", "read", "stripe"),
        ("db", "write", "accounts"),
        ("db", "read", "user"),
        ("db", "write", "user"),
        ("db", "read", "Order"),
        ("db", "write", "Order"),
        ("file", "write", "out.txt"),
        ("auth", "write", ""),
        ("queue", "write", "queue"),
    ]


@pytest.mark.parametrize("call", [
    'db.exec("DELETE FROM orders")',                            # better-sqlite3, sqlite3
    'db.each("DELETE FROM orders")',
    'knex.raw("DELETE FROM orders")',
    'db.none("DELETE FROM orders")',                            # pg-promise
    'db.oneOrNone("DELETE FROM orders RETURNING id")',
    't.none("DELETE FROM orders")',                             # inside db.tx(t => ...)
    'sequelize.query("DELETE FROM orders")',
    'this.dataSource.query("DELETE FROM orders")',              # TypeORM
    'manager.query("DELETE FROM orders")',
    'pool.request().batch("DELETE FROM orders")',               # mssql
    'sql`DELETE FROM orders WHERE id = ${id}`',                 # postgres.js, Neon, Vercel
    'sql<Order[]>`DELETE FROM orders RETURNING *`',
    'prisma.$queryRaw`DELETE FROM orders RETURNING id`',
    'prisma.$queryRaw<Order[]>`DELETE FROM orders RETURNING id`',
    'tx.$executeRaw`DELETE FROM orders`',
    'prisma.$queryRawUnsafe("DELETE FROM orders RETURNING id")',
])
def test_raw_sql_writes_are_seen_whatever_the_library(call):
    result = _analyze("svc.ts", f"async function f(db, id) {{ await {call}; }}")
    effects = _func(result, "f").side_effects
    assert [(e.kind, e.op, e.detail, e.verb) for e in effects] == [("db", "write", "orders", "DELETE")]


@pytest.mark.parametrize("call", [
    'db.all("SELECT * FROM orders")',
    'db.any("SELECT * FROM orders")',
    'knex.raw("SELECT * FROM orders")',
    'sequelize.query("SELECT * FROM orders")',
    'sql`SELECT * FROM orders WHERE id = ${id}`',
    'prisma.$queryRaw`SELECT * FROM orders`',
])
def test_raw_sql_reads_stay_reads(call):
    result = _analyze("svc.ts", f"async function f(db, id) {{ await {call}; }}")
    assert _effects(result, "f") == [("db", "read", "orders")]


@pytest.mark.parametrize("call", [
    "db.exec(statement)",
    "db.run(statement)",
    "db.prepare(statement).run(id)",
    "env.DB.prepare(statement).run()",
    'db.run("DELETE FROM orders WHERE id = " + id)',
    "db.exec(`${statement}`)",
    "knex.raw(statement)",
    "sequelize.query(statement)",
])
def test_raw_sql_that_is_not_a_literal_is_unknown(call):
    result = _analyze("svc.js", f"async function f(db, env, id, statement) {{ await {call}; }}")
    assert [(e.kind, e.op) for e in _func(result, "f").side_effects] == [("db", "unknown")]


def test_a_prepared_statement_keeps_the_effect_of_its_sql():
    result = _analyze("svc.js", """
        function f(db, id) { db.prepare("DELETE FROM orders WHERE id = ?").run(id); }
    """)
    assert _effects(result, "f") == [("db", "write", "orders")]


@pytest.mark.parametrize("call", [
    "DB_URL_RE.exec(line)",
    "/delete from/.exec(line)",
    "dockerClient.run(image)",
    "db.run(() => next())",
    "db.get(key)",
    'db.exec("PRAGMA journal_mode = WAL")',
    "Order.find().exec()",
    'search.query("create account")',
    'list.none("delete")',
    "gql`query { orders { id } }`",
    "graphql`mutation { deleteOrder }`",
    "html`Delete from cart`",
    "sql`count(*)`",
])
def test_calls_that_only_look_like_raw_sql_have_no_sql_effect(call):
    result = _analyze("svc.js", f"function f(db, line, image, key) {{ return {call}; }}")
    assert not [e for e in _func(result, "f").side_effects if e.op != "read"]


@pytest.mark.parametrize("call, verb", [
    # Drizzle
    ("db.delete(schema.orders).where(eq(orders.id, id)).returning()", "delete"),
    ("db.delete(orders).where(eq(orders.id, id)).execute()", "delete"),
    ("db.insert(orders).values(row)", "insert"),
    ("db.update(orders).set(row).where(eq(orders.id, id))", "update"),
    ("db.with(old).delete(orders).where(eq(orders.id, id))", "delete"),
    ("this.db.delete(orders).returning()", "delete"),
    # Knex, with the write before or after the filter
    ('knex("orders").where({ id }).del()', "del"),
    ('knex("orders").del().where({ id })', "del"),
    ('knex("orders as o").update(row).where({ id })', "update"),
    ('knex("orders").where({ id }).increment("views", 1)', "increment"),
    ('trx("orders").where({ id }).delete()', "delete"),
    ('this.knex("orders").insert(row)', "insert"),
    ('knex.from("orders").where({ id }).del()', "del"),
    ('knex.insert(row).into("orders")', "insert"),
    # Kysely
    ('db.deleteFrom("orders").where("id", "=", id).execute()', "delete"),
    ('db.insertInto("orders").values(row).execute()', "insertInto"),
    # Supabase
    ('supabase.from("orders").delete().eq("id", id)', "delete"),
    ('supabaseAdmin.from("orders").insert(row).select()', "insert"),
])
def test_query_builder_writes_name_the_table(call, verb):
    result = _analyze("svc.ts", f"async function f(db, trx, id, row) {{ await {call}; }}")
    effects = _func(result, "f").side_effects
    assert [(e.kind, e.op, e.detail, e.verb) for e in effects] == [("db", "write", "orders", verb)]


@pytest.mark.parametrize("call, verb", [
    ("db.delete(orders)", "delete"),
    ("db.delete(orders).execute()", "delete"),
    ("db.insert(row)", "insert"),
])
def test_a_lone_argument_is_a_write_but_not_taken_for_a_table(call, verb):
    result = _analyze("svc.ts", f"async function f(db, row) {{ await {call}; }}")
    effects = _func(result, "f").side_effects
    assert [(e.kind, e.op, e.detail, e.verb) for e in effects] == [("db", "write", "", verb)]


def test_a_query_builder_write_inside_a_transaction_is_seen():
    result = _analyze("svc.ts", """
        async function f(db, id) {
          await db.transaction(async (tx) => { await tx.delete(orders).where(eq(orders.id, id)); });
        }
    """)
    assert _effects(result, "f") == [("db", "write", "orders")]


@pytest.mark.parametrize("call", [
    "db.select().from(orders).where(eq(orders.id, id))",
    'knex("orders").where({ id }).first()',
    'knex.select("*").from("orders")',
    'db.selectFrom("orders").selectAll().execute()',
    'supabase.from("orders").select("*")',
])
def test_query_builder_reads_stay_reads(call):
    result = _analyze("svc.ts", f"async function f(db, id) {{ await {call}; }}")
    assert _effects(result, "f") == [("db", "read", "orders")]


def test_a_knex_instance_with_another_name_is_a_query_builder():
    result = _analyze("svc.js", """
        const store = require("knex")({ client: "pg" });
        async function f(id) { await store("orders").del().where({ id }); }
    """)
    assert _effects(result, "f") == [("db", "write", "orders")]


@pytest.mark.parametrize("call", [
    "cache.delete(id)",
    "dbCache.delete(id)",
    "new Map().delete(id)",
    'hash.update("orders")',
    'Array.from("orders").map(String)',
    'supabase.storage.from("orders").list()',
    "db.update",
    "db.close()",
])
def test_calls_that_only_look_like_a_query_builder_have_no_effect(call):
    result = _analyze("svc.js", f"function f(db, id) {{ return {call}; }}")
    assert _effects(result, "f") == []


@pytest.mark.parametrize("params", ["(tx)", "tx", "(tx: Prisma.TransactionClient)", "(t)", "t"])
def test_a_prisma_write_inside_a_transaction_is_seen(params):
    client = "tx" if "tx" in params else "t"
    result = _analyze("svc.ts", f"""
        async function f(id) {{
          await this.prisma.$transaction(async {params} => {{
            const order = await {client}.order.findUnique({{ where: {{ id }} }});
            if (order) await {client}.orderLine.deleteMany({{ where: {{ orderId: id }} }});
          }});
        }}
    """)
    assert _effects(result, "f") == [("db", "read", "order"), ("db", "write", "orderLine")]


@pytest.mark.parametrize("call, op", [
    ("tx.order.delete({ where: { id } })", "write"),  # a helper that is handed the transaction
    ("db.order.update({ where: { id }, data: row })", "write"),
    ("ctx.db.order.create({ data: row })", "write"),
    ("ctx.db.order.create(args)", "write"),
    ("prismaClient.order.upsert(args)", "write"),
    ("this.prismaService.order.deleteMany()", "write"),
    ("prisma.order.createManyAndReturn({ data: rows })", "write"),
    ("prisma.order.updateManyAndReturn({ data: row })", "write"),
    ("ctx.db.order.findMany()", "read"),
    ("db.order.count({ where: { id } })", "read"),
])
def test_a_prisma_client_with_another_name_is_seen(call, op):
    result = _analyze("svc.ts", f"async function f(ctx, db, tx, id, row, rows, args) {{ return {call}; }}")
    assert _effects(result, "f") == [("db", op, "order")]


@pytest.mark.parametrize("call", [
    'db.cache.delete("key")',
    "store.order.delete({ id })",
    "ctx.cache.delete(id)",
    "t.order.create({ id })",
    "items.map(async (t) => t.order.create({ id }))",
])
def test_calls_that_only_look_like_prisma_have_no_effect(call):
    result = _analyze("svc.ts", f"async function f(ctx, db, store, items, t, id) {{ return {call}; }}")
    assert _effects(result, "f") == []


@pytest.mark.parametrize("call, op, collection, verb", [
    ('db.collection("orders").deleteMany({ id })', "write", "orders", "deleteMany"),
    ('client.db("shop").collection<Order>("orders").insertOne(row)', "write", "orders", "insertOne"),
    ('(await connect()).collection("orders").updateOne({ id }, row)', "write", "orders", "updateOne"),
    ('db.collection("orders").drop()', "write", "orders", "drop"),
    ('db.collection("orders").createIndex({ id: 1 })', "write", "orders", "createIndex"),
    ("db.collection(name).deleteOne({ id })", "write", "", "deleteOne"),
    ("db.dropDatabase()", "write", "", "drop"),
    ('db.dropCollection("orders")', "write", "orders", "drop"),
    ("collections.orders.replaceOne({ id }, row)", "write", "orders", "replaceOne"),
    ("this.deleteMany({ id })", "write", "", "deleteMany"),
    ('db.collection("orders").find({ id }).sort({ id: 1 }).toArray()', "read", "orders", "find"),
    ('db.collection("orders").countDocuments()', "read", "orders", "countDocuments"),
    # $out and $merge write the result of an aggregation to a collection
    ('db.collection("orders").aggregate([{ $match: { id } }, { $out: "old" }])', "write", "orders", "aggregate"),
    ('db.collection("orders").aggregate([{ "$merge": { into: "old" } }])', "write", "orders", "aggregate"),
    ('db.collection("orders").aggregate([{ $set: { a: { $mergeObjects: ["$b"] } } }])', "read", "orders", "aggregate"),
    # Mongoose
    ("Order.find({ id }).deleteMany()", "write", "Order", "deleteMany"),
    ("Order.replaceOne({ id }, row)", "write", "Order", "replaceOne"),
    ("order.deleteOne()", "write", "order", "deleteOne"),
])
def test_mongodb_calls_name_the_collection(call, op, collection, verb):
    result = _analyze("svc.ts", f"async function f(client, db, collections, order, id, name, row) {{ return {call}; }}")
    effects = _func(result, "f").side_effects
    assert [(e.kind, e.op, e.detail, e.verb) for e in effects] == [("db", op, collection, verb)]


def test_a_mongodb_collection_is_followed_through_a_variable():
    result = _analyze("svc.js", """
        const orders = db.collection("orders");
        let users;
        async function connect() { users = (await client.connect()).db().collection("users"); }
        async function list() { return orders.find({}).toArray(); }
        async function purge(id) { const old = db.collection("archive"); await old.deleteOne({ id }); }
        async function user(id) { return users.findOne({ id }); }
        class Carts {
          constructor(db) { this.carts = db.collection("carts"); }
          async get(id) { return this.carts.findOne({ id }); }
        }
    """)
    assert _effects(result, "list") == [("db", "read", "orders")]
    assert _effects(result, "purge") == [("db", "write", "archive")]
    assert _effects(result, "user") == [("db", "read", "users")]
    assert _effects(result, "Carts.get") == [("db", "read", "carts")]


def test_a_collection_variable_is_only_known_where_it_is_declared():
    result = _analyze("svc.js", """
        async function a(db) { const items = db.collection("orders"); return items.find({}); }
        function b(items, query) { return items.find(query); }
    """)
    assert _effects(result, "a") == [("db", "read", "orders")]
    assert _effects(result, "b") == []


@pytest.mark.parametrize("call", [
    "rows.find((row) => row.id === id)",
    "rows.find(byId)",
    "file.rename(name)",
    "stream.drop(1)",
    "stats.aggregate(rows)",
    'cheerio("ul").find("li")',
    'db.collection("orders")',
    'db.collection("orders").find((row) => row.id === id)',
])
def test_calls_that_only_look_like_mongodb_have_no_effect(call):
    result = _analyze("svc.js", f"function f(db, rows, file, stream, stats, byId, id, name) {{ return {call}; }}")
    assert _effects(result, "f") == []


def test_payment_sdk_packages_are_side_effects():
    result = _analyze("pay.js", """
        const Mollie = require("@mollie/api-client");
        const Paddle = require("@paddle/paddle-node-sdk");
        const LS = require("@lemonsqueezy/lemonsqueezy.js");
        const mollie = Mollie({ apiKey: "k" });
        async function charge() {
          await mollie.payments.create({});
          await mollie.payments.get("tr");
          await Paddle.products.create({});
          await LS.checkouts.create({});
        }
    """)
    assert _effects(result, "charge") == [
        ("payment", "write", "mollie"),
        ("payment", "read", "mollie"),
        ("payment", "write", "paddle"),
        ("payment", "write", "lemonsqueezy"),
    ]


def test_chained_call_falls_back_to_inner_match():
    result = _analyze("q.js", """
        async function f(pool) {
          return (await pool.query("SELECT * FROM orders")).rows.map(r => r.id);
        }
    """)
    assert _effects(result, "f") == [("db", "read", "orders")]


def test_express_routes_mounts_and_middleware():
    result = _analyze("src/app.js", """
        const express = require("express");
        const users = require("./routes/users");
        const { auth } = require("./mw");
        const app = express();
        app.use("/api/users", users);
        app.get("/health", (req, res) => res.send("ok"));
        app.post("/items/:id", auth, async (req, res) => {
          const { qty } = req.body;
          res.json({ id: req.params.id, q: req.query.q });
        });
        app.route("/things/:id").put(auth, users.update).delete(users.remove);
    """)
    names = sorted((e.name, e.handler, tuple(e.middleware)) for e in result.entry_points)
    assert names == [
        ("DELETE /things/{id}", "src/routes/users.remove", ()),
        ("GET /health", "src/app.js::<GET /health>", ()),
        ("POST /items/{id}", "src/app.js::<POST /items/{id}>", ("src/mw.auth",)),
        ("PUT /things/{id}", "src/routes/users.update", ("src/mw.auth",)),
    ]
    assert [(m.prefix, m.target) for m in result.mounts] == [("/api/users", "src/routes/users")]
    handler = _func(result, "<POST /items/{id}>")
    assert sorted((p.name, p.location) for p in handler.params if p.location) == [
        ("id", "path"), ("q", "query"), ("qty", "body"),
    ]
    assert "express" in result.frameworks

def test_fastify_routes_route_options_and_register_prefix():
    result = _analyze("src/server.js", """
        const Fastify = require("fastify");
        const orders = require("./routes/orders");
        const app = Fastify({ logger: true });
        app.register(orders, { prefix: "/api" });
        app.get("/health", async () => ({ ok: true }));
        app.route({ method: "POST", url: "/events/:id", handler: async (request, reply) => {
          await db.save(request.body);
        } });
    """)
    routes = sorted((e.name, e.method, e.path, e.framework) for e in result.entry_points)
    assert routes == [
        ("GET /health", "GET", "/health", "fastify"),
        ("POST /events/{id}", "POST", "/events/{id}", "fastify"),
    ]
    assert [(m.prefix, m.target, m.framework) for m in result.mounts] == [("/api", "src/routes/orders", "fastify")]
    assert "fastify" in result.frameworks


def test_koa_routes_and_router_prefix():
    result = _analyze("src/server.js", """
        const Koa = require("koa");
        const Router = require("@koa/router");
        const app = new Koa();
        const router = new Router({ prefix: "/api" });
        router.get("/users", async (ctx) => {});
        router.post("/users", createUser);
        app.use(router.routes());
    """)
    assert sorted((e.name, e.method, e.path, e.framework) for e in result.entry_points) == [
        ("GET /api/users", "GET", "/api/users", "koa"),
        ("POST /api/users", "POST", "/api/users", "koa"),
    ]
    assert "koa" in result.frameworks


def test_koa_es_imports_without_prefix():
    result = _analyze("app.js", """
        import Koa from "koa";
        import Router from "@koa/router";
        const app = new Koa();
        const router = new Router();
        router.get("/health", async (ctx) => {});
        app.use(router.routes());
    """)
    assert [(e.name, e.framework) for e in result.entry_points] == [("GET /health", "koa")]
    assert "koa" in result.frameworks


def test_fastify_plugin_parameter_routes():
    result = _analyze("src/routes/orders.js", """
        module.exports = async function orders(fastify) {
          fastify.get("/orders/:id", async (request, reply) => request.params.id);
          fastify.delete("/orders/:id", async (request, reply) => {});
        };
    """)
    assert sorted((e.name, e.framework) for e in result.entry_points) == [
        ("DELETE /orders/{id}", "fastify"),
        ("GET /orders/{id}", "fastify"),
    ]
    assert "fastify" in result.frameworks


def test_nestjs_controller_routes():
    result = _analyze("src/orders.controller.ts", """
        import { Controller, Get, Post } from "@nestjs/common";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne() {
            return {};
          }

          @Post()
          create() {
            return {};
          }
        }
    """)

    routes = sorted(
        (e.name, e.handler, e.method, e.path)
        for e in result.entry_points
    )

    assert routes == [
        (
            "GET /orders/{id}",
            "src/orders.controller.ts::OrdersController.findOne",
            "GET",
            "/orders/{id}",
        ),
        (
            "POST /orders",
            "src/orders.controller.ts::OrdersController.create",
            "POST",
            "/orders",
        ),
    ]

    assert "nestjs" in result.frameworks


def test_nestjs_controller_guards_inherit_without_leaking_between_controllers():
    result = _analyze(
        "src/users.controller.ts",
        """
        import { Controller, Get, UseGuards } from "@nestjs/common";
        import { AuthGuard } from "@nestjs/passport";
        import { RolesGuard } from "./roles.guard";

        @Controller("users")
        @UseGuards(AuthGuard("jwt"), RolesGuard)
        @UseGuards(RolesGuard)
        export class UsersController {
          @Get()
          findAll() { return []; }

          @Get(":id")
          findOne() { return {}; }
        }

        @Controller("health")
        export class HealthController {
          @Get()
          status() { return {}; }
        }
        """,
    )

    assert _nest_route_metadata(result) == [
        ("GET", "/health", [], False),
        (
            "GET",
            "/users",
            ['@nestjs/passport.AuthGuard("jwt")', "src/roles.guard.RolesGuard"],
            True,
        ),
        (
            "GET",
            "/users/{id}",
            ['@nestjs/passport.AuthGuard("jwt")', "src/roles.guard.RolesGuard"],
            True,
        ),
    ]


def test_nestjs_method_guards_combine_and_remain_route_local():
    result = _analyze(
        "src/orders.controller.ts",
        """
        import { Controller, Get, UseGuards } from "@nestjs/common";
        import { AuthGuard } from "@nestjs/passport";
        import { RolesGuard } from "./roles.guard";
        import { ThrottlerGuard } from "@nestjs/throttler";

        @Controller("orders")
        @UseGuards(AuthGuard("jwt"))
        export class OrdersController {
          @Get()
          @UseGuards(RolesGuard, ThrottlerGuard)
          @UseGuards(RolesGuard)
          list() { return []; }

          @Get(":id")
          @UseGuards(ThrottlerGuard)
          get() { return {}; }
        }
        """,
    )

    assert _nest_route_metadata(result) == [
        (
            "GET",
            "/orders",
            [
                '@nestjs/passport.AuthGuard("jwt")',
                "src/roles.guard.RolesGuard",
                "@nestjs/throttler.ThrottlerGuard",
            ],
            True,
        ),
        (
            "GET",
            "/orders/{id}",
            [
                '@nestjs/passport.AuthGuard("jwt")',
                "@nestjs/throttler.ThrottlerGuard",
            ],
            True,
        ),
    ]


@pytest.mark.parametrize(
    "imports, decorator, expected, controller, get",
    [
        (
            'import { Controller, Get, UseGuards } from "@nestjs/common";\n'
            'import { JwtAuthGuard } from "./jwt-auth.guard";',
            "@UseGuards(JwtAuthGuard)",
            "src/jwt-auth.guard.JwtAuthGuard",
            "@Controller",
            "@Get",
        ),
        (
            'import { Controller, Get, UseGuards as ApplyGuards } from "@nestjs/common";\n'
            'import { AuthGuard as PassportGuard } from "@nestjs/passport";',
            '@ApplyGuards(PassportGuard("jwt"))',
            '@nestjs/passport.AuthGuard("jwt")',
            "@Controller",
            "@Get",
        ),
        (
            'import * as Nest from "@nestjs/common";\n'
            'import * as Passport from "@nestjs/passport";',
            '@Nest.UseGuards(Passport.AuthGuard("jwt"))',
            '@nestjs/passport.AuthGuard("jwt")',
            "@Nest.Controller",
            "@Nest.Get",
        ),
    ],
)
def test_nestjs_guard_import_variations(imports, decorator, expected, controller, get):
    result = _analyze(
        "src/guarded.controller.ts",
        f"""
        {imports}

        {controller}("guarded")
        export class GuardedController {{
          {get}()
          {decorator}
          route() {{ return {{}}; }}
        }}
        """,
    )

    assert _nest_route_metadata(result) == [
        ("GET", "/guarded", [expected], True),
    ]


@pytest.mark.parametrize(
    "guard, middleware",
    [
        ("RolesGuard", "RolesGuard"),
        ("ThrottlerGuard", "ThrottlerGuard"),
        ("PermissionsGuard", "PermissionsGuard"),
        ("PermissionsGuard()", "PermissionsGuard()"),
        ("LoggingGuard", "LoggingGuard"),
    ],
)
def test_nestjs_non_auth_guards_do_not_authenticate_routes(guard, middleware):
    result = _analyze(
        "src/guarded.controller.ts",
        f"""
        import {{ Controller, Get, UseGuards }} from "@nestjs/common";

        @Controller("guarded")
        export class GuardedController {{
          @Get()
          @UseGuards({guard})
          route() {{ return {{}}; }}
        }}
        """,
    )

    assert _nest_route_metadata(result) == [
        ("GET", "/guarded", [middleware], False),
    ]


def test_nestjs_ignores_unrelated_use_guards_decorator():
    result = _analyze(
        "src/guarded.controller.ts",
        """
        import { Controller, Get } from "@nestjs/common";
        import { UseGuards } from "unrelated-package";

        @Controller("guarded")
        export class GuardedController {
          @Get()
          @UseGuards(CustomGuard)
          route() { return {}; }
        }
        """,
    )

    assert _nest_route_metadata(result) == [
        ("GET", "/guarded", [], False),
    ]


def test_nestjs_parameter_decorators():
    result = _analyze("src/orders.controller.ts", """
        import {
          Controller, Get, Post, Param, Query, Body
        } from "@nestjs/common";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne(
            @Param("id") id: string,
            @Query("status") status: string,
          ) {
            return {};
          }

          @Post()
          create(@Body() order: CreateOrderDto) {
            return {};
          }
        }
    """)

    routes = {
        entry.method: entry
        for entry in result.entry_points
    }

    get_params = sorted(
        (p.name, p.type, p.required, p.location)
        for p in routes["GET"].params
    )

    post_params = sorted(
        (p.name, p.type, p.required, p.location)
        for p in routes["POST"].params
    )

    assert get_params == [
        ("id", "string", True, "path"),
        ("status", "string", True, "query"),
    ]

    assert post_params == [
        ("order", "CreateOrderDto", True, "body"),
    ]

def test_nestjs_parameter_decorators_optional_and_unnamed():
    result = _analyze("src/orders.controller.ts", """
        import {
          Controller, Get, Param, Query, Body
        } from "@nestjs/common";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne(
            @Param() id: string,
            @Query() status?: string,
            @Body() data: CreateOrderDto = {},
          ) {
            return {};
          }
        }
    """)

    entry = result.entry_points[0]

    params = sorted(
        (p.name, p.type, p.required, p.location)
        for p in entry.params
    )

    assert params == [
        ("data", "CreateOrderDto", False, "body"),
        ("id", "string", True, "path"),
        ("status", "string", False, "query"),
    ]


def test_nestjs_parameter_decorators_with_aliased_and_namespace_imports():
    result = _analyze("src/orders.controller.ts", """
        import {
          Controller as C,
          Get as G,
          Param as RouteParam,
          Query as RouteQuery,
        } from "@nestjs/common";

        @C("orders")
        export class OrdersController {
          @G(":id")
          findOne(
            @RouteParam("id") id: string,
            @RouteQuery("status") status: string,
          ) {}
        }
    """)

    entry = result.entry_points[0]

    assert sorted(
        (p.name, p.location)
        for p in entry.params
    ) == [
        ("id", "path"),
        ("status", "query"),
    ]

    result = _analyze("src/users.controller.ts", """
        import * as Nest from "@nestjs/common";

        @Nest.Controller("users")
        export class UsersController {
          @Nest.Get(":id")
          findOne(@Nest.Param("id") id: string) {}
        }
    """)

    entry = result.entry_points[0]

    assert [(p.name, p.location) for p in entry.params] == [
        ("id", "path"),
    ]


def test_nestjs_ignores_unrelated_parameter_decorators():
    result = _analyze("src/orders.controller.ts", """
        import { Controller, Get } from "@nestjs/common";
        import { CustomParam } from "some-other-package";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne(@CustomParam("id") id: string) {}
        }
    """)

    entry = result.entry_points[0]
    assert entry.params == []




def test_nestjs_controller_and_get_without_arguments():
    result = _analyze("src/app.controller.ts", """
        import { Controller, Get } from "@nestjs/common";

        @Controller()
        export class AppController {
          @Get()
          getHome() {
            return {};
          }
        }
    """)

    assert [
        (e.name, e.method, e.path)
        for e in result.entry_points
    ] == [
        ("GET /", "GET", "/"),
    ]


def test_nestjs_ignores_unimported_and_dynamic_decorators():
    result = _analyze("src/orders.controller.ts", """
        import { Controller } from "@nestjs/common";
        import { Get } from "some-other-package";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne() {
            return {};
          }
        }
    """)

    assert result.entry_points == []

    result = _analyze("src/dynamic.controller.ts", """
        import { Controller, Get } from "@nestjs/common";

        @Controller("orders")
        export class OrdersController {
          @Get(ROUTES.show)
          findOne() {
            return {};
          }
        }
    """)

    assert result.entry_points == []

def test_nestjs_controller_with_aliased_imports():
    result = _analyze("src/orders.controller.ts", """
        import {
          Controller as C,
          Get as G,
        } from "@nestjs/common";

        @C("orders")
        export class OrdersController {
          @G(":id")
          findOne() {
            return {};
          }
        }
    """)

    assert [
        (e.name, e.handler)
        for e in result.entry_points
    ] == [
        (
            "GET /orders/{id}",
            "src/orders.controller.ts::OrdersController.findOne",
        ),
    ]


def test_nestjs_controller_with_namespace_import():
    result = _analyze("src/orders.controller.ts", """
        import * as nest from "@nestjs/common";

        @nest.Controller("orders")
        export class OrdersController {
          @nest.Get(":id")
          findOne() {
            return {};
          }
        }
    """)

    assert [
        (e.name, e.handler)
        for e in result.entry_points
    ] == [
        (
            "GET /orders/{id}",
            "src/orders.controller.ts::OrdersController.findOne",
        ),
    ]

    assert "nestjs" in result.frameworks

def _nest_routes(
    controller_decorator: str,
    imports: str = 'import { Controller, Get } from "@nestjs/common";',
):
    result = _analyze("src/orders.controller.ts", f"""
        {imports}

        {controller_decorator}
        export class OrdersController {{
            @Get(":id")
            findOne() {{
                return {{}};
            }}
        }}
    """)
    return [(e.name, e.handler) for e in result.entry_points]


def test_nestjs_object_form_controller_path():
    expected = [
        ("GET /orders/{id}", "src/orders.controller.ts::OrdersController.findOne")
    ]

    assert _nest_routes('@Controller({ path: "orders" })') == expected
    assert _nest_routes('@Controller({ path: "/orders" })') == expected
    assert _nest_routes("@Controller({ 'path': `orders` })") == expected

    assert _nest_routes(
        '@C({ path: "orders" })',
        imports='import { Controller as C, Get } from "@nestjs/common";',
    ) == expected

    assert _nest_routes(
        '@nest.Controller({ path: "orders" })',
        imports='''
            import * as nest from "@nestjs/common";
            import { Get } from "@nestjs/common";
        ''',
    ) == expected


def test_nestjs_object_form_controller_without_path():
    expected = [
        ("GET /{id}", "src/orders.controller.ts::OrdersController.findOne")
    ]

    assert _nest_routes("@Controller({})") == expected
    assert _nest_routes(
        '@Controller({ host: "admin.example.com" })'
    ) == expected


def test_nestjs_object_form_controller_with_other_options():
    assert _nest_routes(
        '@Controller({ host: "admin.example.com", path: "orders", version: "1" })'
    ) == [
        ("GET /orders/{id}", "src/orders.controller.ts::OrdersController.findOne")
    ]


def test_nestjs_object_form_controller_skips_dynamic_paths():
    assert _nest_routes("@Controller({ path: prefix })") == []
    assert _nest_routes("@Controller({ path })") == []
    assert _nest_routes("@Controller({ ...options })") == []
    assert _nest_routes('@Controller({ path: ["orders", "users"] })') == []
    assert _nest_routes('@Controller({ ["path"]: "orders" })') == []
    assert _nest_routes(
        '@Controller({ path: "orders", path: "users" })'
    ) == []

    assert _nest_routes(
        "@Controller({ path: `/api/${version}` })"
    ) == []

    assert _nest_routes(
        '@Controller({ path: `orders/${tenant}` })'
    ) == []


def test_nestjs_global_prefix_detection():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);
            app.setGlobalPrefix("api");
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api"
    assert config.excluded_routes == []
    assert config.valid is True


def test_nestjs_global_prefix_ignores_dynamic_values():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);
            app.setGlobalPrefix(process.env.API_PREFIX);
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix is None
    assert config.valid is False


def test_nestjs_global_prefix_with_namespace_import():
    result = _analyze("src/main.ts", """
        import * as nest from "@nestjs/core";

        async function bootstrap() {
            const app = await nest.NestFactory.create(AppModule);
            app.setGlobalPrefix("/api");
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "/api"
    assert config.valid is True


def test_nestjs_global_prefix_with_static_template_string():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);
            app.setGlobalPrefix(`api/v1`);
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api/v1"
    assert config.valid is True


def test_nestjs_global_prefix_with_static_exclusions():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";
        import { RequestMethod } from "@nestjs/common";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);

            app.setGlobalPrefix("api", {
                exclude: [
                    "health",
                    { path: "metrics", method: RequestMethod.GET },
                ],
            });
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api"
    assert config.valid is True
    assert config.excluded_routes == [
        ("health", None),
        ("metrics", "GET"),
    ]


def test_nestjs_global_prefix_with_string_method_exclusion():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);

            app.setGlobalPrefix("api", {
                exclude: [
                    { path: "metrics", method: "GET" },
                ],
            });
        }
    """)

    config = result.nestjs_global_prefixes[0]

    assert config.valid is True
    assert config.excluded_routes == [("metrics", "GET")]


def test_nestjs_global_prefix_with_dynamic_exclusions_is_invalid():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);

            app.setGlobalPrefix("api", {
                exclude: [process.env.HEALTH_PATH],
            });
        }
    """)

    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api"
    assert config.valid is False


def test_nestjs_global_prefix_with_unknown_exclusion_method_is_invalid():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);

            app.setGlobalPrefix("api", {
                exclude: [
                    { path: "metrics", method: UNKNOWN_METHOD },
                ],
            });
        }
    """)

    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api"
    assert config.valid is False


def test_axios_instance_named_api_is_not_a_route():
    result = _analyze("client.js", """
        import axios from "axios";
        const api = axios.create({ baseURL: "/x" });
        export async function save(data) { return api.post("/orders", data); }
    """)
    assert result.entry_points == []


def test_next_pages_router_methods_from_switch_and_checks():
    result = _analyze("pages/api/items/[id].ts", """
        import type { NextApiRequest, NextApiResponse } from "next";
        export default async function handler(req: NextApiRequest, res: NextApiResponse) {
          if (req.method !== "POST") return res.status(405).end();
          res.json({});
        }
    """)
    assert [(e.name, e.handler) for e in result.entry_points] == [
        ("POST /api/items/{id}", "pages/api/items/[id].ts::handler"),
    ]
    assert _func(result, "handler").params[0].type == "NextApiRequest"


def test_next_app_router_exports_and_body_params():
    result = _analyze("app/api/cart/route.ts", """
        import { NextResponse } from "next/server";
        export async function GET(request: Request) { return NextResponse.json({}); }
        export const POST = async (request: Request) => {
          const { sku, qty } = await request.json();
          return NextResponse.json({ sku, qty });
        };
    """)
    assert sorted(e.name for e in result.entry_points) == ["GET /api/cart", "POST /api/cart"]
    assert sorted((p.name, p.location) for p in _func(result, "POST").params if p.location) == [
        ("qty", "body"), ("sku", "body"),
    ]


def test_next_server_actions_are_post_entry_points():
    result = _analyze("app/actions/cart.ts", """
        // a server-action module
        "use server";
        export async function addItem(sku: string) { await db.insert(sku); }
        export const removeItem = async (sku: string) => {};
        export function total() {}
        async function helper() {}
    """)
    assert sorted((e.kind, e.framework, e.method, e.name, e.path, e.handler) for e in result.entry_points) == [
        ("http_route", "nextjs", "POST", "POST action addItem", None, "app/actions/cart.ts::addItem"),
        ("http_route", "nextjs", "POST", "POST action removeItem", None, "app/actions/cart.ts::removeItem"),
    ]
    assert "nextjs" in result.frameworks


def test_use_server_directive_only_as_first_statement():
    # "use client" marks the module for the browser, not as a server-action module.
    assert _analyze("lib/client.ts", """
        "use client";
        export async function save() {}
    """).entry_points == []
    # Inside a function the directive marks that function, not the whole module.
    assert _analyze("lib/util.ts", """
        export function load() {
          "use server";
        }
        export async function save() {}
    """).entry_points == []
    # A route file already yields one entry point per exported method.
    assert [e.name for e in _analyze("app/api/cart/route.ts", """
        "use server";
        export async function POST() {}
    """).entry_points] == ["POST /api/cart"]
    # Several directives share one prologue: a real Next.js build still reads
    # "use server" after "use strict".
    assert [e.name for e in _analyze("app/actions/strict.ts", """
        'use strict';
        'use server';
        export async function addItem() {}
    """).entry_points] == ["POST action addItem"]
    # Any other statement before the directive ends the prologue.
    assert _analyze("app/actions/late.ts", """
        const routes = {};
        'use server';
        export async function save() {}
    """).entry_points == []


def test_jobs_workers_consumers_cli():
    result = _analyze("jobs.js", """
        const cron = require("node-cron");
        const { Worker } = require("bullmq");
        const { program } = require("commander");
        function nightly() {}
        cron.schedule("0 1 * * *", nightly);
        new Worker("mail", async (job) => {});
        channel.consume("events", (msg) => {});
        program.command("sync <id>").description("x").action(async (id) => {});
    """)
    assert sorted((e.kind, e.name, e.handler) for e in result.entry_points) == [
        ("cli_command", "cli sync", "jobs.js::<cli sync>"),
        ("message_handler", "consumer events", "jobs.js::<consumer events>"),
        ("message_handler", "worker mail", "jobs.js::<worker mail>"),
        ("scheduled_job", "job 0 1 * * *", "jobs.js::nightly"),
    ]


def test_inline_handler_calls_not_double_counted():
    result = _analyze("r.js", """
        const express = require("express");
        const router = express.Router();
        function register() {
          router.post("/pay", async (req, res) => { await stripe.charges.create({}); });
        }
    """)
    assert _effects(result, "register") == []
    assert [e[0] for e in _effects(result, "<POST /pay>")] == ["payment"]


def test_tsx_and_syntax_errors():
    ok = _analyze("Button.tsx", "export const B = ({ x }: { x: string }) => <b>{x}</b>;\n")
    assert ok.module.parse_error is None
    bad = _analyze("bad.js", "function (\n")
    assert bad.module.parse_error == "syntax errors (partial parse)"

def test_nestjs_skips_dynamic_guard_expressions():
    result = _analyze(
        "src/guarded.controller.ts",
        """
        import { Controller, Get, UseGuards } from "@nestjs/common";
        import { AuthGuard } from "@nestjs/passport";

        const guards = [AuthGuard("jwt")];

        @Controller("guarded")
        export class GuardedController {
          @Get()
          @UseGuards(...guards)
          route() { return {}; }
        }
        """,
    )

    assert _nest_route_metadata(result) == [
        ("GET", "/guarded", [], False),
    ]