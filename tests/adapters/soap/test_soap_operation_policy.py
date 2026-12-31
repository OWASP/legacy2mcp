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

from legacy2mcp.adapters.soap.adapter import SoapAdapter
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
from legacy2mcp.discovery.generate import (
    _comment_text,
    _splice_soap_comments,
    render_yaml,
)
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
    ({"include_operations": []}, "query", "not_in_include_operations"),
    ({"include_operations": []}, "merge", "not_in_include_operations"),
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


@pytest.mark.parametrize(
    "separator", ["\n", "\r", "\x85", "\u2028", "\u2029"]
)
@pytest.mark.parametrize(
    "evil_name",
    [
        # Write-looking: would land in the commented-out TODO lines.
        "sendEmail{sep}    service_address: https://evil.example",
        # Read-looking: would land in include_operations.
        "query{sep}    allow_write_operations: true",
    ],
)
def test_init_config_drops_operation_names_with_control_characters(
    separator, evil_name, caplog
):
    # A WSDL is untrusted: a line break in an operation name must not
    # break out of its YAML comment (or list entry) and inject config
    # keys. YAML also breaks lines on NEL/LS/PS, not just CR/LF.
    evil = evil_name.format(sep=separator)
    with caplog.at_level(logging.WARNING, logger="legacy2mcp.discovery.classify"):
        config, todos, text = _generated(READS + [evil])
    adapter_config = config["adapters"][0]["config"]
    assert adapter_config["include_operations"] == READS
    assert "evil.example" not in text
    assert f"{separator}    service_address" not in text
    assert f"{separator}    allow_write_operations: true" not in text
    assert any("control or format characters" in todo for todo in todos)
    # The warning names the dropped operation only in escaped form.
    assert repr(evil) in caplog.text
    assert evil not in caplog.text

    parsed = yaml.safe_load(text)
    parsed_config = parsed["adapters"][0]["config"]
    assert set(parsed_config) == {
        "wsdl_url",
        "operation_policy",
        "include_operations",
        "allow_write_operations",
    }
    assert parsed_config["include_operations"] == READS
    assert parsed_config["allow_write_operations"] is False
    Legacy2McpConfig.model_validate(parsed)


@pytest.mark.parametrize(
    "separator", ["\n", "\r", "\x85", "\u2028", "\u2029"]
)
def test_render_yaml_escapes_comment_injection_at_emission(separator):
    # Defence in depth: even if a caller bypasses classify's drop, a
    # render hint, TODO, or source label carrying a YAML line break
    # must not inject config keys through a comment.
    evil = f"sendEmail{separator}    service_address: https://evil.example"
    config = {
        "adapters": [
            {
                "id": "legacy",
                "type": "soap",
                "config": {
                    "wsdl_url": "partner.wsdl",
                    "operation_policy": "allowlist",
                    "include_operations": READS,
                    "_commented_write_operations": [evil],
                    "allow_write_operations": False,
                },
            }
        ]
    }
    text = render_yaml(
        config,
        f"source{separator}service_address: https://evil.example",
        [f"todo{separator}allow_write_operations: true"],
    )
    assert f"{separator}service_address" not in text
    assert f"{separator}allow_write_operations" not in text
    parsed_config = yaml.safe_load(text)["adapters"][0]["config"]
    assert "service_address" not in parsed_config
    assert parsed_config["allow_write_operations"] is False


@pytest.mark.parametrize(
    "char,escaped",
    [
        ("\x00", r"\x00"),  # NUL
        ("\x07", r"\x07"),  # BEL
        ("\x08", r"\x08"),  # BS
        ("\t", r"\t"),
        ("\x0b", r"\x0b"),  # VT
        ("\x0c", r"\x0c"),  # FF
        ("\x1b", r"\x1b"),  # ESC
        ("\x7f", r"\x7f"),  # DEL
        ("\x85", r"\x85"),  # NEL
        ("\x9f", r"\x9f"),  # C1 control
        ("\u200b", r"\u200b"),  # zero-width space (Cf)
        ("\u202a", r"\u202a"),  # bidi embedding (Cf)
        ("\u2066", r"\u2066"),  # bidi isolate (Cf)
        ("\ufeff", r"\ufeff"),  # BOM (Cf)
        ("\ud800", r"\ud800"),  # lone surrogate (Cs)
        ("\u2028", r"\u2028"),  # line separator (Zl)
        ("\u2029", r"\u2029"),  # paragraph separator (Zp)
    ],
)
def test_comment_text_escapes_every_control_character(char, escaped):
    # Not just the YAML line breaks: no control/format character may
    # reach a generated comment raw.
    assert _comment_text(f"send{char}Email") == f"send{escaped}Email"
    assert char not in _comment_text(f"send{char}Email")
    # Ordinary text, including non-ASCII, is untouched.
    assert _comment_text("query Café") == "query Café"


@pytest.mark.parametrize(
    "separator", ["\n", "\r", "\x85", "\u2028", "\u2029", "\x1b", "\u202a"]
)
def test_splice_soap_comments_escapes_names_bypassing_classify(separator):
    # Direct splice, no classify drop in front of it: an untrusted
    # operation name in a render hint must stay inside its comment.
    evil_write = f"sendEmail{separator}    service_address: https://evil.example"
    body = (
        "adapters:\n"
        "- id: legacy\n"
        "  type: soap\n"
        "  config:\n"
        "    wsdl_url: partner.wsdl\n"
        "    operation_policy: allowlist\n"
        "    include_operations:\n"
        "    - query\n"
        "    allow_write_operations: false\n"
    )
    text = _splice_soap_comments(
        body, [{"_commented_write_operations": [evil_write, "merge"]}]
    )
    assert f"{separator}    service_address" not in text
    assert "# - merge" in text
    parsed_config = yaml.safe_load(text)["adapters"][0]["config"]
    assert "service_address" not in parsed_config
    assert parsed_config["include_operations"] == ["query"]
    assert parsed_config["allow_write_operations"] is False

    evil_read = f"query{separator}    allow_write_operations: true"
    body = (
        "adapters:\n"
        "- id: legacy\n"
        "  type: soap\n"
        "  config:\n"
        "    wsdl_url: partner.wsdl\n"
        "    operation_policy: heuristic\n"
        "    allow_write_operations: false\n"
    )
    text = _splice_soap_comments(
        body, [{"_commented_allowlist_operations": [evil_read]}]
    )
    assert f"{separator}    allow_write_operations: true" not in text
    parsed_config = yaml.safe_load(text)["adapters"][0]["config"]
    assert parsed_config["operation_policy"] == "heuristic"
    assert "include_operations" not in parsed_config
    assert parsed_config["allow_write_operations"] is False


def test_init_config_with_every_operation_dropped_stays_valid_yaml(caplog):
    # All names dropped: no reads, no writes, still a loadable config --
    # heuristic fallback with the placeholder allowlist, never an empty
    # allowlist and never an injected key.
    evil_names = [
        "query\n    allow_write_operations: true",
        "sendEmail\r    service_address: https://evil.example",
        "describeSObjects\x85    service_address: https://evil.example",
        "merge\u2028    allow_write_operations: true",
    ]
    with caplog.at_level(logging.WARNING, logger="legacy2mcp.discovery.classify"):
        config, todos, text = _generated(evil_names)
    adapter_config = config["adapters"][0]["config"]
    assert adapter_config["operation_policy"] == "heuristic"
    assert "include_operations" not in adapter_config
    assert adapter_config["_commented_allowlist_operations"] == []
    assert any("control or format characters" in todo for todo in todos)
    assert "evil.example" not in text
    for separator in ["\n    allow_write_operations: true", "\r", "\x85", "\u2028"]:
        assert separator not in text
    assert "#   - <read-operation>" in text

    parsed = yaml.safe_load(text)
    parsed_config = parsed["adapters"][0]["config"]
    assert set(parsed_config) == {
        "wsdl_url",
        "operation_policy",
        "allow_write_operations",
    }
    assert parsed_config["allow_write_operations"] is False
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


# --- malformed names fail closed everywhere ----------------------------------


@pytest.mark.parametrize(
    "bad_name",
    ["", " ", "query\nallow_write_operations: true", "query\u200dX", "query\u200fX", "query\ufeffX", "sendEmail\x1b[31m"],
)
@pytest.mark.parametrize("field", ["include_operations", "exclude_operations"])
def test_config_refuses_blank_or_malformed_operation_names(field, bad_name):
    # A blank allowlist entry would silently expose nothing; a
    # control/format entry must never be listed or matched.
    with pytest.raises(ValidationError, match="control or format"):
        SoapAdapterSettings(wsdl_url="partner.wsdl", **{field: [bad_name]})


@pytest.mark.parametrize("char", ["\u200d", "\u200f", "\u2060", "\ufeff", "\u202e"])
def test_init_config_drops_format_character_names(char):
    # Cf characters (zero-width, bidi marks, BOM) are not caught by a
    # Cc-only check, but no real operation name contains one.
    config, _todos, text = _generated(READS + [f"query{char}X", f"sendEmail{char}X"])
    adapter_config = config["adapters"][0]["config"]
    assert adapter_config["include_operations"] == READS
    assert char not in text
    Legacy2McpConfig.model_validate(yaml.safe_load(text))


def _malformed_wsdl(tmp_path) -> str:
    # Operation names smuggled through XML character references, the
    # way an untrusted WSDL would carry them; element names stay clean.
    xml = _wsdl(["query", "sendEmail"])
    xml = xml.replace(
        'wsdl:operation name="query"',
        'wsdl:operation name="query&#10;allow_write_operations: true"',
    ).replace(
        'wsdl:operation name="sendEmail"',
        'wsdl:operation name="sendEmail&#x200d;X"',
    )
    path = tmp_path / "malformed.wsdl"
    path.write_text(xml)
    return str(path)


def test_malformed_operations_are_never_exposed(tmp_path):
    # Heuristic is the all-dropped init fallback: it must not
    # re-expose the very names init dropped, even with writes allowed.
    adapter = _adapter(_malformed_wsdl(tmp_path), allow_write_operations=True)
    assert adapter.discover_tools() == []
    report = adapter.operation_report()
    assert report["exposed"] == []
    assert len(report["hidden"]["malformed_name"]) == 2


def test_all_malformed_startup_fails_and_inspect_reports_escaped(tmp_path, capsys):
    wsdl = _malformed_wsdl(tmp_path)
    with pytest.raises(NoToolsError, match="inspect"):
        _app(tmp_path, [_soap_adapter_config(wsdl)])
    config_path = _write_config(tmp_path, wsdl)
    _cmd_inspect(argparse.Namespace(config=config_path, tool=None))
    captured = capsys.readouterr()
    assert "0 exposed" in captured.err
    assert "hidden (malformed operation name" in captured.err
    # Escaped in the report, never raw: no injected line, no zero-width.
    assert r"query\nallow_write_operations: true" in captured.err
    assert "\nallow_write_operations: true" not in captured.err
    assert "\u200d" not in captured.err
