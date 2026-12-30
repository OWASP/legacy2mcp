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

from legacy2mcp.adapters.rest.adapter import RestAdapter
from legacy2mcp.config import Legacy2McpConfig, RestAdapterSettings
from legacy2mcp.discovery.classify import build_config_from_contract
from legacy2mcp.discovery.heuristics import looks_like_write
from legacy2mcp.discovery.openapi import contract_from_spec, load_spec_from_file

CORPUS_DIR = Path(__file__).parent / "fixtures" / "openapi_corpus"
MANIFEST = json.loads((CORPUS_DIR / "manifest.json").read_text(encoding="utf-8"))
SPECS = MANIFEST["specs"]

_ALLOWED_LICENSES = frozenset(
    {
        "apache 2.0",
        "bsd-3-clause",
        "cc-by",
        "cc-by 4.0",
        "cc0 1.0",
        "creative commons attribution 3.0",
        "creative commons attribution 3.0 australia",
        "mit",
        "mit license",
        "u.s. public domain license",
    }
)
_MAX_CORPUS_BYTES = 6 * 1024 * 1024


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("offline OpenAPI corpus tests must not access the network")

    monkeypatch.setattr(requests.Session, "request", fail)
    monkeypatch.setattr(requests.api, "request", fail)
    monkeypatch.setattr(urllib.request, "urlopen", fail)
    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket.socket, "connect_ex", fail)
    monkeypatch.setattr(socket, "create_connection", fail)


def _load_spec(entry: dict) -> dict:
    return json.loads((CORPUS_DIR / entry["file"]).read_text(encoding="utf-8"))


def _allowed_license(value: str) -> bool:
    return value.strip().lower() in _ALLOWED_LICENSES


def _local_ref_graph(spec: dict) -> dict[str, set[str]]:
    nodes: dict[str, object] = {}
    for name, node in (spec.get("definitions") or {}).items():
        nodes[f"#/definitions/{name}"] = node
    components = spec.get("components") or {}
    if isinstance(components, dict):
        for section, entries in components.items():
            if not isinstance(entries, dict):
                continue
            for name, node in entries.items():
                nodes[f"#/components/{section}/{name}"] = node

    graph: dict[str, set[str]] = {key: set() for key in nodes}

    def collect(value, refs: set[str]) -> None:
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref in nodes:
                refs.add(ref)
            for child in value.values():
                collect(child, refs)
        elif isinstance(value, list):
            for child in value:
                collect(child, refs)

    for key, node in nodes.items():
        collect(node, graph[key])
    return graph


def _has_ref_cycle(graph: dict[str, set[str]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        if any(visit(child) for child in graph[node]):
            return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(visit(node) for node in graph if node not in visited)


def _contains_key(value, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_contains_key(child, key) for child in value.values())
    if isinstance(value, list):
        return any(_contains_key(child, key) for child in value)
    return False


def _has_path_level_parameters(spec: dict) -> bool:
    paths = spec.get("paths") or {}
    return any(
        isinstance(item, dict) and isinstance(item.get("parameters"), list) and item["parameters"]
        for item in paths.values()
    )


def test_manifest_records_provenance_and_matches_files():
    assert len(SPECS) >= 20
    assert date.fromisoformat(MANIFEST["fetched_at"])
    recorded_files = set()
    for entry in SPECS:
        path = CORPUS_DIR / entry["file"]
        assert path.is_file(), entry["file"]
        assert path.relative_to(CORPUS_DIR).parts[0] == "specs"
        assert entry["file"] not in recorded_files
        recorded_files.add(entry["file"])

        payload = path.read_bytes()
        assert entry["bytes"] == len(payload)
        assert entry["sha256"] == hashlib.sha256(payload).hexdigest()
        assert entry["source_url"].startswith("https://")
        assert entry["license"] and _allowed_license(entry["license"])
        assert date.fromisoformat(entry["fetched_at"])
        assert re.fullmatch(r"\d+\.\d+(?:\.\d+)?", entry["version"])

    on_disk = {
        path.relative_to(CORPUS_DIR).as_posix()
        for path in (CORPUS_DIR / "specs").glob("*.json")
    }
    assert recorded_files == on_disk


def test_corpus_covers_dialects_and_awkward_shapes():
    specs = [(entry, _load_spec(entry)) for entry in SPECS]
    families = {"2.0": 0, "3.0": 0, "3.1": 0}
    for entry, spec in specs:
        actual = str(spec.get("openapi") or spec.get("swagger"))
        assert actual == entry["version"]
        family = ".".join(actual.split(".")[:2])
        assert family in families, f"unsupported OpenAPI dialect {actual}"
        families[family] += 1

    assert all(count >= 1 for count in families.values())
    assert any(_has_ref_cycle(_local_ref_graph(spec)) for _, spec in specs)
    assert any(_contains_key(spec, "allOf") for _, spec in specs)
    assert any(_contains_key(spec, "oneOf") for _, spec in specs)
    assert any(_has_path_level_parameters(spec) for _, spec in specs)
    assert max(entry["bytes"] for entry in SPECS) >= 1_000_000
    assert sum(entry["bytes"] for entry in SPECS) <= _MAX_CORPUS_BYTES


@pytest.mark.parametrize("entry", SPECS, ids=[entry["id"] for entry in SPECS])
def test_real_world_spec_reaches_valid_offline_tools(entry):
    spec = load_spec_from_file(str(CORPUS_DIR / entry["file"]))
    contract = contract_from_spec(spec, entry["file"])
    assert contract.operations

    config, _todos = build_config_from_contract(contract)
    Legacy2McpConfig.model_validate(config)
    adapter_config = config["adapters"][0]["config"]
    assert adapter_config["allow_write_operations"] is False

    settings = RestAdapterSettings.model_validate(adapter_config)
    assert [endpoint.name for endpoint in settings.endpoints] == [
        operation.name for operation in contract.operations
    ]
    assert len({endpoint.name for endpoint in settings.endpoints}) == len(settings.endpoints)

    write_like = {
        operation.name
        for operation in contract.operations
        if (operation.method or "GET").upper() != "GET" or looks_like_write(operation.name)
    }
    for operation, endpoint in zip(contract.operations, settings.endpoints):
        if operation.name in write_like:
            assert endpoint.write is True
            assert endpoint.is_write is True
        else:
            assert endpoint.write is False
            assert endpoint.is_write is False

    adapter = RestAdapter("corpus", settings)
    tools = adapter.discover_tools()
    expected_names = {
        f"corpus_{operation.name}"
        for operation in contract.operations
        if operation.name not in write_like
    }
    hidden_names = {f"corpus_{name}" for name in write_like}
    actual_names = {tool.name for tool in tools}
    assert actual_names == expected_names
    assert actual_names.isdisjoint(hidden_names)

    for tool in tools:
        assert re.fullmatch(r"[A-Za-z0-9_.-]+", tool.name)
        assert tool.input_schema["type"] == "object"
        assert set(tool.input_schema.get("required", [])) <= set(
            tool.input_schema.get("properties", {})
        )
        jsonschema.Draft202012Validator.check_schema(tool.input_schema)
        json.dumps(tool.input_schema, allow_nan=False)


def test_remote_ref_is_left_unresolved_without_network(tmp_path):
    spec = {
        "openapi": "3.0.0",
        "paths": {
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "https://example.invalid/Order.json"}
                            }
                        }
                    },
                }
            }
        },
    }
    path = tmp_path / "remote-ref.json"
    path.write_text(json.dumps(spec), encoding="utf-8")

    contract = contract_from_spec(load_spec_from_file(str(path)), str(path))

    [operation] = contract.operations
    assert operation.name == "createOrder"
    assert operation.fields == []
