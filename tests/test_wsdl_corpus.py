from __future__ import annotations

import hashlib
import json
import re
import socket
import urllib.request
from datetime import date
from pathlib import Path

import jsonschema
import pytest
import requests

from legacy2mcp.adapters.soap.adapter import SoapAdapter
from legacy2mcp.config import SoapAdapterSettings
from legacy2mcp.discovery.heuristics import looks_like_write

CORPUS_DIR = Path(__file__).parent / "fixtures" / "wsdl_corpus"
MANIFEST = json.loads((CORPUS_DIR / "manifest.json").read_text(encoding="utf-8"))
WSDLS = MANIFEST["wsdls"]

_ALLOWED_LICENSES = frozenset({"apache-2.0", "bsd-3-clause", "mit"})
_MAX_CORPUS_BYTES = 2 * 1024 * 1024


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("offline WSDL corpus tests must not access the network")

    monkeypatch.setattr(requests.Session, "request", fail)
    monkeypatch.setattr(requests.api, "request", fail)
    monkeypatch.setattr(urllib.request, "urlopen", fail)
    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket.socket, "connect_ex", fail)
    monkeypatch.setattr(socket, "create_connection", fail)


def _allowed_license(value: str) -> bool:
    return value.strip().lower() in _ALLOWED_LICENSES


def test_manifest_records_provenance_and_matches_files():
    assert 15 <= len(WSDLS) <= 20
    assert date.fromisoformat(MANIFEST["fetched_at"])

    recorded_files: set[str] = set()
    recorded_ids: set[str] = set()
    for entry in WSDLS:
        assert entry["id"] not in recorded_ids
        recorded_ids.add(entry["id"])

        path = CORPUS_DIR / entry["file"]
        assert path.is_file(), entry["file"]
        assert path.relative_to(CORPUS_DIR).parts[0] == "wsdls"
        assert entry["file"] not in recorded_files
        recorded_files.add(entry["file"])

        payload = path.read_bytes()
        assert entry["bytes"] == len(payload)
        assert entry["sha256"] == hashlib.sha256(payload).hexdigest()
        assert entry["title"]
        assert entry["wsdl_version"] == "1.1"
        assert entry["source_url"].startswith("https://raw.githubusercontent.com/")
        assert entry["repository_url"].startswith("https://github.com/")
        assert entry["source_path"] and not entry["source_path"].startswith("/")
        assert re.fullmatch(r"[0-9a-f]{40}", entry["commit"])
        assert entry["source_url"] == (
            entry["repository_url"].replace(
                "https://github.com/", "https://raw.githubusercontent.com/", 1
            )
            + "/"
            + entry["commit"]
            + "/"
            + entry["source_path"]
        )
        assert entry["license"] and _allowed_license(entry["license"])
        assert entry["license_url"].startswith("https://")
        assert date.fromisoformat(entry["fetched_at"])

    on_disk = {
        path.relative_to(CORPUS_DIR).as_posix() for path in (CORPUS_DIR / "wsdls").glob("*.wsdl")
    }
    assert recorded_files == on_disk
    assert sum(entry["bytes"] for entry in WSDLS) <= _MAX_CORPUS_BYTES


def test_corpus_contains_write_like_operations():
    write_names: set[str] = set()
    for entry in WSDLS:
        adapter = SoapAdapter(
            "corpus",
            SoapAdapterSettings(wsdl_url=str(CORPUS_DIR / entry["file"])),
        )
        write_names.update(name for name in adapter.operation_names() if looks_like_write(name))

    assert {"createAccount", "updateCustomer"} <= write_names


@pytest.mark.parametrize("entry", WSDLS, ids=[entry["id"] for entry in WSDLS])
def test_real_world_wsdl_reaches_valid_offline_tools(entry):
    settings = SoapAdapterSettings(wsdl_url=str(CORPUS_DIR / entry["file"]))
    assert settings.allow_write_operations is False
    adapter = SoapAdapter("corpus", settings)

    names = adapter.operation_names()
    assert names
    write_like = {name for name in names if looks_like_write(name)}

    tools = adapter.discover_tools()
    assert tools
    assert adapter.operation_names() == names

    report = adapter.operation_report()
    assert set(report["exposed"]) == {tool.metadata["wsdl_operation"] for tool in tools}
    hidden = {
        reason: set(hidden_names)
        for reason, hidden_names in report["hidden"].items()
        if hidden_names
    }
    expected_hidden = {"write_looking": write_like} if write_like else {}
    assert hidden == expected_hidden

    assert {tool.metadata["wsdl_operation"] for tool in tools} == set(names) - write_like
    for tool in tools:
        assert tool.name == f"corpus_{tool.metadata['wsdl_operation']}"
        assert re.fullmatch(r"[A-Za-z0-9_.-]+", tool.name)
        assert tool.metadata["write"] is False
        assert tool.metadata["wsdl_operation"] not in write_like

        schema = tool.input_schema
        assert schema["type"] == "object"
        assert set(schema.get("required", [])) <= set(schema.get("properties", {}))
        jsonschema.Draft202012Validator.check_schema(schema)
        json.dumps(schema, allow_nan=False)
