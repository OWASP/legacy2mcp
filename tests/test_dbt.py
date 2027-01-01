import json
import shutil
import sqlite3
from pathlib import Path

import pytest
import yaml

from legacy2mcp import cli
from legacy2mcp.config import load_config
from legacy2mcp.server import Legacy2McpApp


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "analytics"
    shutil.copytree(Path(__file__).parent / "fixtures" / "dbt", root / "target")
    (root / "dbt_project.yml").write_text("name: analytics\n")
    (root / "profiles.yml").write_text("password: PRIVATE_SECRET")
    return root


def test_dbt_init(project, capsys):
    out = project / "config.yaml"
    cli.main(["init", str(project), "--out", str(out)])
    stderr = capsys.readouterr().err
    assert "Detected: dbt project" in stderr
    assert "analytics_select_fct_orders" in stderr
    assert "analytics_select_users" in stderr
    assert "PRIVATE_SECRET" not in out.read_text()
    assert "analytics_select_raw" not in stderr
    assert "    # - name: raw" in out.read_text()
    assert out.with_suffix(".html").exists()
    load_config(str(out))
    db = yaml.safe_load(out.read_text())["adapters"][0]["config"]
    assert db["dialect"] == "postgres"
    assert db["dsn_env"] == "ANALYTICS_DSN"
    orders, users = db["tables"]
    assert orders["schema"] == "analytics"
    assert orders["description"] == "Orders after refunds"
    assert orders["columns"] == {"id": "Order key", "amount": "Net USD"}
    assert users["columns"] == {"id": "integer"}
    assert orders["operations"] == users["operations"] == ["select"]


def test_without_catalog(project):
    (project / "target/catalog.json").unlink()
    out = project / "config.yaml"
    cli.main(["init", str(project), "--out", str(out)])
    orders, = yaml.safe_load(out.read_text())["adapters"][0]["config"]["tables"]
    assert orders["columns"] == {"id": "Order key"}
    assert "Skipped users" in out.read_text()


@pytest.mark.parametrize("error", ["dbt parse", "bigquery"])
def test_dbt_errors(project, error, capsys):
    manifest = project / "target/manifest.json"
    if error == "bigquery":
        manifest.write_text(manifest.read_text().replace("postgres", "bigquery"))
    else:
        manifest.unlink()
    out = project / "config.yaml"
    with pytest.raises(SystemExit, match="1"):
        cli.main(["init", str(project), "--out", str(out)])
    assert error in capsys.readouterr().err
    assert not out.exists()


async def test_generated_config_reads_only_documented_columns(project, monkeypatch):
    monkeypatch.chdir(project)
    manifest = project / "target/manifest.json"
    data = json.loads(manifest.read_text())
    data["metadata"]["adapter_type"] = "sqlite"
    for node in data["nodes"].values():
        node["schema"] = "main"
    manifest.write_text(json.dumps(data))
    cli.main(["init", str(project), "--out", "config.yaml"])

    db = project / "warehouse.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE fct_orders (id INTEGER, amount INTEGER, private_note TEXT)")
        conn.execute("INSERT INTO fct_orders VALUES (1, 42, 'internal')")
        conn.execute("CREATE TABLE users (id INTEGER)")
    conn.close()
    monkeypatch.setenv("ANALYTICS_DSN", str(db))
    app = Legacy2McpApp(load_config("config.yaml"))
    try:
        result = await app._dispatch("analytics_select_fct_orders", {"limit": 1})
        assert json.loads(result[0].text) == [{"id": 1, "amount": 42}]
    finally:
        app.close()


@pytest.mark.parametrize(("adapter", "dialect"), [("sqlserver", "mssql"), ("snowflake", "snowflake")])
def test_dbt_dialect(project, adapter, dialect):
    manifest = project / "target/manifest.json"
    manifest.write_text(manifest.read_text().replace("postgres", adapter))
    out = project / "config.yaml"
    cli.main(["init", str(project), "--out", str(out)])
    assert yaml.safe_load(out.read_text())["adapters"][0]["config"]["dialect"] == dialect


def test_catalog_preserves_physical_column_spelling(project):
    catalog = project / "target/catalog.json"
    data = json.loads(catalog.read_text())
    data["nodes"]["model.analytics.orders"]["columns"]["id"]["name"] = "ID"
    catalog.write_text(json.dumps(data))
    out = project / "config.yaml"
    cli.main(["init", str(project), "--out", str(out)])
    orders = yaml.safe_load(out.read_text())["adapters"][0]["config"]["tables"][0]
    assert orders["columns"] == {"ID": "Order key", "amount": "Net USD"}

def test_staging_entry_can_be_enabled_after_review(project):
    manifest = project / "target/manifest.json"
    data = json.loads(manifest.read_text())
    raw = data["nodes"]["model.analytics.raw"]
    raw["schema"] = "staging"
    raw["description"] = "Raw rows\n- name: accidental"
    manifest.write_text(json.dumps(data))
    out = project / "config.yaml"
    cli.main(["init", str(project), "--out", str(out)])
    text = out.read_text()
    assert len(yaml.safe_load(text)["adapters"][0]["config"]["tables"]) == 2

    start = text.index("    # - name: raw")
    out.write_text(text[:start] + text[start:].replace("    # ", "    "))
    load_config(str(out))
    _, _, staging = yaml.safe_load(out.read_text())["adapters"][0]["config"]["tables"]
    assert staging == {
        "name": "raw",
        "schema": "staging",
        "description": raw["description"],
        "columns": {"secret": ""},
        "operations": ["select"],
    }

def test_staging_without_columns_has_no_template(project):
    manifest = project / "target/manifest.json"
    data = json.loads(manifest.read_text())
    del data["nodes"]["model.analytics.raw"]["columns"]
    manifest.write_text(json.dumps(data))
    out = project / "config.yaml"
    cli.main(["init", str(project), "--out", str(out)])
    assert "Skipped raw" in out.read_text()
    assert "- name: raw" not in out.read_text()
