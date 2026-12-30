from __future__ import annotations

import pytest

from legacy2mcp.config import Legacy2McpConfig
from legacy2mcp.discovery.classify import build_config_from_contract
from legacy2mcp.discovery.contract import ContractError, ContractField, ContractOperation, LegacyInterfaceContract


def _contract(*operations: ContractOperation) -> LegacyInterfaceContract:
    return LegacyInterfaceContract(source_label="test", generated_at="2026-01-01T00:00:00+00:00", operations=list(operations))


def test_builds_rest_config_from_invocable_operations():
    contract = _contract(
        ContractOperation(
            name="get_order",
            source_kind="rest",
            method="GET",
            path="/orders/{id}",
            confidence="high",
            fields=[ContractField(name="id", location="path", type="integer", required=True)],
        ),
        ContractOperation(name="create_order", source_kind="rest", method="POST", path="/orders", confidence="medium"),
    )
    config, todos = build_config_from_contract(contract)

    assert config["adapters"][0]["type"] == "rest"
    endpoints = config["adapters"][0]["config"]["endpoints"]
    by_name = {e["name"]: e for e in endpoints}
    assert by_name["get_order"]["write"] is False
    assert by_name["create_order"]["write"] is True
    assert any("write operation" in t for t in todos)
    Legacy2McpConfig.model_validate(config)


def test_mixed_rest_and_db_proc_contract_converts_rest_and_skips_db_proc_with_a_todo():
    contract = _contract(
        ContractOperation(name="get_order", source_kind="rest", method="GET", path="/orders"),
        ContractOperation(name="update_status", source_kind="db_proc", notes=["No runtime adapter supports stored procedures yet."]),
    )
    config, todos = build_config_from_contract(contract)

    assert config["adapters"][0]["type"] == "rest"
    assert [e["name"] for e in config["adapters"][0]["config"]["endpoints"]] == ["get_order"]
    [todo] = [t for t in todos if "update_status" in t]
    assert "also has REST operations" in todo
    assert "--stored-procs" in todo
    assert "No runtime adapter" not in todo


def test_mixed_invocable_source_kinds_rejected():
    contract = _contract(
        _queue_op("order-events", "write"),
        ContractOperation(name="apply_discount", source_kind="db_proc"),
    )
    with pytest.raises(ContractError, match="mixes invocable source kinds"):
        build_config_from_contract(contract)


def _queue_op(name, side_effect, fields=(), **kwargs) -> ContractOperation:
    return ContractOperation(
        name=name, source_kind="queue", queue_name=name, side_effect=side_effect, fields=list(fields), **kwargs
    )


def test_queue_contract_builds_a_queue_config_with_writes_off():
    contract = _contract(
        _queue_op(
            "order-events",
            "write",
            [
                ContractField(name="orderId", location="body", type="integer", required=True),
                ContractField(name="status", location="body", type="string", needs_review=True),
            ],
            description="Order status changes.",
        ),
        _queue_op("audit-log", "read"),
        _queue_op("commands", "unknown"),
    )
    config, todos = build_config_from_contract(contract)

    adapter = config["adapters"][0]
    assert adapter["type"] == "queue"
    assert adapter["config"]["broker"] == "rabbitmq"
    assert adapter["config"]["url_env"] == "LEGACY_AMQP_URL"
    assert adapter["config"]["allow_write_operations"] is False
    by_name = {q["name"]: q for q in adapter["config"]["queues"]}
    assert by_name["order-events"]["direction"] == "write"
    assert by_name["order-events"]["description"] == "Order status changes."
    assert by_name["order-events"]["fields"] == [
        {"name": "orderId", "type": "integer", "required": True},
        {"name": "status", "type": "string", "required": False},
    ]
    assert by_name["audit-log"]["direction"] == "read"
    assert by_name["commands"]["direction"] == "both"  # unknown -> both tools
    assert any("LEGACY_AMQP_URL" in t for t in todos)
    assert any("2 queue(s) can be published to" in t for t in todos)
    assert any("'status' on queue 'order-events'" in t for t in todos)

    settings = Legacy2McpConfig.model_validate(config).adapters[0].queue_settings()
    assert [q.name for q in settings.queues] == ["order-events", "audit-log", "commands"]


def test_mixed_rest_and_queue_contract_converts_rest_and_skips_queues_with_a_todo():
    contract = _contract(
        ContractOperation(name="get_order", source_kind="rest", method="GET", path="/orders"),
        _queue_op("order-events", "write", notes=["No runtime adapter supports queues yet."]),
    )
    config, todos = build_config_from_contract(contract)

    assert config["adapters"][0]["type"] == "rest"
    assert [e["name"] for e in config["adapters"][0]["config"]["endpoints"]] == ["get_order"]
    [todo] = [t for t in todos if "order-events" in t]
    assert "also has REST operations" in todo
    assert "--queue-config" in todo
    assert "No runtime adapter" not in todo  # a stale note from an old contract isn't repeated


def test_db_proc_contract_builds_a_db_config_with_writes_off():
    contract = LegacyInterfaceContract(
        source_label="mssql database (sales)",
        generated_at="2026-01-01T00:00:00+00:00",
        operations=[
            ContractOperation(
                name="apply_discount",
                source_kind="db_proc",
                db_object="dbo.apply_discount",
                side_effect="write",
                description="Applies a discount.",
                needs_review=True,
            ),
            ContractOperation(
                name="get_total",
                source_kind="db_proc",
                db_object="get_total",
                side_effect="read",
            ),
            ContractOperation(
                name="sync_orders",
                source_kind="db_proc",
                db_object="sync_orders",
                side_effect="unknown",
            ),
            ContractOperation(
                name="apply_discount_dup",
                source_kind="db_proc",
                db_object="sales.apply_discount",
                side_effect="write",
            ),
        ],
    )
    config, todos = build_config_from_contract(contract)

    adapter = config["adapters"][0]
    assert adapter["type"] == "db"
    assert adapter["config"]["dialect"] == "mssql"
    assert adapter["config"]["dsn_env"] == "LEGACY_DB_DSN"
    assert adapter["config"]["allow_write_operations"] is False

    by_name = {p["name"]: p for p in adapter["config"]["procedures"]}
    assert list(by_name) == ["apply_discount", "get_total", "sync_orders"]
    assert by_name["apply_discount"]["schema"] == "dbo"
    assert by_name["apply_discount"]["read_only"] is False
    assert by_name["apply_discount"]["description"] == "Applies a discount."
    assert by_name["get_total"]["schema"] == "sales"
    assert by_name["get_total"]["read_only"] is True
    assert by_name["sync_orders"]["read_only"] is False  # unknown -> hidden by default

    assert any("LEGACY_DB_DSN" in t for t in todos)
    assert any("2 procedure(s)" in t for t in todos)
    assert any("duplicate stored procedure 'apply_discount'" in t for t in todos)
    assert any("Review stored procedure 'apply_discount'" in t for t in todos)

    settings = Legacy2McpConfig.model_validate(config).adapters[0].db_settings()
    assert settings.dialect == "mssql"
    assert [p.name for p in settings.procedures] == ["apply_discount", "get_total", "sync_orders"]


def test_db_proc_contract_with_unknown_source_label_defaults_dialect_with_todo():
    contract = _contract(ContractOperation(name="apply_discount", source_kind="db_proc"))
    config, todos = build_config_from_contract(contract)

    assert config["adapters"][0]["config"]["dialect"] == "postgres"
    assert any("config.dialect" in t for t in todos)
    Legacy2McpConfig.model_validate(config)


@pytest.mark.parametrize("label", ["mysql database (shop)", "db2 database (default schema)"])
def test_db_proc_contract_rejects_unsupported_dialect(label):
    contract = LegacyInterfaceContract(
        source_label=label,
        generated_at="2026-01-01T00:00:00+00:00",
        operations=[ContractOperation(name="apply_discount", source_kind="db_proc")],
    )
    with pytest.raises(ContractError, match="postgres, mssql, oracle"):
        build_config_from_contract(contract)


def test_db_proc_skips_oracle_packaged_and_invalid_procedure_names():
    contract = LegacyInterfaceContract(
        source_label="oracle database (FINANCE)",
        generated_at="2026-01-01T00:00:00+00:00",
        operations=[
            ContractOperation(name="GET_BALANCE", source_kind="db_proc", db_object="GET_BALANCE", side_effect="read"),
            ContractOperation(name="FINANCE.PAY", source_kind="db_proc", db_object="FINANCE.PAY"),
            ContractOperation(name="BILLING.APPLY_PAYMENT", source_kind="db_proc", db_object="BILLING.APPLY_PAYMENT"),
            ContractOperation(name="BILLING.FIND#1", source_kind="db_proc", db_object="BILLING.FIND#1"),
            ContractOperation(name="bad-name", source_kind="db_proc", db_object="bad-name"),
        ],
    )
    config, todos = build_config_from_contract(contract)

    procs = config["adapters"][0]["config"]["procedures"]
    assert procs == [{"name": "GET_BALANCE", "read_only": True, "schema": "FINANCE"}]
    assert any("FINANCE.PAY" in t and "standalone Oracle" in t for t in todos)
    assert any("BILLING.APPLY_PAYMENT" in t and "standalone Oracle" in t for t in todos)
    assert any("BILLING.FIND#1" in t and "standalone Oracle" in t for t in todos)
    assert any("bad-name" in t and "not a valid procedure identifier" in t for t in todos)
    Legacy2McpConfig.model_validate(config)


def test_db_proc_skips_multi_dot_names():
    contract = LegacyInterfaceContract(
        source_label="mssql database (sales)",
        generated_at="2026-01-01T00:00:00+00:00",
        operations=[
            ContractOperation(name="get_total", source_kind="db_proc", db_object="get_total", side_effect="read"),
            ContractOperation(name="apply_discount", source_kind="db_proc", db_object="erp.dbo.apply_discount"),
        ],
    )
    config, todos = build_config_from_contract(contract)

    procs = config["adapters"][0]["config"]["procedures"]
    assert [p["name"] for p in procs] == ["get_total"]
    assert any("erp.dbo.apply_discount" in t and "schema.procedure" in t for t in todos)
    Legacy2McpConfig.model_validate(config)


def test_db_proc_all_skipped_raises_contract_error():
    contract = LegacyInterfaceContract(
        source_label="oracle database (BILLING)",
        generated_at="2026-01-01T00:00:00+00:00",
        operations=[
            ContractOperation(name="BILLING.APPLY_PAYMENT", source_kind="db_proc", db_object="BILLING.APPLY_PAYMENT"),
        ],
    )
    with pytest.raises(ContractError, match="No convertible stored procedures"):
        build_config_from_contract(contract)


@pytest.mark.parametrize("label", ["postgres database (sales) (prod)", "postgres (copy)"])
def test_db_proc_ignores_ambiguous_parentheses_in_source_label(label):
    contract = LegacyInterfaceContract(
        source_label=label,
        generated_at="2026-01-01T00:00:00+00:00",
        operations=[ContractOperation(name="get_total", source_kind="db_proc", side_effect="read")],
    )
    config, _ = build_config_from_contract(contract)
    assert "schema" not in config["adapters"][0]["config"]["procedures"][0]
    Legacy2McpConfig.model_validate(config)


def test_no_invocable_operations_raises_with_clear_message():
    contract = _contract()
    with pytest.raises(ContractError, match="no operations"):
        build_config_from_contract(contract)


def test_unknown_side_effect_falls_back_to_method_and_name_heuristic():
    # Regression: an operation with side_effect="unknown" (the field's own
    # default -- what a hand-built or future contract source could leave
    # unset) must NOT be silently exposed as a safe read just because
    # nothing explicitly said "write". A non-GET method is still gated.
    contract = _contract(
        ContractOperation(name="create_order", source_kind="rest", method="POST", path="/orders"),
        ContractOperation(name="deleteWidget", source_kind="rest", method="GET", path="/widgets/1"),
        ContractOperation(name="get_widget", source_kind="rest", method="GET", path="/widgets/1"),
    )
    config, _ = build_config_from_contract(contract)
    by_name = {e["name"]: e for e in config["adapters"][0]["config"]["endpoints"]}

    assert by_name["create_order"]["write"] is True  # non-GET method
    assert by_name["deleteWidget"]["write"] is True  # write-verb name, even though method is GET
    assert by_name["get_widget"]["write"] is False


def test_explicit_read_side_effect_is_trusted_even_for_non_get():
    # An importer that's actually confident (GET with no write-verb name)
    # explicitly says "read" -- that should be trusted outright, not
    # re-second-guessed by the heuristic.
    contract = _contract(ContractOperation(name="get_order", source_kind="rest", method="GET", path="/orders", side_effect="read"))
    config, _ = build_config_from_contract(contract)
    assert config["adapters"][0]["config"]["endpoints"][0]["write"] is False


def test_base_url_defaults_to_replace_me_for_a_non_url_source():
    contract = _contract(ContractOperation(name="get_order", source_kind="rest", method="GET", path="/orders"))
    config, todos = build_config_from_contract(contract)
    assert config["adapters"][0]["config"]["base_url"] == "REPLACE_ME_BASE_URL"
    assert any("base_url" in t for t in todos)


def test_base_url_is_derived_from_a_url_source_label():
    # discovery/webpage.py's source_label is always the live URL it
    # fetched -- that host is already known, so init --from-contract
    # shouldn't leave a REPLACE_ME placeholder (or the TODO for it) when
    # it doesn't have to.
    contract = LegacyInterfaceContract(
        source_label="https://example.com/some/page",
        generated_at="2026-01-01T00:00:00+00:00",
        operations=[ContractOperation(name="get_home", source_kind="rest", method="GET", path="/")],
    )
    config, todos = build_config_from_contract(contract)
    assert config["adapters"][0]["config"]["base_url"] == "https://example.com"
    assert not any("base_url" in t for t in todos)


def test_enum_and_confidence_survive_into_config():
    contract = _contract(
        ContractOperation(
            name="find",
            source_kind="rest",
            method="GET",
            path="/pets",
            confidence="high",
            error_codes=["404"],
            fields=[ContractField(name="status", location="query", type="string", enum=["available", "sold"])],
        )
    )
    config, _ = build_config_from_contract(contract)
    endpoint = config["adapters"][0]["config"]["endpoints"][0]
    assert endpoint["confidence"] == "high"
    assert endpoint["error_codes"] == ["404"]
    assert endpoint["params"][0]["enum"] == ["available", "sold"]
    Legacy2McpConfig.model_validate(config)
