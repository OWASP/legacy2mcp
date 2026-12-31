"""generate for stored procedures: they go into a type: db adapter."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

from legacy2mcp.adapters.db.adapter import DbAdapter
from legacy2mcp.adapters.db.dialects import OracleDialect, SqlServerDialect
from legacy2mcp.analysis.generate import GenerateError, build_config
from legacy2mcp.analysis.generate.config import _PROCEDURE_DIALECTS
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.config import DbAdapterSettings, load_config

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"


def _adapters(result) -> dict:
    return {a["type"]: a["config"] for a in result.config["adapters"]}


def test_procedures_only_writes_just_a_db_adapter():
    result = build_config(run_analysis(FIXTURES / "tsql_payroll"))

    adapters = _adapters(result)
    assert list(adapters) == ["db"]
    assert adapters["db"]["dialect"] == "mssql"
    assert adapters["db"]["dsn_env"] == "LEGACY2MCP_DB_DSN"
    assert {p["name"] for p in adapters["db"]["procedures"]} == {"fn_NetPay", "usp_GetPayslip"}
    assert not any("base_url" in todo for todo in result.todos)


@pytest.mark.parametrize("allow_writes", [False, True])
def test_write_procedures_follow_allow_writes(allow_writes):
    analysis = run_analysis(FIXTURES / "tsql_payroll")

    result = build_config(analysis, flows=["dbo_usp_run_payroll"], allow_writes=allow_writes)

    db = _adapters(result)["db"]
    assert db["allow_write_operations"] is allow_writes
    assert db["procedures"] == [{"name": "usp_RunPayroll", "schema": "dbo", "read_only": False}]


def test_mixed_selection_writes_both_adapters(tmp_path):
    (tmp_path / "app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n\n"
        "@app.get('/orders')\ndef list_orders():\n    return []\n",
        encoding="utf-8",
    )
    procedure = FIXTURES / "tsql_payroll" / "procedures" / "usp_GetPayslip.sql"
    (tmp_path / "usp_GetPayslip.sql").write_text(procedure.read_text(encoding="utf-8"), encoding="utf-8")

    result = build_config(run_analysis(tmp_path))

    assert set(_adapters(result)) == {"rest", "db"}
    ids = [a["id"] for a in result.config["adapters"]]
    assert len(set(ids)) == 2


def test_standalone_oracle_procedure_uses_the_oracle_dialect(tmp_path):
    (tmp_path / "get_total.sql").write_text(
        "CREATE OR REPLACE PROCEDURE get_total IS\n  n NUMBER;\n"
        "BEGIN\n  SELECT COUNT(*) INTO n FROM invoices;\nEND get_total;\n/\n",
        encoding="utf-8",
    )

    result = build_config(run_analysis(tmp_path))

    db = _adapters(result)["db"]
    assert db["dialect"] == "oracle"
    assert db["procedures"] == [{"name": "get_total", "read_only": True}]


def test_packaged_oracle_procedures_are_skipped():
    analysis = run_analysis(FIXTURES / "plsql_billing")

    with pytest.raises(GenerateError, match="billing.get_balance"):
        build_config(analysis, flows=["billing_get_balance"])

         
def _load_fakes(name):
    """Reuse the fake database from the db adapter tests."""
    path = Path(__file__).parent / "adapters" / "db" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unknown_procedure_dialect_is_skipped(monkeypatch):
    analysis = run_analysis(FIXTURES / "tsql_payroll")
    # Stand in for an analyzer that generate has no dialect for yet.
    monkeypatch.delitem(_PROCEDURE_DIALECTS, "tsql")

    with pytest.raises(GenerateError, match="database dialect for tsql yet"):
        build_config(analysis)


def _tools(fixture, dialect, connection):
    [generated] = build_config(run_analysis(FIXTURES / fixture)).config["adapters"]
    settings = DbAdapterSettings.model_validate(generated["config"])
    adapter = DbAdapter(generated["id"], settings, dialect=dialect)
    adapter._conn = connection  # the fake stands in for a real database
    return {t.metadata["db_procedure"]: t for t in adapter.discover_tools()}


def test_generated_sql_server_config_gives_the_procedure_tools():
    fakes = _load_fakes("test_db_procedures_mssql")
    connection = fakes.FakeConnection({
        ("dbo", "fn_NetPay"): [fakes._param(1, "@gross", "int", kind="FN")],
        ("dbo", "usp_GetPayslip"): [fakes._param(1, "@employee_id", "int")],
    })

    tools = _tools("tsql_payroll", SqlServerDialect(), connection)

    assert set(tools) == {"dbo.fn_NetPay", "dbo.usp_GetPayslip"}
    assert set(tools["dbo.usp_GetPayslip"].input_schema["properties"]) == {"employee_id"}


def test_generated_oracle_config_gives_the_procedure_tools():
    fakes = _load_fakes("test_db_procedures_oracle")
    connection = fakes.FakeConnection({
        (None, "GET_INVOICE_TOTAL"): [
            fakes._arg(1, "P_CUSTOMER_ID", "NUMBER"),
            fakes._arg(2, "P_TOTAL", "NUMBER", "OUT"),
        ],
    })

    tools = _tools("plsql_standalone", OracleDialect(), connection)

    assert set(tools) == {"get_invoice_total"}
    assert set(tools["get_invoice_total"].input_schema["properties"]) == {"p_customer_id"}


@pytest.mark.parametrize("fixture", ["tsql_payroll", "plsql_standalone"])
def test_generated_config_loads_with_a_dummy_dsn(fixture, tmp_path, monkeypatch):
    monkeypatch.setenv("LEGACY2MCP_DB_DSN", "dummy")
    result = build_config(run_analysis(FIXTURES / fixture))
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(result.config), encoding="utf-8")

    [adapter] = load_config(str(path)).adapters

    assert adapter.type == "db"
    assert DbAdapterSettings.model_validate(adapter.config).dsn_env == "LEGACY2MCP_DB_DSN"
