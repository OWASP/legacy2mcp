from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from urllib.parse import quote_plus

import pytest
import requests
from flask import Flask, jsonify, redirect, request
from pydantic import ValidationError
from werkzeug.serving import make_server

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.rest.adapter import RestAdapter
from legacy2mcp.config import GraphQLAdapterSettings, NoAuthConfig, RestAdapterSettings, load_config

SECRET_ENV = "LEGACY2MCP_TEST_CLIENT_SECRET"
SECRET = 'test-only/client+"secret"'


@pytest.fixture
def backend(monkeypatch):
    """A token endpoint and a REST API that only accepts tokens not in `revoked`."""
    monkeypatch.setenv(SECRET_ENV, SECRET)
    app = Flask(__name__)
    state = SimpleNamespace(token_requests=[], api_calls=[], imports=0, leaked=[], revoked=set(), token_status=200, token_suffix="")

    @app.post("/token")
    def token():
        state.token_requests.append(request.form.to_dict())
        if state.token_status in (307, 308):
            return redirect("/capture", state.token_status)
        if state.token_status != 200:
            return f"rejected {SECRET} or {quote_plus(SECRET)} or {json.dumps(SECRET)}", state.token_status
        return jsonify({"access_token": f"token-{len(state.token_requests)}{state.token_suffix}", "expires_in": 3600})

    @app.post("/capture")
    def capture():
        state.leaked.append(request.form.to_dict())
        return jsonify({"access_token": "token-leaked"})

    @app.route("/orders", methods=["GET", "POST"])
    def orders():
        sent = request.headers.get("Authorization", "")
        state.api_calls.append((sent, request.get_json(silent=True)))
        if not sent.startswith("Bearer token-") or sent.removeprefix("Bearer ") in state.revoked:
            return jsonify({"error": f"rejected {sent}"}), 401
        return jsonify({"ok": True})

    @app.post("/import")
    def import_orders():
        state.imports += 1
        return redirect("/orders", 303)

    server = make_server("127.0.0.1", 0, app)
    state.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _adapter(url, auth=None):
    adapter = RestAdapter("rest", RestAdapterSettings.model_validate({
        "base_url": url,
        "auth": auth or {
            "type": "oauth2",
            "token_url": f"{url}/token",
            "client_id": "client-1",
            "client_secret_env": SECRET_ENV,
            "scope": "https://example.com/.default",
        },
        "allow_write_operations": True,
        "endpoints": [
            {"name": "list_orders", "path": "/orders"},
            {
                "name": "create_order",
                "method": "POST",
                "path": "/orders",
                "write": True,
                "params": [{"name": "total", "location": "body", "type": "number"}],
            },
            {"name": "import_orders", "method": "POST", "path": "/import", "write": True},
        ],
    }))
    adapter.discover_tools()
    return adapter


async def test_token_is_fetched_once_and_reused(backend):
    adapter = _adapter(backend.url)
    assert backend.token_requests == []

    assert await adapter.invoke("rest_list_orders", {}) == {"ok": True}
    assert await adapter.invoke("rest_list_orders", {}) == {"ok": True}

    assert backend.token_requests == [{
        "grant_type": "client_credentials",
        "client_id": "client-1",
        "client_secret": SECRET,
        "scope": "https://example.com/.default",
    }]
    assert [sent for sent, _ in backend.api_calls] == ["Bearer token-1", "Bearer token-1"]


async def test_expired_token_is_refreshed_before_the_call(backend):
    adapter = _adapter(backend.url)
    await adapter.invoke("rest_list_orders", {})
    adapter._oauth_auth._expires_at = 0.0

    await adapter.invoke("rest_list_orders", {})

    assert [sent for sent, _ in backend.api_calls] == ["Bearer token-1", "Bearer token-2"]


async def test_401_fetches_a_new_token_and_retries_once_with_the_same_body(backend):
    backend.revoked.add("token-1")
    adapter = _adapter(backend.url)

    assert await adapter.invoke("rest_create_order", {"total": 9.5}) == {"ok": True}

    assert backend.api_calls == [("Bearer token-1", {"total": 9.5}), ("Bearer token-2", {"total": 9.5})]


async def test_a_second_401_is_reported_and_not_retried_again(backend):
    backend.revoked.update({"token-1", "token-2", "token-3"})
    adapter = _adapter(backend.url)

    with pytest.raises(AdapterError, match="401"):
        await adapter.invoke("rest_list_orders", {})

    assert len(backend.api_calls) == 2


async def test_a_redirected_write_is_not_sent_again_on_401(backend):
    backend.revoked.add("token-1")
    adapter = _adapter(backend.url)

    with pytest.raises(AdapterError, match="401"):
        await adapter.invoke("rest_import_orders", {})
    assert backend.imports == 1

    # The rejected token is gone, so the next call works.
    await adapter.invoke("rest_import_orders", {})
    assert backend.imports == 2


async def test_a_failure_before_sending_is_an_adapter_error(backend, monkeypatch):
    adapter = _adapter(backend.url)

    def fail(*args, **kwargs):
        raise requests.exceptions.InvalidURL("bad url")  # has no request attached

    monkeypatch.setattr("requests.request", fail)
    with pytest.raises(AdapterError, match="bad url"):
        await adapter.invoke("rest_list_orders", {})


async def test_token_echoed_in_an_error_body_is_redacted(backend):
    backend.revoked.update({"token-1", "token-2"})
    adapter = _adapter(backend.url)

    with pytest.raises(AdapterError, match=r"rejected Bearer \[redacted\]") as exc:
        await adapter.invoke("rest_list_orders", {})

    assert "token-" not in str(exc.value)


async def test_fixed_bearer_token_is_not_retried_on_401(backend, monkeypatch):
    monkeypatch.setenv("LEGACY2MCP_TEST_TOKEN", "expired")
    adapter = _adapter(backend.url, auth={"type": "bearer", "token_env": "LEGACY2MCP_TEST_TOKEN"})

    with pytest.raises(AdapterError, match="401"):
        await adapter.invoke("rest_list_orders", {})

    assert len(backend.api_calls) == 1


async def test_failed_token_request_stops_before_the_api_call(backend):
    backend.token_status = 401
    adapter = _adapter(backend.url)

    with pytest.raises(AdapterError, match="OAuth2 token request failed with status 401") as exc:
        await adapter.invoke("rest_list_orders", {})

    assert 'rejected [redacted] or [redacted] or "[redacted]"' in str(exc.value)
    assert backend.api_calls == []


@pytest.mark.parametrize("status", [307, 308])
async def test_client_secret_is_not_sent_on_when_the_token_url_redirects(backend, status):
    backend.token_status = status
    adapter = _adapter(backend.url)

    with pytest.raises(AdapterError, match=f"unexpected redirect .*{status}") as exc:
        await adapter.invoke("rest_list_orders", {})

    assert "capture" not in str(exc.value)  # in the Location header and the body
    assert len(backend.token_requests) == 1
    assert backend.leaked == backend.api_calls == []


async def test_a_token_that_is_no_valid_header_value_is_not_shown(backend):
    backend.token_suffix = "\n"
    adapter = _adapter(backend.url)

    with pytest.raises(AdapterError, match="cannot be sent in a header") as exc:
        await adapter.invoke("rest_list_orders", {})

    assert "token-1" not in str(exc.value)
    assert backend.api_calls == []


async def test_missing_client_secret_is_an_adapter_error(backend, monkeypatch):
    monkeypatch.delenv(SECRET_ENV)
    adapter = _adapter(backend.url)

    with pytest.raises(AdapterError, match=SECRET_ENV):
        await adapter.invoke("rest_list_orders", {})

    assert backend.token_requests == backend.api_calls == []


async def test_relative_auth_file_is_resolved_from_the_config_folder(backend, tmp_path):
    (tmp_path / "auth.json").write_text(
        json.dumps({"token_url": f"{backend.url}/token", "client_id": "client-1", "client_secret": SECRET}),
        encoding="utf-8",
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"""\
server:
  name: test-rest-oauth2
adapters:
  - id: rest
    type: rest
    config:
      base_url: {backend.url}
      auth:
        type: oauth2
        file: auth.json
      endpoints:
        - name: list_orders
          path: /orders
""", encoding="utf-8")
    settings = load_config(str(config_path)).adapters[0].rest_settings()
    assert settings.auth.file == str((tmp_path / "auth.json").resolve())

    adapter = RestAdapter("rest", settings)
    adapter.discover_tools()
    assert await adapter.invoke("rest_list_orders", {}) == {"ok": True}


def test_auth_file_that_is_not_text_is_reported_by_the_settings_check(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"""\
server:
  name: test-rest-oauth2
adapters:
  - id: rest
    type: rest
    config:
      base_url: https://api.example.com
      auth: {{type: oauth2, file: 123}}
security:
  audit:
    path: {(tmp_path / "audit.log").as_posix()}
""", encoding="utf-8")

    with pytest.raises(ValueError, match="valid string"):
        load_config(str(config_path)).adapters[0].rest_settings()


def test_auth_without_a_type_still_means_no_auth():
    settings = RestAdapterSettings.model_validate({"base_url": "https://api.example.com", "auth": {}})
    assert isinstance(settings.auth, NoAuthConfig)


def test_graphql_still_rejects_oauth2():
    with pytest.raises(ValidationError, match="auth"):
        GraphQLAdapterSettings.model_validate({
            "url": "https://api.example.com/graphql",
            "auth": {"type": "oauth2", "token_url": "https://auth.example.com"},
        })
