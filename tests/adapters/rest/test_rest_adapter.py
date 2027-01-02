from __future__ import annotations

import json

import pytest
import requests

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.rest.adapter import RestAdapter
from legacy2mcp.config import RestAdapterSettings
from legacy2mcp.security.validation import ValidationError, validate_arguments
from tests.live_server import serve_app
from tests.mock_rest_service import create_app

PORT = 8299
BASE_URL = f"http://127.0.0.1:{PORT}"


@pytest.fixture(scope="module", autouse=True)
def mock_rest_service():
    app = create_app()
    with serve_app(app, PORT):
        yield


def _settings(
    allow_write_operations: bool = False,
    auth=None,
    timeout_seconds: float = 15.0,
    base_url: str = BASE_URL,
) -> RestAdapterSettings:
    return RestAdapterSettings.model_validate(
        {
            "base_url": base_url,
            "auth": auth or {"type": "none"},
            "allow_write_operations": allow_write_operations,
            "timeout_seconds": timeout_seconds,
            "endpoints": [
                {
                    "name": "list_orders",
                    "method": "GET",
                    "path": "/orders",
                    "params": [{"name": "status", "location": "query", "type": "string", "required": False}],
                },
                {
                    "name": "get_order",
                    "method": "GET",
                    "path": "/orders/{order_id}",
                    "params": [{"name": "order_id", "location": "path", "type": "integer"}],
                },
                {
                    "name": "create_order",
                    "method": "POST",
                    "path": "/orders",
                    "write": True,
                    "params": [{"name": "total", "location": "body", "type": "number"}],
                },
            ],
        }
    )


def test_write_endpoint_hidden_by_default():
    adapter = RestAdapter("rest", _settings(allow_write_operations=False))
    tools = adapter.discover_tools()
    names = {t.name for t in tools}
    assert names == {"rest_list_orders", "rest_get_order"}


def test_write_endpoint_exposed_when_allowed():
    adapter = RestAdapter("rest", _settings(allow_write_operations=True))
    tools = adapter.discover_tools()
    names = {t.name for t in tools}
    assert "rest_create_order" in names


async def test_get_with_path_param():
    adapter = RestAdapter("rest", _settings())
    adapter.discover_tools()
    result = await adapter.invoke("rest_get_order", {"order_id": 1})
    assert result["id"] == 1
    assert result["status"] == "shipped"


async def test_enum_on_a_non_string_param_accepts_values_of_its_type():
    # A contract keeps enum values as text, so init --from-contract writes
    # `enum: ["1", "2"]` for an integer param.
    settings = RestAdapterSettings.model_validate(
        {
            "base_url": BASE_URL,
            "endpoints": [
                {
                    "name": "get_order",
                    "method": "GET",
                    "path": "/orders/{order_id}",
                    "params": [
                        {"name": "order_id", "location": "path", "type": "integer", "enum": ["1", "2"]},
                        {"name": "weight", "location": "query", "type": "number", "required": False, "enum": ["0.5", "2"]},
                        {"name": "gift", "location": "query", "type": "boolean", "required": False, "enum": ["True"]},
                    ],
                }
            ],
        }
    )
    adapter = RestAdapter("rest", settings)
    [tool] = adapter.discover_tools()

    arguments = {"order_id": 1, "weight": 2, "gift": True}
    validate_arguments(arguments, tool.input_schema, tool.name)
    for bad in ({"order_id": 3}, {"order_id": "1"}, {"order_id": 1, "gift": False}):
        with pytest.raises(ValidationError):
            validate_arguments(bad, tool.input_schema, tool.name)

    result = await adapter.invoke(tool.name, {"order_id": 1})
    assert result["id"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("value, sent", [(True, "true"), (False, "false")])
async def test_booleans_are_lowercase_in_the_url(monkeypatch, value, sent):
    settings = RestAdapterSettings.model_validate(
        {
            "base_url": BASE_URL,
            "endpoints": [
                {
                    "name": "list_users",
                    "method": "GET",
                    "path": "/users/{active}",
                    "params": [
                        {"name": "active", "location": "path", "type": "boolean"},
                        {"name": "archived", "location": "query", "type": "boolean"},
                    ],
                }
            ],
        }
    )
    adapter = RestAdapter("rest", settings)
    [tool] = adapter.discover_tools()
    urls = []

    def send(self, request, **kwargs):
        urls.append(request.url)
        response = requests.Response()
        response.status_code = 204
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    await adapter.invoke(tool.name, {"active": value, "archived": value})
    assert urls == [f"{BASE_URL}/users/{sent}?archived={sent}"]


def test_enum_values_that_are_not_exactly_of_the_param_type_stay_strings():
    settings = RestAdapterSettings.model_validate(
        {
            "base_url": BASE_URL,
            "endpoints": [
                {
                    "name": "get_order",
                    "method": "GET",
                    "path": "/orders",
                    "params": [
                        {"name": "limit", "location": "query", "type": "integer", "enum": ["10", "-1", "1_000", " 7 "]},
                        {"name": "ratio", "location": "query", "type": "number", "enum": ["0.5", "nan", "inf", "-Infinity"]},
                    ],
                }
            ],
        }
    )
    [tool] = RestAdapter("rest", settings).discover_tools()
    props = tool.input_schema["properties"]
    assert props["limit"]["enum"] == [10, -1, "1_000", " 7 "]
    assert props["ratio"]["enum"] == [0.5, "nan", "inf", "-Infinity"]
    # strict JSON, as an MCP client reads tools/list
    json.loads(json.dumps(tool.input_schema, allow_nan=False))


async def test_get_with_query_param():
    adapter = RestAdapter("rest", _settings())
    adapter.discover_tools()
    result = await adapter.invoke("rest_list_orders", {"status": "pending"})
    assert all(o["status"] == "pending" for o in result)


async def test_post_with_body_param():
    adapter = RestAdapter("rest", _settings(allow_write_operations=True))
    adapter.discover_tools()
    result = await adapter.invoke("rest_create_order", {"total": 99.0})
    assert result["status"] == "pending"
    assert result["total"] == 99.0


async def test_unknown_tool_raises():
    adapter = RestAdapter("rest", _settings())
    adapter.discover_tools()
    with pytest.raises(AdapterError):
        await adapter.invoke("rest_does_not_exist", {})


async def test_bearer_auth_header_sent():
    settings = _settings(auth={"type": "bearer", "token_env": "LEGACY2MCP_TEST_BEARER"})
    import os

    os.environ["LEGACY2MCP_TEST_BEARER"] = "secret-token"
    adapter = RestAdapter("rest", settings)
    adapter.discover_tools()
    # /orders/1 doesn't check auth, but this exercises the header-building
    # path without needing an auth-aware mock route.
    result = await adapter.invoke("rest_get_order", {"order_id": 1})
    assert result["id"] == 1


@pytest.mark.parametrize("accept", ["application/fhir+json", "text/plain; charset=utf-8"])
@pytest.mark.parametrize("auth_type", ["none", "bearer", "basic"])
async def test_configured_accept_reaches_backend_without_changing_auth(monkeypatch, accept, auth_type):
    monkeypatch.setenv("REST_HEADER_TOKEN", "test-token")
    monkeypatch.setenv("REST_HEADER_PASSWORD", "test-password")
    auth = {"type": auth_type}
    expected_auth = None
    if auth_type == "bearer":
        auth["token_env"] = "REST_HEADER_TOKEN"
        expected_auth = "Bearer test-token"
    elif auth_type == "basic":
        import base64

        auth.update(username="test-user", password_env="REST_HEADER_PASSWORD")
        expected_auth = "Basic " + base64.b64encode(b"test-user:test-password").decode("ascii")
    adapter = RestAdapter("rest", RestAdapterSettings.model_validate({
        "base_url": BASE_URL, "accept": accept, "auth": auth,
        "endpoints": [{"name": "headers", "path": "/request-headers"}],
    }))
    [tool] = adapter.discover_tools()
    assert tool.input_schema["properties"] == {}
    assert await adapter.invoke(tool.name, {}) == {"accept": accept, "authorization": expected_auth}


@pytest.mark.parametrize("accept", [None, "application/fhir+json"])
async def test_rest_accept_default_is_unchanged(accept):
    config = {"base_url": BASE_URL, "endpoints": [{"name": "headers", "path": "/request-headers"}]}
    if accept is not None:
        config["accept"] = accept
    adapter = RestAdapter("rest", RestAdapterSettings.model_validate(config))
    [tool] = adapter.discover_tools()
    result = await adapter.invoke(tool.name, {})
    assert result["accept"] == (accept if accept is not None else "*/*")


@pytest.mark.parametrize("accept", [
    "", " ", "json", "application/", "/json", "application/json,text/plain",
    "application/json\r\nX-Injected: yes", "application/json\n", "application/json\r",
    "text/plain; charset=utf-8\r\nAuthorization: leaked", "text/pläin", "text/plain; charset=",
])
def test_invalid_rest_accept_is_rejected_during_configuration(accept):
    from pydantic import ValidationError as ConfigValidationError

    with pytest.raises(ConfigValidationError, match="accept"):
        RestAdapterSettings.model_validate({"base_url": BASE_URL, "accept": accept})


@pytest.mark.parametrize("arguments", [{"headers": {"Accept": "text/html"}}, {"accept": "text/html"}, {"Accept": None}])
async def test_tool_call_cannot_override_configured_accept(arguments):
    from legacy2mcp.config import Legacy2McpConfig
    from legacy2mcp.server import Legacy2McpApp

    app = Legacy2McpApp(Legacy2McpConfig.model_validate({
        "server": {"name": "test-accept"},
        "adapters": [{"id": "rest", "type": "rest", "config": {
            "base_url": BASE_URL, "accept": "application/fhir+json",
            "endpoints": [{"name": "headers", "path": "/request-headers"}],
        }}],
        "security": {"audit": {"enabled": False}},
    }))
    try:
        with pytest.raises(ValueError, match="Additional properties"):
            await app._dispatch("rest_headers", arguments)
        [result] = await app._dispatch("rest_headers", {})
        assert json.loads(result.text)["accept"] == "application/fhir+json"
    finally:
        app.close()


async def test_path_param_value_is_percent_encoded(monkeypatch):
    import requests

    seen = {}

    class _Resp:
        content = b""

        def raise_for_status(self):
            return None

    def fake_request(method, url, **kwargs):
        seen["url"] = url
        return _Resp()

    monkeypatch.setattr(requests, "request", fake_request)
    adapter = RestAdapter("rest", RestAdapterSettings.model_validate({
        "base_url": BASE_URL,
        "endpoints": [{
            "name": "item", "path": "/items/{code}",
            "params": [{"name": "code", "location": "path", "type": "string"}],
        }],
    }))
    [tool] = adapter.discover_tools()
    await adapter.invoke(tool.name, {"code": "a/b?x=1#f"})
    assert seen["url"] == f"{BASE_URL}/items/a%2Fb%3Fx%3D1%23f"


@pytest.mark.parametrize("value", ["", ".", "..", "../secret", "docs/../../secret", "docs/..", "..\\secret"])
async def test_path_param_rejects_dot_segments_and_empty(value):
    adapter = RestAdapter("rest", RestAdapterSettings.model_validate({
        "base_url": BASE_URL,
        "endpoints": [{
            "name": "item", "path": "/items/{code}/detail",
            "params": [{"name": "code", "location": "path", "type": "string"}],
        }],
    }))
    [tool] = adapter.discover_tools()
    with pytest.raises(AdapterError, match="Invalid path parameter"):
        await adapter.invoke(tool.name, {"code": value})


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_non_get_endpoint_without_write_flag_is_hidden_by_default(method):
    settings = RestAdapterSettings.model_validate(
        {
            "base_url": BASE_URL,
            "endpoints": [{"name": "change_order", "method": method, "path": "/orders"}],
        }
    )
    assert RestAdapter("rest", settings).discover_tools() == []

    settings.allow_write_operations = True
    (tool,) = RestAdapter("rest", settings).discover_tools()
    assert tool.metadata["write"] is True


def _fake_http_error_response(status_code: int, body: bytes, url: str = "https://api.example.com/accounts"):
    import requests

    resp = requests.Response()
    resp.status_code = status_code
    resp.reason = "Bad Request" if status_code == 400 else "Unauthorized"
    resp.url = url
    resp._content = body
    resp.encoding = "utf-8"
    return resp


async def test_http_error_includes_response_body_excerpt():
    adapter = RestAdapter("rest", _settings())
    adapter.discover_tools()
    with pytest.raises(AdapterError) as exc_info:
        await adapter.invoke("rest_get_order", {"order_id": 999})
    msg = str(exc_info.value)
    assert "404" in msg
    assert "not found" in msg


@pytest.mark.asyncio
async def test_timeout_passes_configured_value_and_returns_clean_adapter_error(monkeypatch):
    captured = {}

    def timeout_request(*args, **kwargs):
        captured["url"] = args[1]
        captured["timeout"] = kwargs["timeout"]
        raise requests.exceptions.Timeout(
            "Read timed out for https://user:password@backend.example/secret"
        )

    monkeypatch.setattr(requests, "request", timeout_request)
    adapter = RestAdapter(
        "rest",
        _settings(
            timeout_seconds=2.5,
            base_url="http://user:password@backend.example",
        ),
    )
    adapter.discover_tools()

    with pytest.raises(AdapterError) as exc_info:
        await adapter.invoke("rest_get_order", {"order_id": 1})

    assert captured["timeout"] == 2.5
    assert captured["url"] == "http://user:password@backend.example/orders/1"
    assert str(exc_info.value) == "HTTP timeout calling 'rest_get_order' after 2.5 seconds."
    assert exc_info.value.audit_message == str(exc_info.value)
    for secret in ("user:password", "backend.example", "secret"):
        assert secret not in str(exc_info.value)
        assert secret not in exc_info.value.audit_message


async def test_http_error_truncates_long_body_and_strips_control_chars(monkeypatch):
    import requests

    long_tail = "Z" * 300
    body = f'\x00\x1bError\r\n\tline2\x07\x7f\u202e {long_tail}'.encode("utf-8")
    monkeypatch.setattr(
        requests,
        "request",
        lambda *args, **kwargs: _fake_http_error_response(400, body),
    )
    adapter = RestAdapter("rest", _settings())
    adapter.discover_tools()
    with pytest.raises(AdapterError) as exc_info:
        await adapter.invoke("rest_list_orders", {})
    msg = str(exc_info.value)
    assert "Error line2 " in msg
    assert long_tail not in msg
    for bad in ("\x00", "\x07", "\x1b", "\x7f", "\u202e", "\r", "\n", "\t"):
        assert bad not in msg
    excerpt = msg.rsplit(": ", 1)[-1]
    assert len(excerpt) <= 200
    assert excerpt.endswith("...")


@pytest.mark.parametrize("body", [b"", b"   \r\n\t\x00\x07  "])
async def test_http_error_empty_or_control_only_body_omits_excerpt(monkeypatch, body):
    import requests

    monkeypatch.setattr(
        requests,
        "request",
        lambda *args, **kwargs: _fake_http_error_response(400, body),
    )
    adapter = RestAdapter("rest", _settings())
    adapter.discover_tools()
    with pytest.raises(AdapterError) as exc_info:
        await adapter.invoke("rest_list_orders", {})
    assert not str(exc_info.value).endswith(": ")


@pytest.mark.parametrize(
    "auth_cfg, env_var, secret_value",
    [
        ({"type": "bearer", "token_env": "REST_ERR_SECRET"}, "REST_ERR_SECRET", "tok-super-secret-value-12345"),
        ({"type": "basic", "username": "svc", "password_env": "REST_ERR_SECRET"}, "REST_ERR_SECRET", "pwd-super-secret-value-12345"),
        ({"type": "api_key", "header_name": "X-API-Key", "key_env": "REST_ERR_SECRET"}, "REST_ERR_SECRET", "key-super-secret-value-12345"),
    ],
)
async def test_http_error_excerpt_redacts_configured_secrets(monkeypatch, auth_cfg, env_var, secret_value):
    import base64

    import requests

    monkeypatch.setenv(env_var, secret_value)
    # Place the secret both near the start and straddling the 200-char cutoff.
    extra = ""
    if auth_cfg["type"] == "basic":
        b64 = base64.b64encode(f"svc:{secret_value}".encode("utf-8")).decode("ascii")
        extra = f" basic={b64}"
    body = f"rejected {secret_value}{extra} {'x' * 170}{secret_value}".encode("utf-8")
    monkeypatch.setattr(
        requests,
        "request",
        lambda *args, **kwargs: _fake_http_error_response(401, body),
    )
    adapter = RestAdapter("rest", _settings(auth=auth_cfg))
    adapter.discover_tools()
    with pytest.raises(AdapterError) as exc_info:
        await adapter.invoke("rest_list_orders", {})
    msg = str(exc_info.value)
    assert "[redacted]" in msg
    assert secret_value not in msg
    assert secret_value[:10] not in msg
    if auth_cfg["type"] == "basic":
        assert b64 not in msg


async def test_http_error_keeps_response_body_out_of_audit_log(monkeypatch, tmp_path):
    import requests

    from legacy2mcp.config import Legacy2McpConfig
    from legacy2mcp.server import Legacy2McpApp

    detail = '{"error": {"code": "0x80060888", "message": "Skip Clause is not supported in CRM"}}'
    full_body = (detail + " " + "D" * 500).encode("utf-8")
    monkeypatch.setattr(
        requests,
        "request",
        lambda *args, **kwargs: _fake_http_error_response(400, full_body),
    )
    audit_path = tmp_path / "audit.log"
    app = Legacy2McpApp(
        Legacy2McpConfig.model_validate(
            {
                "server": {"name": "test-audit"},
                "adapters": [
                    {
                        "id": "rest",
                        "type": "rest",
                        "config": {
                            "base_url": BASE_URL,
                            "endpoints": [{"name": "list_orders", "path": "/orders"}],
                        },
                    }
                ],
                "security": {"audit": {"enabled": True, "path": str(audit_path)}},
            }
        )
    )
    try:
        with pytest.raises(ValueError) as exc_info:
            await app._dispatch("rest_list_orders", {})
        assert "Skip Clause is not supported in CRM" in str(exc_info.value)
        assert "D" * 250 not in str(exc_info.value)

        events = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        error_events = [e for e in events if e["event"] == "tool_call_error"]
        assert len(error_events) == 1
        logged_error = error_events[0]["error"]
        assert "400 Client Error" in logged_error
        assert "Skip Clause" not in logged_error
        assert "DDDDDD" not in logged_error
    finally:
        app.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type, body, expected",
    [
        ("text/plain", b"1.10", {"text": "1.10"}),
        ("text/plain; charset=utf-8", b"true", {"text": "true"}),
        ("Text/HTML; charset=utf-8", b"<p>Hello</p>", {"text": "Hello"}),
        ("text/html", b"123", {"text": "123"}),
        ("application/json", b'{"a": 1}', {"a": 1}),
        ("application/problem+json", b'{"title": "x"}', {"title": "x"}),
        ("", b'{"a": 1}', {"a": 1}),
        ("text/plain; x=html", b"<p>Hi</p>", {"text": "<p>Hi</p>"}),
        ("application/xhtml+xml", b"<p>Hi</p>", {"text": "Hi"}),
        ("TEXT/HTML; charset=utf-8", b"<p>Hi</p>", {"text": "Hi"}),
        ("text/csv", b"true", {"text": "true"}),
        ("text/markdown", b"123", {"text": "123"}),
        ("application/xml", b"123", {"text": "123"}),
    ],
)
async def test_text_content_types_are_not_parsed_as_json(monkeypatch, content_type, body, expected):
    adapter = RestAdapter("rest", _settings())
    adapter.discover_tools()

    def send(self, request, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response._content = body
        if content_type:
            response.headers["Content-Type"] = content_type
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    assert await adapter.invoke("rest_get_order", {"order_id": 1}) == expected
