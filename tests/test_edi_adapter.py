"""Offline tests for the read-only EDI X12 / UN/EDIFACT adapter."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.edi_adapter import EdiAdapter, parse_edi_document
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    EdiAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "edi"


def _copy_fixtures(target_dir: Path, names: list[str] | None = None) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    for src in sorted(FIXTURES_DIR.iterdir()):
        if names is None or src.name in names:
            shutil.copy2(src, target_dir / src.name)
    return target_dir


def _settings(folder_path: Path, **folder_overrides) -> EdiAdapterSettings:
    folder = {
        "name": "inbound",
        "path": str(folder_path),
        **folder_overrides,
    }
    return EdiAdapterSettings(folders=[folder])


def test_discover_tools_exposes_closed_read_only_schemas(tmp_path):
    inbound = _copy_fixtures(tmp_path / "inbound")
    adapter = EdiAdapter("edi", _settings(inbound))

    tools = adapter.discover_tools()
    by_name = {tool.name: tool for tool in tools}
    assert set(by_name) == {"edi_list_documents", "edi_get_document"}

    for tool in tools:
        assert tool.input_schema["additionalProperties"] is False
        assert tool.input_schema["properties"]["folder"]["enum"] == ["inbound"]
        assert tool.metadata["adapter_type"] == "edi"
        assert tool.metadata["side_effect"] == "read"


def test_write_folders_never_exposed_even_when_writes_enabled(tmp_path):
    inbound = _copy_fixtures(tmp_path / "outbound")
    settings = EdiAdapterSettings(
        allow_write_operations=True,
        folders=[{"name": "outbound", "path": str(inbound), "write": True}],
    )
    adapter = EdiAdapter("edi", settings)
    assert adapter.discover_tools() == []


def test_settings_reject_duplicate_folders_and_blank_values():
    with pytest.raises(ValidationError, match="duplicate folder name"):
        EdiAdapterSettings(
            folders=[
                {"name": "dup", "path": "/tmp/a"},
                {"name": "dup", "path": "/tmp/b"},
            ]
        )

    with pytest.raises(ValidationError):
        EdiAdapterSettings(folders=[{"name": "   ", "path": "/tmp/a"}])


def test_list_and_parse_x12_documents(tmp_path):
    inbound = _copy_fixtures(
        tmp_path / "inbound", ["po_850.x12", "invoice_810.x12", "asn_856.x12"]
    )
    adapter = EdiAdapter("edi", _settings(inbound, format="x12"))

    listed = asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))
    assert listed["folder"] == "inbound"
    assert listed["count"] == 3
    assert [d["filename"] for d in listed["documents"]] == [
        "asn_856.x12",
        "invoice_810.x12",
        "po_850.x12",
    ]

    filtered = asyncio.run(
        adapter.invoke(
            "edi_list_documents",
            {"folder": "inbound", "transaction_set": "850", "limit": 5},
        )
    )
    assert filtered["count"] == 1
    assert filtered["documents"][0]["filename"] == "po_850.x12"
    assert filtered["documents"][0]["control_number"] == "000000001"

    po = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "po_850.x12"}
        )
    )
    assert po["format"] == "x12"
    assert po["interchange"]["sender_id"] == "SENDER1"
    tx = po["transaction_sets"][0]
    assert tx["transaction_set"] == "850"
    assert tx["summary"]["purchase_order_number"] == "PO-2026-1001"
    assert tx["summary"]["line_items"][0]["quantity"] == "25"

    inv = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "invoice_810.x12"}
        )
    )
    assert inv["transaction_sets"][0]["summary"]["invoice_number"] == "INV-9001"
    assert inv["transaction_sets"][0]["summary"]["total_amount_cents"] == "48750"

    asn = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "asn_856.x12"}
        )
    )
    assert asn["transaction_sets"][0]["summary"]["shipment_id"] == "SHIP-777"


def test_list_and_parse_edifact_documents_with_release_escape(tmp_path):
    inbound = _copy_fixtures(
        tmp_path / "inbound", ["orders.edifact", "invoic.edifact"]
    )
    adapter = EdiAdapter("edi", _settings(inbound, format="edifact"))

    listed = asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))
    assert listed["count"] == 2
    assert [d["transaction_sets"] for d in listed["documents"]] == [
        ["INVOIC"],
        ["ORDERS"],
    ]

    orders = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "orders.edifact"}
        )
    )
    assert orders["format"] == "edifact"
    assert orders["interchange"]["sender_id"] == "BUYER1"
    tx = orders["transaction_sets"][0]
    assert tx["transaction_set"] == "ORDERS"
    assert tx["summary"]["document_number"] == "PO-EDIFACT-42"
    assert tx["summary"]["parties"][0]["name"] == "Acme GmbH'Berlin"

    invoic = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "invoic.edifact"}
        )
    )
    assert invoic["transaction_sets"][0]["summary"]["monetary_amounts"][0] == {
        "qualifier": "77",
        "amount": "487.50",
        "currency": "EUR",
    }


def test_transaction_set_and_format_allowlists_enforced(tmp_path):
    inbound = _copy_fixtures(tmp_path / "inbound")
    adapter = EdiAdapter(
        "edi",
        _settings(inbound, format="x12", transaction_sets=["850"]),
    )

    listed = asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))
    assert [d["filename"] for d in listed["documents"]] == ["po_850.x12"]

    with pytest.raises(AdapterError, match="not in allowlist"):
        asyncio.run(
            adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "invoice_810.x12"}
            )
        )

    with pytest.raises(AdapterError, match="Expected X12"):
        asyncio.run(
            adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "orders.edifact"}
            )
        )

    with pytest.raises(AdapterError, match="not allowlisted"):
        asyncio.run(
            adapter.invoke(
                "edi_list_documents", {"folder": "inbound", "transaction_set": "810"}
            )
        )


def test_path_traversal_symlink_escape_and_size_caps(tmp_path):
    inbound = _copy_fixtures(tmp_path / "inbound", ["po_850.x12"])
    outside = tmp_path / "secret.edi"
    shutil.copy2(FIXTURES_DIR / "po_850.x12", outside)
    symlink = inbound / "escape.edi"
    symlink.symlink_to(outside)

    bad_ext = inbound / "notes.json"
    bad_ext.write_text("{}", encoding="utf-8")

    corrupt = inbound / "broken.edi"
    corrupt.write_text("not-an-edi-file", encoding="utf-8")

    adapter = EdiAdapter("edi", _settings(inbound))

    for bad_name in ["../secret.edi", "sub/po_850.x12", "..", ".", "escape.edi"]:
        with pytest.raises(AdapterError):
            asyncio.run(
                adapter.invoke(
                    "edi_get_document", {"folder": "inbound", "filename": bad_name}
                )
            )

    with pytest.raises(AdapterError, match="extension"):
        asyncio.run(
            adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "notes.json"}
            )
        )

    with pytest.raises(AdapterError, match="Unrecognized EDI format"):
        asyncio.run(
            adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "broken.edi"}
            )
        )

    tiny_adapter = EdiAdapter("edi", EdiAdapterSettings(folders=[{"name": "inbound", "path": str(inbound)}], max_file_bytes=32))
    with pytest.raises(AdapterError, match="max_file_bytes"):
        asyncio.run(
            tiny_adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "po_850.x12"}
            )
        )


def test_missing_directory_and_malformed_envelopes():
    adapter = EdiAdapter(
        "edi",
        EdiAdapterSettings(folders=[{"name": "inbound", "path": "/nonexistent/edi/dir"}]),
    )
    with pytest.raises(AdapterError, match="does not exist"):
        asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))

    with pytest.raises(AdapterError, match="missing 106-character ISA"):
        parse_edi_document("ISA*00*short~", "x12")

    with pytest.raises(AdapterError, match="missing UNB/UNH"):
        parse_edi_document("UNA:+.? 'UNZ+0+1'", "edifact")


def test_server_end_to_end_call_is_audited(tmp_path):
    inbound = _copy_fixtures(tmp_path / "inbound", ["po_850.x12", "orders.edifact"])
    audit_path = tmp_path / "audit.jsonl"

    adapter_cfg = AdapterConfig(
        id="partner_edi",
        type="edi",
        config={
            "folders": [
                {
                    "name": "inbound",
                    "path": str(inbound),
                    "transaction_sets": ["850", "ORDERS"],
                }
            ]
        },
    )
    assert isinstance(build_adapter(adapter_cfg), EdiAdapter)

    config = Legacy2McpConfig(
        server=ServerConfig(name="edi-test"),
        adapters=[adapter_cfg],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit_path))),
    )
    app = Legacy2McpApp(config)
    try:
        assert "partner_edi_list_documents" in app._tools
        assert "partner_edi_get_document" in app._tools

        result = asyncio.run(
            app._dispatch(
                "partner_edi_get_document",
                {"folder": "inbound", "filename": "po_850.x12"},
            )
        )
        payload = json.loads(result[0].text)
        assert payload["transaction_sets"][0]["transaction_set"] == "850"

        events = [
            json.loads(line)["event"]
            for line in audit_path.read_text(encoding="utf-8").strip().splitlines()
        ]
        assert "tool_call_start" in events
        assert "tool_call_success" in events
    finally:
        app.close()
