"""operation_policy: heuristic | allowlist for the SOAP adapter (#241).

Offline throughout: operation names are Salesforce Partner WSDL names
(the verb list merged in #254), and the WSDLs are generated local files.
"""

from __future__ import annotations

import argparse
import json
import logging

import pytest
import yaml
from pydantic import ValidationError

from legacy2mcp.adapters.soap_adapter import SoapAdapter
from legacy2mcp.cli import _cmd_init, _cmd_inspect
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    ConfigError,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
    SoapAdapterSettings,
    load_config,
)
from legacy2mcp.discovery.classify import build_config
from legacy2mcp.discovery.generate import render_yaml
from legacy2mcp.discovery.llm import DEFAULT_BASE_URL, DEFAULT_MODEL
from legacy2mcp.discovery.scan import ScanResult, SoapFinding
from legacy2mcp.server import Legacy2McpApp, NoToolsError

READS = ["query", "describeSObjects", "getUserInfo"]
WRITES = [
    "sendEmail",
    "resetPassword",
    "merge",
    "upsert",
    "undelete",
    "emptyRecycleBin",
    "invalidateSessions",
    "process",
    "convertLead",
]


def _wsdl(operations: list[str]) -> str:
    types = messages = port = binding = ""
    for op in operations:
        types += (
            f'<xsd:element name="{op}"><xsd:complexType><xsd:sequence/>'
            f"</xsd:complexType></xsd:element>"
            f'<xsd:element name="{op}Response"><xsd:complexType><xsd:sequence>'
            f'<xsd:element name="result" type="xsd:string"/>'
            f"</xsd:sequence></xsd:complexType></xsd:element>"
        )
        messages += (
            f'<wsdl:message name="{op}In"><wsdl:part name="parameters" element="tns:{op}"/></wsdl:message>'
            f'<wsdl:message name="{op}Out"><wsdl:part name="parameters" element="tns:{op}Response"/></wsdl:message>'
        )
        port += (
            f'<wsdl:operation name="{op}"><wsdl:input message="tns:{op}In"/>'
            f'<wsdl:output message="tns:{op}Out"/></wsdl:operation>'
        )
        binding += (
            f'<wsdl:operation name="{op}"><soap:operation soapAction="urn:{op}"/>'
            f'<wsdl:input><soap:body use="literal"/></wsdl:input>'
            f'<wsdl:output><soap:body use="literal"/></wsdl:output></wsdl:operation>'
        )
    return f"""<?xml version="1.0"?>
<wsdl:definitions xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/"
                   xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"
                   xmlns:tns="urn:salesforce" xmlns:xsd="http://www.w3.org/2001/XMLSchema"
                   targetNamespace="urn:salesforce">
  <wsdl:types><xsd:schema targetNamespace="urn:salesforce" elementFormDefault="qualified">
    {types}
  </xsd:schema></wsdl:types>
  {messages}
  <wsdl:portType name="PartnerPort">{port}</wsdl:portType>
  <wsdl:binding name="PartnerBinding" type="tns:PartnerPort">
    <soap:binding transport="http://schemas.xmlsoap.org/soap/http"/>{binding}
  </wsdl:binding>
  <wsdl:service name="Partner">
    <wsdl:port name="PartnerPort" binding="tns:PartnerBinding">
      <soap:address location="http://127.0.0.1:9/partner"/>
    </wsdl:port>
  </wsdl:service>
</wsdl:definitions>
"""


@pytest.fixture()
def wsdl_path(tmp_path):
    path = tmp_path / "partner.wsdl"
    path.write_text(_wsdl(READS + WRITES))
    return str(path)


def _adapter(wsdl_url: str = "partner.wsdl", **settings) -> SoapAdapter:
    return SoapAdapter("sf", SoapAdapterSettings(wsdl_url=wsdl_url, **settings))


def _app(tmp_path, adapters, **kwargs) -> Legacy2McpApp:
    config = Legacy2McpConfig(
        server=ServerConfig(name="test-policy"),
        adapters=adapters,
        security=SecurityConfig(
            audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))
        ),
    )
    return Legacy2McpApp(config, **kwargs)


def _soap_adapter_config(wsdl_url: str, **settings) -> AdapterConfig:
    return AdapterConfig(
        id="sf", type="soap", config={"wsdl_url": wsdl_url, **settings}
    )


# --- the truth table -------------------------------------------------------
# (settings, operation, expected hidden reason or None when exposed)
TRUTH_TABLE = [
    # heuristic, no include list: every read is a candidate, writes gated
    ({}, "query", None),
    ({}, "describeSObjects", None),
    ({}, "sendEmail", "write_looking"),
    ({"allow_write_operations": True}, "sendEmail", None),
    ({"include_operations": []}, "query", None),
    ({"include_operations": []}, "merge", "write_looking"),
    # heuristic with an include list: it narrows, but never enables a write
    ({"include_operations": ["query"]}, "query", None),
    ({"include_operations": ["query"]}, "describeSObjects", "not_in_include_operations"),
    ({"include_operations": ["sendEmail"]}, "sendEmail", "write_looking"),
    (
        {"include_operations": ["sendEmail"], "allow_write_operations": True},
        "sendEmail",
        None,
    ),
    # allowlist: only exact listed names are candidates
    (
        {"operation_policy": "allowlist", "include_operations": ["query"]},
        "query",
        None,
    ),
    (
        {"operation_policy": "allowlist", "include_operations": ["query"]},
        "describeSObjects",
        "not_in_allowlist",
    ),
    (
        {"operation_policy": "allowlist", "include_operations": ["query"]},
        "sendEmail",
        "not_in_allowlist",
    ),
    # allowlist only narrows: a listed write still needs writes on
    (
        {"operation_policy": "allowlist", "include_operations": ["sendEmail"]},
        "sendEmail",
        "write_looking",
    ),
    (
        {
            "operation_policy": "allowlist",
            "include_operations": ["sendEmail"],
            "allow_write_operations": True,
        },
        "sendEmail",
        None,
    ),
    # exact, case-sensitive matching -- no case-insensitive fallback
    (
        {"operation_policy": "allowlist", "include_operations": ["Query"]},
        "query",
        "not_in_allowlist",
    ),
    # exclude_operations is a veto in both modes, even listed + writes on
    ({"exclude_operations": ["query"]}, "query", "excluded"),
    (
        {
            "operation_policy": "allowlist",
            "include_operations": ["query", "sendEmail"],
            "exclude_operations": ["query", "sendEmail"],
            "allow_write_operations": True,
        },
        "query",
        "excluded",
    ),
    (
        {
            "operation_policy": "allowlist",
            "include_operations": ["query", "sendEmail"],
            "exclude_operations": ["query", "sendEmail"],
            "allow_write_operations": True,
        },
        "sendEmail",
        "excluded",
    ),
]


@pytest.mark.parametrize("settings,operation,reason", TRUTH_TABLE)
def test_operation_policy_truth_table(settings, operation, reason):
    adapter = _adapter(**settings)
    assert adapter._hidden_reason(operation) == reason
    assert adapter._operation_is_enabled(operation) is (reason is None)


def test_operation_policy_defaults_to_heuristic():
    assert SoapAdapterSettings(wsdl_url="partner.wsdl").operation_policy == "heuristic"


@pytest.mark.parametrize("include", [None, []])
def test_allowlist_without_include_operations_is_a_config_error(include):
    with pytest.raises(ValidationError, match="allowlist requires a non-empty"):
        SoapAdapterSettings(
            wsdl_url="partner.wsdl",
            operation_policy="allowlist",
            include_operations=include,
        )


def test_allowlist_without_include_operations_fails_at_config_load(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "adapters:\n"
        "  - id: sf\n"
        "    type: soap\n"
        "    config:\n"
        "      wsdl_url: partner.wsdl\n"
        "      operation_policy: allowlist\n"
    )
    with pytest.raises(ConfigError, match="allowlist requires a non-empty"):
        load_config(str(config_path))


def test_unknown_operation_policy_is_a_config_error():
    with pytest.raises(ValidationError):
        SoapAdapterSettings(wsdl_url="partner.wsdl", operation_policy="denylist")


# --- discovery against a real (local) WSDL ---------------------------------


def test_allowlist_discovery_exposes_only_listed_reads(wsdl_path):
    adapter = _adapter(
        wsdl_path,
        operation_policy="allowlist",
        include_operations=["query", "sendEmail", "describeSObjects"],
        exclude_operations=["describeSObjects"],
    )
    assert [tool.name for tool in adapter.discover_tools()] == ["sf_query"]
    adapter.close()


def test_allowlist_listed_write_exposed_only_with_writes_on(wsdl_path):
    settings = {
        "operation_policy": "allowlist",
        "include_operations": ["query", "sendEmail"],
    }
    adapter = _adapter(wsdl_path, **settings)
    assert [tool.name for tool in adapter.discover_tools()] == ["sf_query"]
    adapter.close()

    adapter = _adapter(wsdl_path, allow_write_operations=True, **settings)
    assert [tool.name for tool in adapter.discover_tools()] == [
        "sf_query",
        "sf_sendEmail",
    ]
    adapter.close()


def test_operation_report_groups_hidden_by_reason(wsdl_path):
    adapter = _adapter(
        wsdl_path,
        operation_policy="allowlist",
        include_operations=["query", "sendEmail", "Query", "noSuchOperation"],
        exclude_operations=["describeSObjects"],
    )
    adapter.discover_tools()
    report = adapter.operation_report()
    adapter.close()

    assert report["operation_policy"] == "allowlist"
    assert report["exposed"] == ["query"]
    assert report["hidden"]["excluded"] == ["describeSObjects"]
    assert report["hidden"]["write_looking"] == ["sendEmail"]
    assert report["hidden"]["not_in_allowlist"] == [
        "getUserInfo",
        *[name for name in WRITES if name != "sendEmail"],
    ]
    # "Query" differs only by case and still matches nothing.
    assert report["unmatched_include_operations"] == ["Query", "noSuchOperation"]


# --- inspect ----------------------------------------------------------------


def _write_config(tmp_path, wsdl_path, **settings) -> str:
    config = {
        "server": {"name": "test-policy"},
        "adapters": [
            {
                "id": "sf",
                "type": "soap",
                "config": {"wsdl_url": wsdl_path, **settings},
            }
        ],
        "security": {"audit": {"enabled": False}},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    return str(path)


def test_inspect_lists_exposed_hidden_and_unmatched(tmp_path, wsdl_path, capsys):
    config_path = _write_config(
        tmp_path,
        wsdl_path,
        operation_policy="allowlist",
        include_operations=["query", "sendEmail", "Query"],
        exclude_operations=["describeSObjects"],
    )
    _cmd_inspect(argparse.Namespace(config=config_path, tool=None))
    captured = capsys.readouterr()

    tools = json.loads(captured.out)
    assert "sf_query" in [tool["name"] for tool in tools]
    assert "SOAP adapter 'sf' operations (operation_policy: allowlist)" in captured.err
    assert "exposed: query" in captured.err
    assert "hidden (not in allowlist): getUserInfo" in captured.err
    assert (
        "hidden (write-looking, allow_write_operations is false): sendEmail"
        in captured.err
    )
    assert "hidden (excluded by exclude_operations): describeSObjects" in captured.err
    assert "include_operations name 'Query' matches no operation" in captured.err


def test_inspect_succeeds_with_zero_tools(tmp_path, wsdl_path, capsys):
    config_path = _write_config(
        tmp_path,
        wsdl_path,
        operation_policy="allowlist",
        include_operations=["sendEmail"],
    )
    _cmd_inspect(argparse.Namespace(config=config_path, tool=None))
    captured = capsys.readouterr()

    tools = json.loads(captured.out)
    assert [tool["name"] for tool in tools] == ["describe_capabilities"]
    assert "0 exposed" in captured.err
    assert "exposed: none" in captured.err


# --- startup: warn per adapter, fail only when the server has nothing ------


def test_startup_fails_when_whole_server_has_no_tools(tmp_path, wsdl_path, caplog):
    with caplog.at_level(logging.WARNING):
        with pytest.raises(NoToolsError, match="inspect"):
            _app(
                tmp_path,
                [
                    _soap_adapter_config(
                        wsdl_path,
                        operation_policy="allowlist",
                        include_operations=["sendEmail"],
                    )
                ],
            )
    assert "SOAP adapter 'sf' exposed no tools" in caplog.text


def test_startup_warns_but_starts_when_another_adapter_has_tools(
    tmp_path, wsdl_path, caplog
):
    rest = AdapterConfig(
        id="orders",
        type="rest",
        config={
            "base_url": "http://127.0.0.1:9",
            "endpoints": [{"name": "list_orders", "method": "GET", "path": "/orders"}],
        },
    )
    with caplog.at_level(logging.WARNING):
        app = _app(
            tmp_path,
            [
                _soap_adapter_config(
                    wsdl_path,
                    operation_policy="allowlist",
                    include_operations=["sendEmail"],
                ),
                rest,
            ],
        )
    try:
        assert "orders_list_orders" in app._tools
        assert "SOAP adapter 'sf' exposed no tools" in caplog.text
        assert "inspect" in caplog.text
    finally:
        app.close()


def test_startup_warns_about_unmatched_include_names(tmp_path, wsdl_path, caplog):
    with caplog.at_level(logging.WARNING):
        app = _app(
            tmp_path,
            [
                _soap_adapter_config(
                    wsdl_path,
                    operation_policy="allowlist",
                    include_operations=["query", "Query"],
                )
            ],
        )
    try:
        assert "sf_query" in app._tools
        assert "include_operations name 'Query' matches no operation" in caplog.text
    finally:
        app.close()


# --- init generation ---------------------------------------------------------


def _generated(operation_names):
    scan = ScanResult(soap=SoapFinding(wsdl_url="partner.wsdl", file="client.py"))
    config, todos = build_config(scan, soap_operations=operation_names)
    return config, todos, render_yaml(config, "test", todos)


def test_init_config_defaults_to_allowlist_of_reads():
    config, _todos, text = _generated(READS + WRITES)
    adapter_config = config["adapters"][0]["config"]
    assert adapter_config["operation_policy"] == "allowlist"
    assert adapter_config["include_operations"] == READS
    assert adapter_config["allow_write_operations"] is False

    parsed = yaml.safe_load(text)
    parsed_config = parsed["adapters"][0]["config"]
    assert parsed_config["operation_policy"] == "allowlist"
    assert parsed_config["include_operations"] == READS
    # Render hints never reach the file as keys; writes are comments.
    assert not any(key.startswith("_") for key in parsed_config)
    for name in WRITES:
        assert f"# - {name}" in text
    assert "TODO review: write-looking operations are not included" in text
    Legacy2McpConfig.model_validate(parsed)


def test_init_config_with_zero_reads_falls_back_to_heuristic():
    config, _todos, text = _generated(WRITES)
    adapter_config = config["adapters"][0]["config"]
    assert adapter_config["operation_policy"] == "heuristic"
    assert "include_operations" not in adapter_config
    assert "no read-looking SOAP operations" in adapter_config["_soap_policy_warning"]

    parsed = yaml.safe_load(text)
    assert parsed["adapters"][0]["config"]["operation_policy"] == "heuristic"
    assert "# operation_policy: allowlist" in text
    assert "#   - sendEmail" in text
    # Never an empty allowlist that would fail to load.
    Legacy2McpConfig.model_validate(parsed)


def test_init_config_with_unknown_operations_falls_back_to_heuristic():
    config, _todos, text = _generated(None)
    adapter_config = config["adapters"][0]["config"]
    assert adapter_config["operation_policy"] == "heuristic"
    assert "_soap_policy_warning" in adapter_config
    parsed = yaml.safe_load(text)
    assert "# operation_policy: allowlist" in text
    assert "#   - <read-operation>" in text
    Legacy2McpConfig.model_validate(parsed)


def _init_args(**overrides) -> argparse.Namespace:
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
        max_pages=25,
        max_depth=2,
        github_url=None,
        local_path=None,
        from_contract=None,
        github_token_env=None,
        llm_api_key_env=None,
        llm_base_url=DEFAULT_BASE_URL,
        llm_model=DEFAULT_MODEL,
        scan_only=True,
        out="./config.yaml",
        html_out=None,
        no_html_report=True,
        no_chat=True,
        auth=None,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_init_from_wsdl_prefills_allowlist(tmp_path, wsdl_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    out_path = tmp_path / "config.yaml"
    _cmd_init(_init_args(wsdl_url=wsdl_path, out=str(out_path)))

    settings = load_config(str(out_path)).adapters[0].soap_settings()
    assert settings.operation_policy == "allowlist"
    assert settings.include_operations == READS
    assert settings.allow_write_operations is False
    text = out_path.read_text()
    assert "# - sendEmail" in text
    assert "warning:" not in capsys.readouterr().err


def test_init_from_zero_read_wsdl_warns_and_stays_loadable(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    writes_wsdl = tmp_path / "writes.wsdl"
    writes_wsdl.write_text(_wsdl(WRITES))
    out_path = tmp_path / "config.yaml"
    _cmd_init(_init_args(wsdl_url=str(writes_wsdl), out=str(out_path)))

    settings = load_config(str(out_path)).adapters[0].soap_settings()
    assert settings.operation_policy == "heuristic"
    assert not settings.include_operations
    assert "no read-looking SOAP operations" in capsys.readouterr().err
    assert "# operation_policy: allowlist" in out_path.read_text()


def test_init_from_unreadable_wsdl_warns_and_stays_loadable(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    out_path = tmp_path / "config.yaml"
    _cmd_init(
        _init_args(wsdl_url=str(tmp_path / "missing.wsdl"), out=str(out_path))
    )

    settings = load_config(str(out_path)).adapters[0].soap_settings()
    assert settings.operation_policy == "heuristic"
    err = capsys.readouterr().err
    assert "could not list operations from the WSDL" in err
    assert "operation_policy: heuristic" in err
