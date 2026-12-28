"""REST params whose names aren't valid tool argument names, such as OData's
`$top` (#415). The Anthropic API only accepts `^[a-zA-Z0-9_.-]{1,64}$` as a
property key, so Claude skipped (or failed on) every tool with such a param."""

from __future__ import annotations

import logging

import pytest

from legacy2mcp.adapters.rest_adapter import RestAdapter
from legacy2mcp.config import REST_ARGUMENT_NAME, Legacy2McpConfig, RestAdapterSettings
from legacy2mcp.discovery.classify import build_config, build_config_from_contract
from legacy2mcp.discovery.openapi import _routes_from_spec, contract_from_spec
from legacy2mcp.discovery.scan import ScanResult

BASE_URL = "http://127.0.0.1:9"

_ODATA_SPEC = {
    "openapi": "3.0.0",
    "paths": {
        "/A_BusinessPartner": {
            "get": {
                "operationId": "getBusinessPartners",
                "parameters": [
                    {"name": "$top", "in": "query", "schema": {"type": "integer"}},
                    {"name": "$select", "in": "query", "schema": {"type": "string"}},
                    {"name": "$filter", "in": "query", "schema": {"type": "string"}},
                ],
                "responses": {"200": {}},
            }
        }
    },
}


def _params(config: dict) -> list[dict]:
    return config["adapters"][0]["config"]["endpoints"][0]["params"]


def _tool(config: dict):
    Legacy2McpConfig.model_validate(config)         # the generated config loads
    settings = RestAdapterSettings.model_validate(config["adapters"][0]["config"])
    [tool] = RestAdapter("legacy", settings).discover_tools()
    return tool


@pytest.mark.parametrize("build", ["contract", "openapi_url"])
def test_odata_params_get_valid_argument_names(build):
    if build == "contract":                         # init --from-contract / a local OpenAPI file
        config, todos = build_config_from_contract(contract_from_spec(_ODATA_SPEC, "odata.json"))
    else:                                           # init --rest-url
        config, todos = build_config(ScanResult(routes=_routes_from_spec(_ODATA_SPEC)), base_url=BASE_URL)

    assert [(p["name"], p["wire_name"]) for p in _params(config)] == [
        ("top", "$top"), ("select", "$select"), ("filter", "$filter"),
    ]
    assert sum("is exposed as argument 'top'" in todo for todo in todos) == 1
    tool = _tool(config)
    assert all(REST_ARGUMENT_NAME.fullmatch(key) for key in tool.input_schema["properties"])
    assert tool.metadata["param_wire_names"] == {"top": "$top", "select": "$select", "filter": "$filter"}


async def test_backend_receives_the_original_names(monkeypatch):
    import requests

    seen = {}

    class _Resp:
        content = b"[]"
        headers = {"Content-Type": "application/json"}

        def raise_for_status(self):
            return None

        def json(self):
            return []

    def fake_request(method, url, params=None, json=None, **kwargs):
        seen.update(url=url, params=params, json=json)
        return _Resp()

    monkeypatch.setattr(requests, "request", fake_request)
    adapter = RestAdapter("legacy", RestAdapterSettings.model_validate({
        "base_url": BASE_URL,
        "endpoints": [{
            "name": "partners", "path": "/A_BusinessPartner('{$key}')/to_Address",
            "params": [
                {"name": "key", "wire_name": "$key", "location": "path", "type": "string"},
                {"name": "top", "wire_name": "$top", "location": "query", "type": "integer", "required": False},
                {"name": "select", "wire_name": "$select", "location": "query", "required": False},
            ],
        }],
    }))
    [tool] = adapter.discover_tools()
    await adapter.invoke(tool.name, {"key": "11", "top": 5, "select": "City"})
    assert seen["params"] == {"$top": 5, "$select": "City"}
    assert seen["url"] == f"{BASE_URL}/A_BusinessPartner('11')/to_Address"


def test_init_does_not_guess_a_name_on_a_clash():
    spec = {
        "openapi": "3.0.0",
        "paths": {"/items": {"get": {
            "operationId": "listItems",
            "parameters": [
                {"name": "top", "in": "query", "schema": {"type": "integer"}},
                {"name": "$top", "in": "query", "schema": {"type": "integer"}},
                {"name": "$" + "x" * 70, "in": "query", "schema": {"type": "string"}},
                {"name": "$$", "in": "query", "schema": {"type": "string"}},
            ],
            "responses": {"200": {}},
        }}},
    }
    config, todos = build_config_from_contract(contract_from_spec(spec, "items.json"))
    assert [(p["name"], p.get("wire_name")) for p in _params(config)] == [
        ("top", None),
        ("$top", None),                             # left for a person to name
        ("x" * 64, "$" + "x" * 70),
        ("param", "$$"),
    ]
    assert sum("'top' is already used by another param" in todo for todo in todos) == 1
    Legacy2McpConfig.model_validate(config)         # still loads


def test_two_params_with_one_argument_name_are_refused():
    with pytest.raises(ValueError, match=r"params 'top' and '\$top' both use the argument name 'top'"):
        RestAdapterSettings.model_validate({
            "base_url": BASE_URL,
            "endpoints": [{"name": "list", "path": "/x", "params": [
                {"name": "top", "type": "integer"},
                {"name": "top", "wire_name": "$top", "type": "integer"},
            ]}],
        })


def test_ordinary_names_are_unchanged():
    spec = {
        "openapi": "3.0.0",
        "paths": {"/pets": {"get": {
            "operationId": "findPets",
            "parameters": [{"name": "status", "in": "query", "schema": {"type": "string"}}],
            "responses": {"200": {}},
        }}},
    }
    config, todos = build_config_from_contract(contract_from_spec(spec, "pets.json"))
    assert _params(config) == [{"name": "status", "location": "query", "type": "string", "required": False}]
    assert not any("exposed as argument" in todo for todo in todos)
    assert _tool(config).metadata["param_wire_names"] == {}


def test_hand_written_invalid_name_is_flagged(caplog):
    adapter = RestAdapter("legacy", RestAdapterSettings.model_validate({
        "base_url": BASE_URL,
        "endpoints": [{"name": "list", "path": "/x", "params": [{"name": "$top", "type": "integer"}]}],
    }))
    with caplog.at_level(logging.WARNING, logger="legacy2mcp.rest"):
        adapter.discover_tools()
    assert "argument name '$top' is not accepted by some MCP clients" in caplog.text
    assert "wire_name: '$top'" in caplog.text
