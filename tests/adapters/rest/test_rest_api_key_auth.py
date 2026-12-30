from __future__ import annotations

import json
import threading

import pytest
import requests
from flask import Flask, jsonify, redirect, request
from pydantic import ValidationError
from werkzeug.serving import make_server

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.rest.adapter import RestAdapter
from legacy2mcp.config import (
    GraphQLAdapterSettings,
    RestAdapterSettings,
    SoapAdapterSettings,
    load_config,
)
from legacy2mcp.server import Legacy2McpApp

KEY_ENV = "LEGACY2MCP_TEST_API_KEY"
KEY = "test-only-api-key"


@pytest.fixture
def key_backend():
    app = Flask(__name__)
    seen = []

    @app.get("/protected/<header_name>")
    def protected(header_name):
        seen.append(header_name)
        if request.headers.get(header_name) != KEY:
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({"authenticated": True, "accept": request.headers.get("Accept")})

    @app.get("/redirect")
    def redirect_to_other_host():
        return redirect(f"http://localhost:{server.server_port}/protected/APIKey")

    server = make_server("127.0.0.1", 0, app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _adapter(base_url, header_name="APIKey", path="/protected/APIKey"):
    return RestAdapter("rest", RestAdapterSettings.model_validate({
        "base_url": base_url,
        "accept": "application/json",
        "auth": {"type": "api_key", "header_name": header_name, "key_env": KEY_ENV},
        "endpoints": [{"name": "protected", "path": path}],
    }))


@pytest.mark.parametrize("header_name", ["APIKey", "X-API-Key"])
async def test_api_key_auth_reaches_backend(monkeypatch, key_backend, header_name):
    base_url, seen = key_backend
    monkeypatch.setenv(KEY_ENV, KEY)
    adapter = _adapter(base_url, header_name, f"/protected/{header_name}")
    [tool] = adapter.discover_tools()
    assert tool.input_schema["properties"] == {}
    assert tool.input_schema["additionalProperties"] is False
    assert KEY not in str(adapter.settings.model_dump())
    assert await adapter.invoke(tool.name, {}) == {"authenticated": True, "accept": "application/json"}
    assert seen == [header_name]


async def test_api_key_auth_from_yaml_keeps_key_out_of_tool_arguments_and_audit(monkeypatch, key_backend, tmp_path):
    base_url, seen = key_backend
    config_path = tmp_path / "config.yaml"
    audit_path = tmp_path / "audit.log"
    config_path.write_text(f"""\
server:
  name: test-api-key
adapters:
  - id: rest
    type: rest
    config:
      base_url: {base_url}
      auth:
        type: api_key
        header_name: APIKey
        key_env: {KEY_ENV}
      endpoints:
        - name: protected
          path: /protected/APIKey
security:
  audit:
    enabled: true
    path: {audit_path}
""", encoding="utf-8")
    monkeypatch.setenv(KEY_ENV, KEY)
    app = Legacy2McpApp(load_config(str(config_path)))
    try:
        with pytest.raises(ValueError, match="Additional properties"):
            await app._dispatch("rest_protected", {"APIKey": "caller-supplied-key"})
        [result] = await app._dispatch("rest_protected", {})
        assert json.loads(result.text)["authenticated"] is True
        assert seen == ["APIKey"]
        assert KEY not in audit_path.read_text(encoding="utf-8")
    finally:
        app.close()


async def test_api_key_is_read_at_invocation_and_wrong_key_is_rejected(monkeypatch, key_backend):
    base_url, seen = key_backend
    adapter = _adapter(base_url)
    [tool] = adapter.discover_tools()
    monkeypatch.setenv(KEY_ENV, "incorrect-key")
    with pytest.raises(AdapterError, match="HTTP 401") as exc:
        await adapter.invoke(tool.name, {})
    assert "incorrect-key" not in str(exc.value)
    monkeypatch.setenv(KEY_ENV, KEY)
    assert (await adapter.invoke(tool.name, {}))["authenticated"] is True
    assert seen == ["APIKey", "APIKey"]


@pytest.mark.parametrize("key", [None, "", " ", " secret", "secret\r\nX-Injected: yes", "secret\x7f", "sëcret"])
async def test_missing_or_invalid_key_fails_before_http_request(monkeypatch, key):
    if key is None:
        monkeypatch.delenv(KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(KEY_ENV, key)

    def fail_request(*args, **kwargs):
        pytest.fail("invalid credentials reached the HTTP client")

    monkeypatch.setattr(requests, "request", fail_request)
    adapter = _adapter("https://example.com")
    [tool] = adapter.discover_tools()
    with pytest.raises(AdapterError, match=KEY_ENV) as exc:
        await adapter.invoke(tool.name, {})
    if key and key.strip():
        assert key not in str(exc.value)


@pytest.mark.parametrize("header_name", ["", "X Bad", "Bad:Header", "Key\r\nX-Injected", "Host", "accept", "Content-Length"])
def test_invalid_or_reserved_header_name_is_rejected(header_name):
    with pytest.raises(ValidationError, match="header_name"):
        _adapter("https://example.com", header_name)


@pytest.mark.parametrize("missing", ["header_name", "key_env"])
def test_api_key_auth_requires_header_and_environment_name(missing):
    auth = {"type": "api_key", "header_name": "APIKey", "key_env": KEY_ENV}
    del auth[missing]
    with pytest.raises(ValidationError, match=missing):
        RestAdapterSettings.model_validate({"base_url": "https://example.com", "auth": auth})


def test_api_key_auth_is_rest_only():
    auth = {"type": "api_key", "header_name": "APIKey", "key_env": KEY_ENV}
    with pytest.raises(ValidationError, match="auth"):
        GraphQLAdapterSettings.model_validate({"url": "https://example.com/graphql", "auth": auth})
    with pytest.raises(ValidationError, match="auth"):
        SoapAdapterSettings.model_validate({"wsdl_url": "https://example.com/service?wsdl", "auth": auth})


async def test_api_key_is_not_forwarded_on_redirect(monkeypatch, key_backend):
    base_url, seen = key_backend
    monkeypatch.setenv(KEY_ENV, KEY)
    adapter = _adapter(base_url, path="/redirect")
    [tool] = adapter.discover_tools()
    with pytest.raises(AdapterError, match="redirects are disabled"):
        await adapter.invoke(tool.name, {})
    assert seen == []


async def test_api_key_is_not_exposed_in_request_exception(monkeypatch):
    monkeypatch.setenv(KEY_ENV, KEY)

    def fail_request(*args, **kwargs):
        raise requests.exceptions.InvalidHeader(f"invalid value: {KEY}")

    monkeypatch.setattr(requests, "request", fail_request)
    adapter = _adapter("https://example.com")
    [tool] = adapter.discover_tools()
    with pytest.raises(AdapterError, match="InvalidHeader") as exc:
        await adapter.invoke(tool.name, {})
    assert KEY not in str(exc.value)
