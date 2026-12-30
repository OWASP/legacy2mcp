from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers.cpp import analyzer as cpp
from legacy2mcp.analysis.model import RISK_LEVELS, SideEffect
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.risk.rules import classify_effect
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile

pytestmark = pytest.mark.skipif(
    not cpp.available(), reason="tree-sitter-cpp optional dependency is not installed"
)

FIXTURES = Path(__file__).parents[2] / "fixtures" / "analyze"


def analyze(tmp_path: Path, text: str, rel: str = "src/main.cpp"):
    source = SourceFile(path=tmp_path / Path(rel).name, rel=rel, language="cpp")
    return cpp.CppAnalyzer().analyze(source, text)


def functions(result):
    return {fn.qualname: fn for fn in result.module.functions}


def routes(result):
    return {(ep.method, ep.path): ep for ep in result.entry_points}


def effect_rows(result):
    return [
        (fn.qualname, effect.kind, effect.op, effect.detail, effect.verb, effect.line)
        for fn in result.module.functions
        for effect in fn.side_effects
    ]


def run_project(tmp_path: Path, files: dict[str, str]):
    project = tmp_path / "project"
    project.mkdir()
    for rel, text in files.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return run_analysis(project).to_dict()


def test_cpp_extensions_are_walked():
    for ext in (".cpp", ".cc", ".cxx", ".hpp"):
        assert LANGUAGE_BY_EXT[ext] == "cpp"
    assert ".h" not in LANGUAGE_BY_EXT


def test_availability_is_boolean():
    assert isinstance(cpp.available(), bool)


def test_parse_error_is_recorded_and_does_not_stop_the_run(tmp_path):
    result = analyze(tmp_path, "void broken( {\n")
    assert result.module.parse_error
    assert "syntax" in result.module.parse_error.lower()

    data = run_project(
        tmp_path,
        {
            "src/broken.cpp": "void broken( {\n",
            "src/good.cpp": """
                #include <crow.h>
                int main() {
                    crow::SimpleApp app;
                    CROW_ROUTE(app, "/ok")([]() { return 1; });
                }
            """,
        },
    )
    modules = {mod["path"]: mod for mod in data["modules"]}
    assert modules["src/broken.cpp"]["parse_error"]
    assert modules["src/good.cpp"]["parse_error"] is None
    assert any(ep["path"] == "/ok" for ep in data["entry_points"])


def test_classes_bases_methods_params_and_docs(tmp_path):
    result = analyze(
        tmp_path,
        """namespace shop {
// A shopping cart.
class Cart : public StoreBase {
public:
    // Add an item.
    void add(int id, int qty = 1);
};

void Cart::add(int id, int qty) {
    helper(id);
}

void helper(int id) {}
}
""",
        rel="include/cart.hpp",
    )
    assert result.module.parse_error is None
    cart = next(c for c in result.module.classes if c.name == "shop::Cart")
    assert cart.bases == ["StoreBase"]
    assert cart.methods == ["shop::Cart.add"]
    assert cart.docstring == "A shopping cart."
    add = functions(result)["shop::Cart.add"]
    assert add.docstring == "Add an item."
    assert [(p.name, p.type, p.required) for p in add.params] == [
        ("id", "int", True),
        ("qty", "int", False),
    ]
    assert any(c.endswith("::shop::helper") for c in add.calls)


def test_parse_error_on_header_with_prototypes_is_clean(tmp_path):
    result = analyze(
        tmp_path,
        """#pragma once
namespace shop {
class Cart {
public:
    void add(int id);
    virtual void clear() = 0;
};
}
void free_fn(int x);
""",
        rel="include/cart.hpp",
    )
    assert result.module.parse_error is None
    assert {c.name for c in result.module.classes} == {"shop::Cart"}
    assert {f.qualname for f in result.module.functions} == {
        "shop::Cart.add",
        "shop::Cart.clear",
        "free_fn",
    }


def test_crow_routes_methods_named_and_inline_handlers(tmp_path):
    result = analyze(
        tmp_path,
        """#include <crow.h>
void health(const crow::request& req) {}

int main() {
    crow::SimpleApp app;
    CROW_ROUTE(app, "/health")(health);
    CROW_ROUTE(app, "/orders/<int:id>").methods("GET"_method, "DELETE"_method)(
        [](const crow::request& req, int id) {
            auto auth = req.get_header_value("Authorization");
            auto expand = req.url_params.get("expand");
            return crow::response(200);
        });
    CROW_ROUTE(app, "/admin/reindex").methods(crow::HTTPMethod::Post)(
        [](const crow::request& req) { return crow::response(200); });
    CROW_ROUTE(app, "/version")([](const crow::request& req) { return crow::response(200); });
    app.port(8080).run();
}
""",
    )
    assert result.module.parse_error is None
    assert result.frameworks == {"crow"}
    found = routes(result)
    assert set(found) == {
        ("GET", "/health"),
        ("GET", "/orders/{id}"),
        ("DELETE", "/orders/{id}"),
        ("POST", "/admin/reindex"),
        ("GET", "/version"),
    }
    assert found[("GET", "/health")].handler == "src/main.cpp::health"
    assert found[("POST", "/admin/reindex")].framework == "crow"
    synthetic = functions(result)["<GET,DELETE /orders/{id}>"]
    assert [(p.name, p.location, p.required) for p in synthetic.params] == [
        ("req", None, True),
        ("id", "path", True),
        ("Authorization", "header", True),
        ("expand", "query", True),
    ]


def test_drogon_controller_macros_path_add_and_inputs(tmp_path):
    result = analyze(
        tmp_path,
        """#include "drogon/HttpController.h"
using namespace drogon;
class Orders : public HttpController<Orders> {
public:
    METHOD_LIST_BEGIN
    ADD_METHOD_TO(Orders::create, "/api/orders", Post, "AuthFilter");
    METHOD_ADD(Orders::list, "/api/orders", Get);
    METHOD_LIST_END

    void create(const HttpRequestPtr& req, std::function<void(const HttpResponsePtr&)>&& callback) {
        auto customer = req->getParameter("customer");
        auto trace = req->getHeader("X-Trace");
        auto sid = req->getCookie("sid");
    }
    void list(const HttpRequestPtr& req, std::function<void(const HttpResponsePtr&)>&& callback) {}
};
class Simple : public HttpSimpleController<Simple> {
public:
    PATH_LIST_BEGIN
    PATH_ADD("/", Get);
    PATH_ADD("/ping", Get, Post, "AuthFilter");
    PATH_LIST_END
    void asyncHandleHttpRequest(const HttpRequestPtr& req, std::function<void(const HttpResponsePtr&)>&& callback) override {
        auto q = req->getParameter("q");
    }
};
""",
    )
    assert result.module.parse_error is None
    assert result.frameworks == {"drogon"}
    found = routes(result)
    assert set(found) == {
        ("POST", "/api/orders"),
        ("GET", "/api/orders"),
        ("GET", "/"),
        ("GET", "/ping"),
        ("POST", "/ping"),
    }
    assert found[("POST", "/api/orders")].handler == "src/main.cpp::Orders.create"
    assert found[("POST", "/api/orders")].middleware == ["AuthFilter"]
    assert found[("GET", "/api/orders")].middleware == []
    assert found[("GET", "/ping")].middleware == ["AuthFilter"]
    assert found[("GET", "/ping")].handler == "src/main.cpp::Simple.asyncHandleHttpRequest"
    create = functions(result)["Orders.create"]
    assert [(p.name, p.location) for p in create.params if p.type is None] == [
        ("customer", "query"),
        ("X-Trace", "header"),
        ("sid", "cookie"),
    ]
    handler = functions(result)["Simple.asyncHandleHttpRequest"]
    assert [(p.name, p.location) for p in handler.params if p.type is None] == [("q", "query")]


def test_drogon_register_handler_routes(tmp_path):
    result = analyze(
        tmp_path,
        """#include <drogon/drogon.h>
using namespace drogon;
void handle_admin(const HttpRequestPtr& req, std::function<void(const HttpResponsePtr&)>&& cb) {}
int main() {
    app().registerHandler("/health", [](const HttpRequestPtr& req, std::function<void(const HttpResponsePtr&)>&& cb) {
        cb(HttpResponse::newHttpResponse());
    }, {Get});
    app().registerHandler("/admin", handle_admin, {Post, "AuthFilter"});
}
""",
    )
    assert result.module.parse_error is None
    assert result.frameworks == {"drogon"}
    found = routes(result)
    assert set(found) == {("GET", "/health"), ("POST", "/admin")}
    assert found[("POST", "/admin")].handler == "src/main.cpp::handle_admin"
    assert found[("POST", "/admin")].middleware == ["AuthFilter"]


def test_pistache_routes_params_queries_and_headers(tmp_path):
    result = analyze(
        tmp_path,
        """#include <pistache/endpoint.h>
using namespace Pistache;
void handle_note(const Rest::Request& request, Http::ResponseWriter response) {}
void setup(Http::Endpoint* endpoint) {
    auto router = std::make_shared<Http::Router>();
    Routes::Get(*router, "/users/:id", [](const Rest::Request& request, Http::ResponseWriter response) {
        auto id = request.param(":id");
        auto page = request.query().get("page");
        auto token = request.headers().get("X-Token");
    });
    router->post("/users/:id/notes", handle_note);
    router->del("/users/:id", [](const Rest::Request& request, Http::ResponseWriter response) {});
    router->addRoute(Http::Method::Patch, "/users/:id", [](const Rest::Request& request, Http::ResponseWriter response) {});
}
""",
    )
    assert result.module.parse_error is None
    assert result.frameworks == {"pistache"}
    found = routes(result)
    assert set(found) == {
        ("GET", "/users/{id}"),
        ("POST", "/users/{id}/notes"),
        ("DELETE", "/users/{id}"),
        ("PATCH", "/users/{id}"),
    }
    assert found[("POST", "/users/{id}/notes")].handler == "src/main.cpp::handle_note"
    synthetic = functions(result)["<GET /users/{id}>"]
    assert [(p.name, p.location) for p in synthetic.params if p.type is None] == [
        ("id", "path"),
        ("page", "query"),
        ("X-Token", "header"),
    ]


def test_cpprest_listener_support_and_named_handler(tmp_path):
    result = analyze(
        tmp_path,
        """#include <cpprest/http_listener.h>
using namespace web;
using namespace web::http;
void save_order(http_request request) {}
void setup() {
    http_listener listener(U("http://localhost:8080/api/orders"));
    listener.support(methods::GET, [](http_request request) {
        auto auth = request.headers().find(U("Authorization"));
    });
    listener.support(methods::POST, save_order);
    listener.support({methods::PUT, methods::PATCH}, [](http_request request) {});
    listener.open().wait();
}
""",
    )
    assert result.module.parse_error is None
    assert result.frameworks == {"cpprestsdk"}
    found = routes(result)
    assert set(found) == {
        ("GET", "/api/orders"),
        ("POST", "/api/orders"),
        ("PUT", "/api/orders"),
        ("PATCH", "/api/orders"),
    }
    assert found[("POST", "/api/orders")].handler == "src/main.cpp::save_order"
    get_handler = functions(result)[found[("GET", "/api/orders")].handler.split("::", 1)[1]]
    assert [(p.name, p.location) for p in get_handler.params if p.type is None] == [
        ("Authorization", "header")
    ]


def test_boost_beast_routes_pair_targets_with_methods(tmp_path):
    data = run_project(
        tmp_path,
        {
            "src/beast.cpp": """#include <boost/beast/http.hpp>
namespace http = boost::beast::http;
void handle(http::request<http::string_body> req) {
    if (req.method() == http::verb::get && req.target() == "/orders") {
        list_orders();
    } else if (req.method() == http::verb::post && req.target() == "/orders") {
        create_order();
    } else if (req.target() == "/health") {
        health();
    }
}
"""
        }
    )
    assert {(ep["method"], ep["path"]) for ep in data["entry_points"]} == {
        ("GET", "/orders"),
        ("POST", "/orders"),
        ("GET", "/health"),
    }
    assert data["entry_points"][0]["framework"] == "boost-beast"


def test_boost_beast_method_branches_isolate_effects(tmp_path):
    text = """#include <boost/beast/http.hpp>
namespace http = boost::beast::http;
void read_orders(const http::request<http::string_body>& req) {}
void create_order(const http::request<http::string_body>& req) {
    db.exec("DELETE FROM orders");
}
void handle(const http::request<http::string_body>& req) {
    if (req.method() == http::verb::get && req.target() == "/orders") {
        read_orders(req);
    } else if (req.method() == http::verb::post && req.target() == "/orders") {
        create_order(req);
    }
}
"""
    data = run_project(tmp_path, {"src/beast.cpp": text})
    flows = {(f["method"], f["path"]): f for f in data["flows"]}
    assert flows[("GET", "/orders")]["risk"] == "read_only"
    assert flows[("POST", "/orders")]["risk"] == "high_risk"
    reasons = flows[("POST", "/orders")]["reasons"]
    assert any("deletes orders records" in r["text"] and r["where"].startswith("src/beast.cpp:") for r in reasons)


def test_sql_effects_odbc_otl_soci_pqxx_qt_and_drogon(tmp_path):
    result = analyze(
        tmp_path,
        """void sql() {
    QSqlQuery q("SELECT * FROM x");
    QSqlQuery q2("DELETE FROM x");
    otl_stream os(10, "SELECT * FROM logs", db);
    otl_stream os2(10, "DELETE FROM logs WHERE id=:f1", db);
    sql << "DELETE FROM x WHERE id=", soci::use(id);
    sql << "UPDATE x SET y=" << id;
    soci::statement st = (sql.prepare << "DELETE FROM x", soci::use(id));
    pqxx::work txn(conn);
    txn.exec("DELETE FROM orders");
    txn.exec_params("UPDATE x SET y=$1", 1);
    txn.prepare("del", "DELETE FROM y WHERE id=$1");
    txn.exec_prepared("del", 1);
    PQexec(conn, "UPDATE x SET y=1");
    sqlite3_exec(db, "DROP TABLE t", nullptr, nullptr, nullptr);
    mysql_query(conn, "INSERT INTO t VALUES(1)");
    SQLExecDirect(hstmt, (SQLCHAR*)"SELECT * FROM users", SQL_NTS);
    SQLExecDirect(hstmt, reinterpret_cast<SQLCHAR*>("DELETE FROM users"), SQL_NTS);
    db->execSqlSync("INSERT INTO quotes(customer) VALUES($1)", customer);
    txn.exec(dynamic_sql);
}
""",
    )
    assert result.module.parse_error is None
    rows = effect_rows(result)
    db = [(op, detail, verb) for _fn, kind, op, detail, verb, _line in rows if kind == "db"]
    assert ("read", "x", "SELECT") in db
    assert ("write", "orders", "DELETE") in db
    assert ("write", "quotes", "INSERT") in db
    assert ("write", "users", "DELETE") in db
    assert ("read", "users", "SELECT") in db
    assert ("unknown", "", "exec") in db
    assert sum(1 for op, detail, verb in db if op == "write" and verb == "DELETE" and detail == "x") >= 2
    assert sum(1 for op, detail, verb in db if op == "write" and verb == "UPDATE" and detail == "x") >= 2
    assert db.count(("read", "logs", "SELECT")) == 1
    assert db.count(("read", "t", "SELECT")) == 0  # DROP is write, not read
    assert ("write", "t", "DROP") in db
    assert any(detail == "y" and verb == "DELETE" and op == "write" for op, detail, verb in db)


def test_sql_dynamic_interpolation_and_xp_cmdshell(tmp_path):
    result = analyze(
        tmp_path,
        """void sql(const std::string& user_sql) {
    txn.exec("DELETE FROM orders WHERE id=" + id);
    txn.exec(user_sql);
    db->execSqlSync("EXEC xp_cmdshell 'whoami'");
}
""",
    )
    rows = [(kind, op, detail, verb) for _fn, kind, op, detail, verb, _line in effect_rows(result)]
    assert ("db", "write", "orders", "DELETE") in rows
    assert ("db", "unknown", "", "exec") in rows
    assert any(kind == "process" and op == "write" and verb == "xp_cmdshell" for kind, op, _detail, verb in rows)


def test_http_out_curl_and_cpprest(tmp_path):
    result = analyze(
        tmp_path,
        """#include <curl/curl.h>
#include <cpprest/http_client.h>
using namespace web::http;
void http() {
    CURL* c = curl_easy_init();
    curl_easy_setopt(c, CURLOPT_URL, "https://api.example.com/x");
    curl_easy_setopt(c, CURLOPT_HTTPGET, 1L);
    curl_easy_perform(c);

    curl_easy_setopt(c, CURLOPT_URL, "https://api.example.com/y");
    curl_easy_setopt(c, CURLOPT_POST, 1L);
    curl_easy_perform(c);

    curl_easy_setopt(c, CURLOPT_URL, "https://api.example.com/z");
    curl_easy_setopt(c, CURLOPT_CUSTOMREQUEST, "DELETE");
    curl_easy_perform(c);

    CURL* d = curl_easy_init();
    curl_easy_setopt(d, CURLOPT_URL, "https://api.example.com/unknown");
    curl_easy_perform(d);

    web::http::client::http_client client(U("https://api.example.com/v1/"));
    client.request(methods::GET, U("orders")).get();
    client.request(methods::POST, U("orders"), body).get();
}
""",
    )
    assert result.module.parse_error is None
    http = [
        (op, detail, verb)
        for _fn, kind, op, detail, verb, _line in effect_rows(result)
        if kind == "http_out"
    ]
    assert ("read", "https://api.example.com/x", "get") in http
    assert ("write", "https://api.example.com/y", "post") in http
    assert ("write", "https://api.example.com/z", "delete") in http
    assert ("unknown", "https://api.example.com/unknown", "perform") in http
    assert ("read", "https://api.example.com/v1/orders", "get") in http
    assert ("write", "https://api.example.com/v1/orders", "post") in http


def test_file_effects_streams_fopen_and_remove(tmp_path):
    result = analyze(
        tmp_path,
        """void files() {
    std::ofstream out("data.csv");
    std::ofstream out2;
    out2.open("x.txt", std::ios::app);
    std::ifstream in("in.txt");
    std::ifstream in2;
    in2.open("in2.txt");
    std::fstream fs("log.txt", std::ios::in | std::ios::out);
    std::fstream fs2("log2.txt", std::ios::in);
    FILE* fp = fopen("out.bin", "wb");
    FILE* fp2 = fopen("in.bin", "rb");
    std::filesystem::remove("tmp.txt");
}
""",
    )
    assert result.module.parse_error is None
    files = [
        (detail, verb)
        for _fn, kind, _op, detail, verb, _line in effect_rows(result)
        if kind == "file"
    ]
    assert ("data.csv", "open") in files
    assert ("x.txt", "open") in files
    assert ("log.txt", "open") in files
    assert ("out.bin", "fopen") in files
    assert ("tmp.txt", "remove") in files
    assert not any(detail in ("in.txt", "in2.txt", "log2.txt", "in.bin") for detail, _verb in files)


def test_process_effects_and_shared_rule(tmp_path):
    # The shared rule: every process effect is a write, never read-only; a
    # literal command is low-risk and a dynamic/xp_cmdshell command is high-risk.
    for op in ("read", "write", "unknown"):
        level, reason = classify_effect(
            SideEffect(kind="process", op=op, call="system", line=1, detail="ls", verb="system")
        )
        assert level == RISK_LEVELS[1]
        assert reason == "runs a program outside the analyzed code; verify its effects"
    for verb, detail in (("dynamic", "ls ?"), ("xp_cmdshell", "xp_cmdshell")):
        level, reason = classify_effect(
            SideEffect(kind="process", op="write", call="system", line=1, detail=detail, verb=verb)
        )
        assert level == RISK_LEVELS[2]
        assert reason == "runs a program outside the analyzed code; verify its effects"

    data = run_project(
        tmp_path,
        {
            "src/proc.cpp": """#include <crow.h>
#include <cstdlib>
int main() {
    crow::SimpleApp app;
    CROW_ROUTE(app, "/admin/backup").methods("POST"_method)([](const crow::request& req) {
        system("tar czf /tmp/backup.tgz /var/data");
        return crow::response(200);
    });
    CROW_ROUTE(app, "/admin/diag").methods("POST"_method)([](const crow::request& req) {
        std::string host = req.url_params.get("host");
        system(("ping -c1 " + host).c_str());
        return crow::response(200);
    });
    CROW_ROUTE(app, "/admin/db").methods("POST"_method)([](const crow::request& req) {
        db->execSqlSync("EXEC xp_cmdshell 'whoami'");
        return crow::response(200);
    });
    app.port(8080).run();
}
"""
        },
    )
    flows = {(f["method"], f["path"]): f for f in data["flows"]}
    assert flows[("POST", "/admin/backup")]["risk"] == "low_risk_write"
    assert flows[("POST", "/admin/diag")]["risk"] == "high_risk"
    assert flows[("POST", "/admin/db")]["risk"] == "high_risk"
    for key in (("POST", "/admin/backup"), ("POST", "/admin/diag"), ("POST", "/admin/db")):
        assert any(
            r["text"] == "runs a program outside the analyzed code; verify its effects"
            for r in flows[key]["reasons"]
        )


def test_process_effect_keeps_popen_read_as_write(tmp_path):
    result = analyze(
        tmp_path,
        """void proc() {
    popen("echo hi", "r");
}
""",
    )
    rows = [(kind, op, verb) for _fn, kind, op, _detail, verb, _line in effect_rows(result)]
    assert ("process", "write", "popen") in rows


def test_windows_process_calls_literal_vs_dynamic(tmp_path):
    result = analyze(
        tmp_path,
        """void proc(const crow::request& req) {
    ShellExecute(nullptr, "open", "notepad.exe", nullptr, nullptr, SW_SHOW);
    _popen("dir", "r");
    ShellExecute(nullptr, "open", req.url_params.get("file"), nullptr, nullptr, SW_SHOW);
}
""",
    )
    rows = [
        (detail, verb)
        for _fn, kind, _op, detail, verb, _line in effect_rows(result)
        if kind == "process"
    ]
    assert ("notepad.exe", "ShellExecute") in rows
    assert ("dir", "_popen") in rows
    assert any(verb == "dynamic" and "file" in detail for detail, verb in rows)


def test_crow_method_branch_and_entry_point_param_locations(tmp_path):
    data = run_project(
        tmp_path,
        {
            "src/app.cpp": """#include <crow.h>
void save(const std::string& q) {}
int main() {
    crow::SimpleApp app;
    CROW_ROUTE(app, "/search").methods("GET"_method, "POST"_method)([](const crow::request& req) {
        auto q = req.url_params.get("q");
        if (req.method == crow::HTTPMethod::Post) {
            save(q);
        }
        return crow::response(200);
    });
    app.port(8080).run();
}
"""
        },
    )
    ep = next(ep for ep in data["entry_points"] if ep["path"] == "/search" and ep["method"] == "POST")
    assert [(p["name"], p["location"]) for p in ep["params"]] == [("q", "query")]
    assert all(p["name"] not in ("req", "request") for p in ep["params"])


def test_cpp_pricing_fixture_flows_are_risky_as_expected():
    data = run_analysis(FIXTURES / "cpp_pricing").to_dict()
    flows = {(flow["method"], flow["path"]): flow for flow in data["flows"]}
    assert set(flows) == {
        ("GET", "/api/pricing"),
        ("POST", "/api/quotes"),
        ("DELETE", "/api/pricing/{id}"),
        ("POST", "/api/quotes/archive"),
        ("POST", "/api/quotes/export"),
    }
    assert flows[("GET", "/api/pricing")]["risk"] == "read_only"

    low = flows[("POST", "/api/quotes")]
    assert low["risk"] == "low_risk_write"
    assert low["authenticated"] is True
    assert any("writes quotes" in r["text"] for r in low["reasons"])

    high = flows[("DELETE", "/api/pricing/{id}")]
    assert high["risk"] == "high_risk"
    reason_lines = {r["where"] for r in high["reasons"]}
    assert "pricing_service.cpp:11" in reason_lines
    # The delete reason points at the real helper SQL line, not only the route.
    fixture_text = (FIXTURES / "cpp_pricing" / "pricing_service.cpp").read_text()
    delete_line = next(
        i
        for i, line in enumerate(fixture_text.splitlines(), start=1)
        if "DELETE FROM prices" in line
    )
    assert f"pricing_service.cpp:{delete_line}" in reason_lines

    unauth = flows[("POST", "/api/quotes/archive")]
    assert unauth["risk"] == "low_risk_write"
    assert unauth["authenticated"] is False
    assert any(
        r["level"] == "info" and "no authentication middleware or check" in r["text"]
        for r in unauth["reasons"]
    )

    export = flows[("POST", "/api/quotes/export")]
    assert export["risk"] == "low_risk_write"
    assert any(
        r["text"] == "runs a program outside the analyzed code; verify its effects"
        for r in export["reasons"]
    )
