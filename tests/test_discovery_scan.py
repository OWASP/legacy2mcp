from __future__ import annotations

import socket
import threading
from pathlib import Path

import pytest
import uvicorn

from legacy2mcp.adapters.rest.adapter import RestAdapter
from legacy2mcp.config import RestAdapterSettings
from legacy2mcp.discovery.classify import build_config
from legacy2mcp.discovery.scan import scan_repo

FLASK_APP = '''
from flask import Flask

app = Flask(__name__)


@app.get("/orders/<int:order_id>")
def get_order(order_id: int):
    """Fetch one order."""
    return {}


@app.route("/orders", methods=["POST"])
def create_order(total: float):
    return {}
'''

FASTAPI_APP = '''
from fastapi import FastAPI, Depends

app = FastAPI()


@app.get("/items/{item_id}")
def read_item(item_id: int, q: str = None):
    return {}


@app.post("/items")
def create_item(session=Depends(get_session), price: float = 0):
    return {}
'''

FLASK_REQUEST_ARGS_APP = '''
from flask import Flask, request

app = Flask(__name__)


@app.get("/orders")
def list_orders():
    status = request.args.get("status")
    limit = request.args["limit"]
    return {}
'''

SQLALCHEMY_MODEL = '''
import psycopg2
from sqlalchemy import Column, Integer, String
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class Order(Base):
    __tablename__ = "orders"
    id = Column(Integer, primary_key=True)
    status = Column(String)
    customer_email = Column(String)
'''

SOAP_CLIENT = '''
import zeep

client = zeep.Client("https://service.example.com/Legacy?wsdl")
'''


def test_scan_flask_routes(tmp_path):
    (tmp_path / "app.py").write_text(FLASK_APP)
    result = scan_repo(tmp_path)

    by_name = {r.name: r for r in result.routes}
    assert "get_order" in by_name
    get_order = by_name["get_order"]
    assert get_order.method == "GET"
    assert get_order.path == "/orders/{order_id}"
    path_params = [p for p in get_order.params if p.location == "path"]
    assert path_params[0].name == "order_id"
    assert path_params[0].type == "integer"

    assert "create_order" in by_name
    assert by_name["create_order"].method == "POST"
    body_or_query = {p.name: p for p in by_name["create_order"].params}
    assert body_or_query["total"].type == "number"


def test_scan_flask_request_args_params(tmp_path):
    (tmp_path / "app.py").write_text(FLASK_REQUEST_ARGS_APP)
    result = scan_repo(tmp_path)

    by_name = {r.name: r for r in result.routes}
    params = {p.name: p for p in by_name["list_orders"].params}
    assert params["status"].location == "query"
    assert params["status"].required is False
    assert params["limit"].required is True


def test_scan_fastapi_routes(tmp_path):
    (tmp_path / "main.py").write_text(FASTAPI_APP)
    result = scan_repo(tmp_path)

    by_name = {r.name: r for r in result.routes}
    assert by_name["read_item"].path == "/items/{item_id}"
    params = {p.name: p for p in by_name["read_item"].params}
    assert params["item_id"].location == "path"
    assert params["q"].location == "query"

    # Depends(...) params are dependency injection, not client-facing args.
    create_params = {p.name for p in by_name["create_item"].params}
    assert "session" not in create_params
    assert "price" in create_params


def _routes(tmp_path, **files):
    for name, source in files.items():
        (tmp_path / f"{name}.py").write_text(source)
    return sorted(f"{r.method} {r.path}" for r in scan_repo(tmp_path).routes)


def test_scan_adds_fastapi_router_prefixes_from_other_files(tmp_path):
    routes = _routes(
        tmp_path,
        users="""
from fastapi import APIRouter
router = APIRouter(prefix="/users")

@router.get("")
def list_users(): ...

@router.get("/{user_id}")
def get_user(user_id: int): ...

@router.get("/{user_id}/files/{name:path}")
def get_file(user_id: int, name: str): ...
""",
        main="""
from fastapi import FastAPI
from users import router
app = FastAPI()
app.include_router(router, prefix="/api")

@app.get("/health")
def health(): ...
""",
    )
    assert routes == [
        "GET /api/users",
        "GET /api/users/{user_id}",
        "GET /api/users/{user_id}/files/{name}",
        "GET /health",
    ]


def test_scan_adds_flask_blueprint_prefixes(tmp_path):
    routes = _routes(
        tmp_path,
        app="""
from flask import Blueprint, Flask
orders = Blueprint("orders", __name__, url_prefix="/orders")
items = Blueprint("items", __name__)

@orders.route("/")
@orders.route("/<int:page>")
def list_orders(page=1): ...

@items.get("/items")
def list_items(): ...

app = Flask(__name__)
app.register_blueprint(orders)
app.register_blueprint(items, url_prefix="/v1")
app.register_blueprint(items, url_prefix="/v2", name="items_v2")
""",
    )
    assert routes == ["GET /orders/", "GET /orders/{page}", "GET /v1/items", "GET /v2/items"]


_BILLING = Path(__file__).parent / "fixtures" / "analyze" / "fastapi_billing"


def _path_todos(root):
    config, todos = build_config(scan_repo(root))
    paths = [e["path"] for e in config["adapters"][0]["config"]["endpoints"]]
    return paths, [t for t in todos if t.startswith("Check the path of endpoint")]


def test_init_config_of_the_billing_fixture_has_the_router_prefix():
    paths, todos = _path_todos(_BILLING)
    assert sorted(paths) == [
        "/health",
        "/invoices/",
        "/invoices/",
        "/invoices/{invoice_id}",
        "/invoices/{invoice_id}/refund",
    ]
    assert todos == []


def test_init_without_the_analyze_extra_names_each_route_that_may_lack_a_prefix(monkeypatch):
    monkeypatch.setattr("legacy2mcp.analysis.walk.pathspec", None)
    paths, todos = _path_todos(_BILLING)
    assert "/{invoice_id}" in paths
    # Not `health`: it's declared on the app itself.
    assert sorted(t.split("'")[1] for t in todos) == [
        "create_invoice",
        "read_invoice",
        "refund_invoice",
        "search_invoices",
    ]
    assert all("install legacy2mcp[analyze] and re-run `init`" in t for t in todos)


def test_init_without_the_analyze_extra_has_no_todo_when_the_repo_has_no_prefixes(tmp_path, monkeypatch):
    monkeypatch.setattr("legacy2mcp.analysis.walk.pathspec", None)
    (tmp_path / "app.py").write_text(FLASK_APP)
    assert _path_todos(tmp_path)[1] == []


def test_init_names_a_route_whose_prefix_is_not_a_plain_string(tmp_path):
    (tmp_path / "users.py").write_text("""
from fastapi import APIRouter
router = APIRouter()

@router.get("/users")
def list_users(): ...
""")
    (tmp_path / "main.py").write_text("""
from fastapi import FastAPI
from settings import settings
from users import router
app = FastAPI()
app.include_router(router, prefix=settings.API)

@app.get("/health")
def health(): ...
""")
    _, [todo] = _path_todos(tmp_path)
    assert "'list_users'" in todo and "couldn't be read" in todo


CONVERTER_APP = """
from fastapi import FastAPI
app = FastAPI()

@app.get("/files/{file_path:path}")
def read_file(file_path: str):
    return {"file_path": file_path}

@app.get("/orders/{order_id:int}/{ratio:float}/{ref:uuid}")
def read_order(order_id: int, ratio: float, ref: str):
    return {"order_id": order_id}
"""


def test_scan_reads_starlette_path_converters(tmp_path):
    (tmp_path / "app.py").write_text(CONVERTER_APP)
    read_file, read_order = scan_repo(tmp_path).routes
    assert read_file.path == "/files/{file_path}"
    assert [(p.name, p.location, p.type) for p in read_file.params] == [("file_path", "path", "string")]
    assert read_order.path == "/orders/{order_id}/{ratio}/{ref}"
    assert [(p.name, p.location, p.type) for p in read_order.params] == [
        ("order_id", "path", "integer"),
        ("ratio", "path", "number"),
        ("ref", "path", "string"),
    ]


@pytest.fixture
def converter_app_url():
    namespace: dict = {}
    exec(CONVERTER_APP, namespace)
    sock = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(namespace["app"], log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    server.should_exit = True
    thread.join(timeout=10)


async def test_init_config_calls_a_fastapi_path_converter_route(tmp_path, converter_app_url):
    (tmp_path / "app.py").write_text(CONVERTER_APP)
    config, _ = build_config(scan_repo(tmp_path))
    settings = {**config["adapters"][0]["config"], "base_url": converter_app_url}
    adapter = RestAdapter("legacy", RestAdapterSettings.model_validate(settings))
    adapter.discover_tools()
    # The adapter sends "/" as %2F. The server decodes it before FastAPI matches the route.
    for value in ("a.txt", "docs/2024/a b.txt", "docs/", "50%2F.txt"):
        assert await adapter.invoke("legacy_read_file", {"file_path": value}) == {"file_path": value}


def test_scan_sqlalchemy_model(tmp_path):
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL)
    result = scan_repo(tmp_path)

    assert result.db is not None
    assert result.db.dialect == "postgres"
    assert len(result.db.tables) == 1
    table = result.db.tables[0]
    assert table.table == "orders"
    assert set(table.columns) == {"id", "status", "customer_email"}


@pytest.mark.parametrize("base, column_id, column_status", [
    ("db.Model", "id = db.Column(db.Integer, primary_key=True)", "status = db.Column(db.String(20))"),
    ("Base", "id = sa.Column(sa.Integer, primary_key=True)", "status = sa.Column(sa.String)"),
    ("Base", "id: Mapped[int] = mapped_column(primary_key=True)", "status: Mapped[str] = mapped_column(String(20))"),
    ("Base", "id: Mapped[int] = orm.mapped_column(primary_key=True)", "status: orm.Mapped[str]"),
])
def test_scan_finds_every_way_to_declare_a_column(tmp_path, base, column_id, column_status):
    (tmp_path / "models.py").write_text(
        f"""
class Order({base}):
    __tablename__ = "orders"
    note: str
    {column_id}
    {column_status}
    items: Mapped[list["Item"]] = relationship(back_populates="order")
    lines = db.relationship("Line")
"""
    )
    [table] = scan_repo(tmp_path).db.tables
    assert (table.table, table.columns) == ("orders", ["id", "status"])


def test_scan_tells_bare_mapped_columns_from_other_models(tmp_path):
    (tmp_path / "models.py").write_text(
        """
import enum
from decimal import Decimal
from typing import Literal, Optional

class Status(enum.Enum):
    PAID = 1

class Customer(Base):
    id: Mapped[int]

class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int]
    note: Mapped[Optional[str]]
    total: Mapped["Decimal"]
    count: Mapped["int"]
    status: Mapped["Status"]
    size: Mapped[Literal["S", "M"]]
    customer: Mapped[Customer]
    buyer: Mapped["Customer"]
    seller: Mapped[Optional["Customer"]]
    invoice: Mapped["Invoice"]
"""
    )
    tables = {t.table: t.columns for t in scan_repo(tmp_path).db.tables}
    assert tables["orders"] == ["id", "note", "total", "count", "status", "size"]


@pytest.mark.parametrize("class_name, table_name", [("Order", "order"), ("OrderItem", "order_item"), ("HTTPRequest", "http_request")])
def test_scan_uses_the_default_flask_sqlalchemy_table_name(tmp_path, class_name, table_name):
    (tmp_path / "models.py").write_text(f"class {class_name}(db.Model):\n    id = db.Column(db.Integer)\n")
    [table] = scan_repo(tmp_path).db.tables
    assert table.table == table_name


@pytest.mark.parametrize("driver_import", ["import pymysql", "import MySQLdb", "import mysql.connector", "from pymysql import connect"])
def test_scan_takes_the_mysql_dialect_from_a_driver_import(tmp_path, driver_import):
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL.replace("import psycopg2", driver_import))
    result = scan_repo(tmp_path)

    assert result.db.dialect == "mysql"
    config, _ = build_config(result)
    assert config["adapters"][0]["config"]["dialect"] == "mysql"


@pytest.mark.parametrize("driver_import", ["import snowflake.connector", "from snowflake.connector import connect"])
def test_scan_takes_the_snowflake_dialect_from_a_driver_import(tmp_path, driver_import):
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL.replace("import psycopg2", driver_import))
    result = scan_repo(tmp_path)

    assert result.db.dialect == "snowflake"
    config, _ = build_config(result)
    assert config["adapters"][0]["config"]["dialect"] == "snowflake"


def test_scan_takes_the_sqlite_dialect_from_a_sqlite3_import(tmp_path):
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL.replace("import psycopg2", "import sqlite3"))
    result = scan_repo(tmp_path)

    assert result.db.dialect == "sqlite"
    assert result.db.needs_review is False
    config, todos = build_config(result)
    assert config["adapters"][0]["config"]["dialect"] == "sqlite"
    assert not any("defaulted to 'postgres'" in todo for todo in todos)


def test_scan_flags_a_sqlite_dialect_taken_from_a_sqlite3_import(tmp_path):
    # the models may use create_engine("postgresql://...") with no driver import,
    # while a stray `import sqlite3` elsewhere is all the scan sees
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL.replace("import psycopg2\n", ""))
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "export.py").write_text("import sqlite3\n")
    result = scan_repo(tmp_path)

    assert result.db.dialect == "sqlite"
    _, todos = build_config(result)
    sqlite_todos = [todo for todo in todos if "set to 'sqlite' from" in todo]
    assert len(sqlite_todos) == 1
    assert str(Path("scripts") / "export.py") in sqlite_todos[0]


@pytest.mark.parametrize("imports", ["import sqlite3\nimport psycopg2", "import psycopg2\nimport sqlite3"])
def test_scan_keeps_a_server_driver_over_sqlite3_in_the_same_file(tmp_path, imports):
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL.replace("import psycopg2", imports))
    result = scan_repo(tmp_path)

    assert result.db.dialect == "postgres"
    _, todos = build_config(result)
    assert not any("set to 'sqlite'" in todo for todo in todos)


@pytest.mark.parametrize("cache_file", ["a_cache.py", "z_cache.py"])
def test_scan_keeps_a_server_driver_over_sqlite3_in_another_file(tmp_path, cache_file):
    # sqlite3 is in the standard library: a cache or a test importing it
    # doesn't make it the database the models live in, whichever file is read first
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL)
    (tmp_path / cache_file).write_text("import sqlite3\n")

    assert scan_repo(tmp_path).db.dialect == "postgres"


MODELS_WITHOUT_DRIVER = SQLALCHEMY_MODEL.replace("import psycopg2\n", "")


@pytest.mark.parametrize(
    "engine_call, dialect",
    [
        ('create_engine("postgresql://app@db/orders")', "postgres"),
        ('create_engine("postgres://app@db/orders")', "postgres"),
        ('sqlalchemy.create_engine(url="postgresql+psycopg2://app@db/orders")', "postgres"),
        ('create_async_engine("postgresql+asyncpg://app@db/orders")', "postgres"),
        ('create_engine("mssql+pyodbc://app@dsn")', "mssql"),
        ('create_engine("oracle+oracledb://app@db:1521/?service_name=orders")', "oracle"),
        ('create_engine("mysql+pymysql://app@db/orders")', "mysql"),
        ('create_engine("mariadb+mariadbconnector://app@db/orders")', "mysql"),
        ('create_engine("snowflake://app@myorg-legacy/orders/public")', "snowflake"),
    ],
)
def test_scan_takes_the_dialect_from_a_create_engine_url(tmp_path, engine_call, dialect):
    # SQLAlchemy imports the driver itself, so the app never does
    (tmp_path / "models.py").write_text(MODELS_WITHOUT_DRIVER)
    (tmp_path / "db.py").write_text(f"engine = {engine_call}\n")
    result = scan_repo(tmp_path)

    assert result.db.dialect == dialect
    assert result.db.needs_review is False
    _, todos = build_config(result)
    assert not any("defaulted to 'postgres'" in todo or "set to 'sqlite'" in todo for todo in todos)


def test_scan_flags_a_sqlite_dialect_taken_from_a_create_engine_url(tmp_path):
    # the app's URL comes from the environment; a seed script's sqlite URL is all
    # the scan can read, so the result is flagged rather than taken as certain
    (tmp_path / "models.py").write_text(MODELS_WITHOUT_DRIVER + 'engine = create_engine(os.environ["DATABASE_URL"])\n')
    (tmp_path / "seed_local.py").write_text('engine = create_engine("sqlite:///local.db")\n')
    result = scan_repo(tmp_path)

    assert result.db.dialect == "sqlite"
    _, todos = build_config(result)
    sqlite_todos = [todo for todo in todos if "set to 'sqlite' from" in todo]
    assert len(sqlite_todos) == 1
    assert "seed_local.py" in sqlite_todos[0]


@pytest.mark.parametrize("engine_file", ["a_db.py", "z_db.py"])
def test_scan_prefers_a_create_engine_url_over_a_driver_import(tmp_path, engine_file):
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL)
    (tmp_path / engine_file).write_text('engine = create_engine("mssql+pyodbc://app@dsn")\n')

    assert scan_repo(tmp_path).db.dialect == "mssql"


def test_scan_prefers_a_create_engine_url_over_a_sqlite3_import(tmp_path):
    (tmp_path / "models.py").write_text(MODELS_WITHOUT_DRIVER + 'engine = create_engine("postgresql://app@db/orders")\n')
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "export.py").write_text("import sqlite3\n")
    result = scan_repo(tmp_path)

    assert result.db.dialect == "postgres"
    _, todos = build_config(result)
    assert not any("set to 'sqlite'" in todo for todo in todos)


def test_scan_keeps_a_server_driver_over_a_sqlite_url(tmp_path):
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL)
    (tmp_path / "seed_local.py").write_text('engine = create_engine("sqlite:///local.db")\n')

    assert scan_repo(tmp_path).db.dialect == "postgres"


@pytest.mark.parametrize(
    "etl_source",
    ['engine = create_engine("mssql+pyodbc://legacy@dsn")\n', "import pyodbc\n"],
)
def test_scan_flags_two_server_dialects(tmp_path, etl_source):
    # a common legacy layout: the app on Postgres plus an ETL script reading the old system
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "db.py").write_text(MODELS_WITHOUT_DRIVER + 'engine = create_engine("postgresql://app@db/orders")\n')
    (tmp_path / "etl").mkdir()
    (tmp_path / "etl" / "load.py").write_text(etl_source)
    result = scan_repo(tmp_path)

    _, todos = build_config(result)
    both = [todo for todo in todos if "the scan found" in todo]
    assert len(both) == 1
    assert str(Path("app") / "db.py") in both[0] and str(Path("etl") / "load.py") in both[0]
    assert "'mssql'" in both[0] and "'postgres'" in both[0]
    assert f"set to '{result.db.dialect}'" in both[0]


def test_scan_does_not_flag_one_server_dialect_seen_twice(tmp_path):
    (tmp_path / "models.py").write_text(SQLALCHEMY_MODEL)
    (tmp_path / "db.py").write_text('engine = create_engine("postgresql+psycopg2://app@db/orders")\n')
    (tmp_path / "seed_local.py").write_text('engine = create_engine("sqlite:///local.db")\n')

    _, todos = build_config(scan_repo(tmp_path))
    assert not any("the scan found" in todo for todo in todos)


@pytest.mark.parametrize("url", ['os.environ["DATABASE_URL"]', "DATABASE_URL", '"db2://app@db/orders"'])
def test_scan_defaults_to_postgres_for_an_unresolved_engine_url(tmp_path, url):
    (tmp_path / "models.py").write_text(MODELS_WITHOUT_DRIVER + f"engine = create_engine({url})\n")
    result = scan_repo(tmp_path)

    assert result.db.dialect is None
    _, todos = build_config(result)
    assert any("defaulted to 'postgres'" in todo for todo in todos)


def test_scan_soap_client(tmp_path):
    (tmp_path / "client.py").write_text(SOAP_CLIENT)
    result = scan_repo(tmp_path)

    assert result.soap is not None
    assert result.soap.wsdl_url == "https://service.example.com/Legacy?wsdl"


def test_scan_empty_repo_finds_nothing(tmp_path):
    (tmp_path / "util.py").write_text("def add(a, b):\n    return a + b\n")
    result = scan_repo(tmp_path)

    assert result.routes == []
    assert result.soap is None
    assert result.db is None


ADVICE = (
    "If the WSDL requires HTTP Basic authentication, set `auth.type` to `basic`, supply `auth.username` "
    "manually, and set `auth.password_env` to the name of the password environment variable. "
    "Use HTTPS and keep credentials out of `wsdl_url`."
)

REVIEW_TODO = "SOAP target: 'soap_client.py'. Review auth: and allow_write_operations: before running. " + ADVICE

NO_URL_TODO = (
    "Set adapters[0].config.wsdl_url -- a zeep.Client(...) call was found in 'soap_client.py' "
    "but its WSDL URL wasn't a literal string, so it couldn't be read statically."
)

POLICY_TODO = (
    "operation_policy is heuristic because this WSDL's operations were not listed during init. "
    "Run `legacy2mcp inspect --config <this file>`, then switch to the commented "
    "operation_policy: allowlist block listing exactly the operations to expose."
)


@pytest.mark.parametrize(
    ("import_line", "client_line"),
    [
        pytest.param(
            "from zeep import Client",
            'client = Client("https://example-user:FAKE_PASSWORD@example.test/Service?wsdl")',
            id="user-and-password",
        ),
        pytest.param(
            "from zeep import Client",
            'client = Client("https://example-user@example.test/Service?wsdl")',
            id="username-only",
        ),
        pytest.param(
            "import zeep",
            'client = zeep.Client("https://example-user:FAKE_PASSWORD@example.test/Service?wsdl")',
            id="zeep-client",
        ),
    ],
)
def test_scan_soap_client_omits_wsdl_url_userinfo(tmp_path, import_line, client_line):
    source = tmp_path / "src"
    source.mkdir()
    (source / "soap_client.py").write_text(f"{import_line}\n\n{client_line}\n")
    result = scan_repo(source)

    assert result.soap is not None
    assert result.soap.wsdl_url == "https://example.test/Service?wsdl"
    assert result.soap.file == "soap_client.py"


def test_scan_soap_client_without_a_literal_url_reports_no_url(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "soap_client.py").write_text("import zeep\n\nclient = zeep.Client(WSDL_URL)\n")
    result = scan_repo(source)

    assert result.soap is not None
    assert result.soap.wsdl_url is None
    assert result.soap.file == "soap_client.py"

    config, todos = build_config(result)
    assert config["adapters"][0]["config"]["wsdl_url"] == "REPLACE_ME_WSDL_URL"
    assert config["adapters"][0]["config"]["allow_write_operations"] is False
    assert todos == [NO_URL_TODO, POLICY_TODO]


def test_scan_ignores_an_imported_client_call_without_a_literal_url(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "soap_client.py").write_text("from zeep import Client\n\nclient = Client(WSDL_URL)\n")
    result = scan_repo(source)

    assert result.soap is None


def test_scan_soap_client_keeps_a_local_wsdl_path_and_gets_the_review_todo(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "soap_client.py").write_text('from zeep import Client\n\nclient = Client("./service.wsdl")\n')
    result = scan_repo(source)

    assert result.soap.wsdl_url == "./service.wsdl"
    assert build_config(result)[1] == [REVIEW_TODO, POLICY_TODO]


def test_scan_soap_review_todo_is_the_same_with_and_without_userinfo(tmp_path):
    clean_dir = tmp_path / "clean"
    credentialed_dir = tmp_path / "credentialed"
    clean_dir.mkdir()
    credentialed_dir.mkdir()
    (clean_dir / "soap_client.py").write_text(
        'from zeep import Client\n\nclient = Client("https://example.test/Service?wsdl")\n'
    )
    (credentialed_dir / "soap_client.py").write_text(
        'from zeep import Client\n\nclient = Client("https://example-user:FAKE_PASSWORD@example.test/Service?wsdl")\n'
    )
    clean = build_config(scan_repo(clean_dir))
    credentialed = build_config(scan_repo(credentialed_dir))

    assert credentialed[0]["adapters"][0]["config"]["wsdl_url"] == "https://example.test/Service?wsdl"
    assert clean == credentialed
    assert clean[0]["adapters"][0]["config"] == {
        "wsdl_url": "https://example.test/Service?wsdl",
        "operation_policy": "heuristic",
        "_commented_allowlist_operations": [],
        "_soap_policy_warning": (
            "the WSDL's operations could not be listed, so the generated config "
            "uses operation_policy: heuristic with a commented allowlist block. "
            "Run `legacy2mcp inspect` and switch to operation_policy: allowlist "
            "listing exactly the operations to expose."
        ),
        "allow_write_operations": False,
    }
    assert clean[1] == [REVIEW_TODO, POLICY_TODO]
