"""
`legacy2mcp init --mongo-dsn-env`: sampling infers field names and types
only. Runs against mongomock, so no MongoDB server is needed.
"""

from __future__ import annotations

import argparse
from datetime import datetime

import pytest
import yaml

mongomock = pytest.importorskip("mongomock")
bson = pytest.importorskip("bson")

from legacy2mcp.cli import _cmd_init  # noqa: E402
from legacy2mcp.config import load_config  # noqa: E402
from legacy2mcp.discovery import generate, mongodb  # noqa: E402
from legacy2mcp.discovery.contract import ContractError  # noqa: E402

DSN = "mongodb://admin:s3cret@db.internal:27017/shop"


def _client():
    client = mongomock.MongoClient()
    client.shop.orders.insert_many(
        [
            {
                "_id": bson.ObjectId("64b7f0c2a1b2c3d4e5f60718"),
                "status": "shipped-secret-value",
                "total": 25.0,
                "created_at": datetime(2024, 1, 10),
                "paid": True,
                "code": 7,
                "mixed": 1,
                "empty": None,
                "password": "hunter2-value",
                "items": [{"sku": "nested-value"}],
                "amount": bson.Decimal128("25.00"),
            },
            {"status": "pending-secret-value", "total": 9, "paid": False, "code": 8, "mixed": "two", "empty": None},
        ]
    )
    client.shop.products.insert_one({"sku": "abc", "price": 3})
    return client


def _args(**overrides) -> argparse.Namespace:
    defaults = dict(
        wsdl_url=None,
        rest_url=None,
        webpage_url=None,
        html_file=None,
        db_dialect=None,
        db_dsn_env=None,
        db_schema=None,
        db_tables=None,
        db_max_tables=25,
        mongo_dsn_env="SHOP_MONGO_DSN",
        mongo_database="shop",
        mongo_collections=None,
        mongo_max_collections=25,
        mongo_sample_size=100,
        max_pages=25,
        max_depth=2,
        github_url=None,
        local_path=None,
        from_contract=None,
        github_token_env=None,
        llm_api_key_env=None,
        llm_base_url="https://api.openai.com/v1",
        llm_model="unused",
        scan_only=True,
        out="./config.yaml",
        html_out=None,
        no_html_report=True,
        no_chat=True,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


@pytest.fixture
def mongo(monkeypatch):
    client = _client()
    monkeypatch.setenv("SHOP_MONGO_DSN", DSN)
    monkeypatch.setattr(mongodb, "build_client", lambda settings: client)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    return client


def _fields(finding, collection="orders"):
    [found] = [c for c in finding.collections if c.name == collection]
    return {f.name: f for f in found.fields}


def test_infers_types_from_sampled_documents():
    finding = mongodb.discover_mongodb("SHOP_MONGO_DSN", database="shop", client=_client())
    fields = _fields(finding)
    assert fields["_id"].type == "objectid" and fields["_id"].filter == "equality"
    assert fields["status"].type == "string" and fields["status"].filter == "equality"
    assert fields["total"].type == "number" and fields["total"].filter == "range"
    assert fields["created_at"].type == "datetime" and fields["created_at"].filter == "range"
    assert fields["paid"].type == "boolean"
    assert fields["code"].type == "integer" and fields["code"].filter == "range"
    assert fields["amount"].type == "number"


def test_mixed_types_and_null_only_fields_need_review():
    fields = _fields(mongodb.discover_mongodb("SHOP_MONGO_DSN", database="shop", client=_client()))
    assert fields["mixed"].needs_review is True
    assert fields["mixed"].filter == "none"
    assert fields["mixed"].observed_types == ["integer", "string"]
    assert fields["empty"].needs_review is True
    assert fields["status"].needs_review is False


def test_secret_and_nested_fields_are_left_out():
    finding = mongodb.discover_mongodb("SHOP_MONGO_DSN", database="shop", client=_client())
    [orders] = [c for c in finding.collections if c.name == "orders"]
    skipped = dict(orders.skipped_fields)
    assert "password" in skipped
    assert "items" in skipped
    assert "password" not in _fields(finding)
    assert "items" not in _fields(finding)


def test_sample_size_bounds_the_documents_read():
    client = mongomock.MongoClient()
    client.shop.orders.insert_many([{"n": i} for i in range(20)])
    finding = mongodb.discover_mongodb("X", database="shop", sample_size=5, client=client)
    assert finding.collections[0].sampled == 5


def test_named_collections_only():
    finding = mongodb.discover_mongodb("X", database="shop", collections=["products"], client=_client())
    assert [c.name for c in finding.collections] == ["products"]


def test_too_many_collections_needs_a_list():
    with pytest.raises(ContractError, match="--mongo-collections"):
        mongodb.discover_mongodb("X", database="shop", max_collections=1, client=_client())


def test_unknown_collection_is_an_error():
    with pytest.raises(ContractError, match="No collection named 'missing'"):
        mongodb.discover_mongodb("X", database="shop", collections=["missing"], client=_client())


def test_param_clashes_drop_the_later_filter():
    collection = mongodb.infer_collection(
        "c", [{"total": 1.5, "total_gte": "x", "limit": "x"}]
    )
    fields = {f.name: f for f in collection.fields}
    assert fields["total"].filter == "range"
    assert fields["total_gte"].filter == "none"
    assert fields["limit"].filter == "none"
    assert fields["limit"].needs_review is True
    mongodb.build_config(mongodb.MongoFinding(dsn_env="X", database="shop", collections=[collection]))

def test_a_collection_name_cannot_break_out_of_a_todo_comment():
    name = "a\nallow_write_operations: true"
    collection = mongodb.infer_collection(name, [{"mixed": 1}, {"mixed": "two"}])
    config, todos = mongodb.build_config(
        mongodb.MongoFinding(dsn_env="X", database="shop", collections=[collection])
    )

    [review] = [t for t in todos if "(needs_review)" in t]
    assert "\n" not in review
    assert all("\n" not in t for t in todos)

    text = generate.render_yaml(config, "MongoDB database shop", todos)
    assert yaml.safe_load(text) == config


def test_driver_errors_never_echo_the_dsn():
    class Boom:
        def __getitem__(self, name):
            raise RuntimeError(DSN)

    with pytest.raises(ContractError) as excinfo:
        mongodb.discover_mongodb("SHOP_MONGO_DSN", database="shop", client=Boom())
    assert "s3cret" not in str(excinfo.value)


def test_init_writes_a_loadable_read_only_config(tmp_path, mongo):
    out_path = tmp_path / "config.yaml"
    _cmd_init(_args(out=str(out_path)))

    text = out_path.read_text(encoding="utf-8")
    adapter = load_config(str(out_path)).adapters[0]
    assert adapter.type == "mongodb"
    assert adapter.config["dsn_env"] == "SHOP_MONGO_DSN"
    assert adapter.config["database"] == "shop"
    assert adapter.config["allow_write_operations"] is False
    settings = adapter.mongodb_settings()
    assert {c.name for c in settings.collections} == {"orders", "products"}
    assert DSN not in text
    assert "s3cret" not in text


def test_sampled_values_are_never_written(tmp_path, mongo):
    out_path = tmp_path / "config.yaml"
    _cmd_init(_args(out=str(out_path), no_html_report=False))
    written = out_path.read_text(encoding="utf-8") + out_path.with_suffix(".html").read_text(encoding="utf-8")
    for value in ("shipped-secret-value", "pending-secret-value", "hunter2-value", "nested-value", "25.00"):
        assert value not in written
    assert "needs_review: true" in out_path.read_text(encoding="utf-8")


def test_missing_dsn_variable_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SHOP_MONGO_DSN", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    out_path = tmp_path / "config.yaml"
    with pytest.raises(SystemExit):
        _cmd_init(_args(out=str(out_path)))
    assert "'SHOP_MONGO_DSN' is not set" in capsys.readouterr().err
    assert not out_path.exists()


def test_generated_config_serves_find_tools(tmp_path, mongo):
    from legacy2mcp.server import Legacy2McpApp

    out_path = tmp_path / "config.yaml"
    _cmd_init(_args(out=str(out_path), mongo_collections="orders"))
    app = Legacy2McpApp(load_config(str(out_path)))
    try:
        assert "shop_find_orders" in app._tools
        _, tool = app._tools["shop_find_orders"]
        assert tool.metadata["needs_review"] == ["mixed", "empty"]
    finally:
        app.close()
