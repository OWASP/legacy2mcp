"""
Issue #17: per-adapter allow/deny tool patterns, the caller's role
(authorization.stdio_role over stdio, a per-role bearer token over HTTP),
that role in every audit line, and per-role tool patterns
(adapters[].authorization.roles) checked against it on every request.

The REST adapter is used because its tools come from config alone, so no
service has to be running; every call below goes to describe_capabilities
or to a hidden tool, neither of which reaches the network.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from pydantic import ValidationError

from legacy2mcp.config import (
    LEGACY_TOKEN_LABEL,
    AdapterConfig,
    AuditConfig,
    AuthorizationConfig,
    ConfigError,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
    load_config,
)
from legacy2mcp.http_auth import ROLE_STATE_KEY, BearerTokenMiddleware
from legacy2mcp.security.authorization import ToolPolicy, short_tool_name
from legacy2mcp.server import Legacy2McpApp
from tests.test_server_http import _free_port, _post, _Running

READER_TOKEN = "reader-token-placeholder-0001"
OPERATOR_TOKEN = "operator-token-placeholder-0002"
LEGACY_TOKEN = "shared-token-placeholder-0003"

ENDPOINTS = [
    {"name": "list_orders", "method": "GET", "path": "/orders"},
    {
        "name": "get_order",
        "method": "GET",
        "path": "/orders/{order_id}",
        "params": [{"name": "order_id", "location": "path", "type": "integer"}],
    },
    {"name": "get_internal_audit", "method": "GET", "path": "/internal/audit"},
    {"name": "create_order", "method": "POST", "path": "/orders", "write": True},
]


def _adapter(authorization=None, allow_writes=False, adapter_id="orders") -> AdapterConfig:
    return AdapterConfig(
        id=adapter_id,
        type="rest",
        config={
            "base_url": "http://127.0.0.1:9",
            "allow_write_operations": allow_writes,
            "endpoints": ENDPOINTS,
        },
        authorization=authorization,
    )


def _config(tmp_path, adapters, server=None, authorization=None) -> Legacy2McpConfig:
    return Legacy2McpConfig(
        server=server or ServerConfig(name="test-authz"),
        authorization=authorization or AuthorizationConfig(),
        adapters=adapters,
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
    )


def _tool_names(app: Legacy2McpApp) -> set[str]:
    return set(app._tools)


def _audit(tmp_path) -> list[dict]:
    path = tmp_path / "audit.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --- the patterns -----------------------------------------------------------


def test_allow_patterns_keep_only_matching_tools():
    policy = ToolPolicy(allowed=("get_*",), denied=())
    assert policy.permits("get_order")
    assert not policy.permits("list_orders")


def test_deny_patterns_hide_matching_tools():
    policy = ToolPolicy(allowed=None, denied=("list_*",))
    assert policy.permits("get_order")
    assert not policy.permits("list_orders")


def test_deny_wins_over_allow():
    policy = ToolPolicy(allowed=("get_*",), denied=("get_internal_*",))
    assert policy.permits("get_order")
    assert not policy.permits("get_internal_audit")


def test_an_empty_allow_list_allows_nothing_and_an_unset_one_allows_all():
    assert not ToolPolicy(allowed=(), denied=()).permits("get_order")
    assert ToolPolicy(allowed=None, denied=()).permits("get_order")


def test_patterns_are_case_sensitive_globs_on_the_unprefixed_name():
    policy = ToolPolicy(allowed=("get_*",), denied=())
    assert not policy.permits("GET_ORDER")
    # only the exact "<adapter_id>_" prefix is stripped, even when the id has an underscore
    assert short_tool_name("legacy_orders", "legacy_orders_get_order") == "get_order"
    assert short_tool_name("orders", "orders_get_order") == "get_order"


def test_patterns_apply_to_the_discovered_tools(tmp_path):
    authz = {"allowed_tool_patterns": ["get_*", "list_*"], "denied_tool_patterns": ["get_internal_*"]}
    app = Legacy2McpApp(_config(tmp_path, [_adapter(authz)]))
    try:
        assert _tool_names(app) == {"orders_get_order", "orders_list_orders", "describe_capabilities"}
    finally:
        app.close()


# --- the write ceiling ------------------------------------------------------


def test_a_pattern_cannot_expose_a_write_tool_when_writes_are_off(tmp_path):
    app = Legacy2McpApp(_config(tmp_path, [_adapter({"allowed_tool_patterns": ["*", "create_*"]})]))
    try:
        assert "orders_create_order" not in _tool_names(app)
    finally:
        app.close()


def test_with_writes_on_the_patterns_still_decide(tmp_path):
    allowed = Legacy2McpApp(_config(tmp_path, [_adapter({"allowed_tool_patterns": ["*"]}, allow_writes=True)]))
    denied = Legacy2McpApp(
        _config(tmp_path, [_adapter({"denied_tool_patterns": ["create_*"]}, allow_writes=True)])
    )
    try:
        assert "orders_create_order" in _tool_names(allowed)
        assert "orders_create_order" not in _tool_names(denied)
    finally:
        allowed.close()
        denied.close()


# --- no block: unchanged ----------------------------------------------------


def test_without_an_authorization_block_every_discovered_tool_stays(tmp_path):
    app = Legacy2McpApp(_config(tmp_path, [_adapter()]))
    try:
        assert _tool_names(app) == {
            "orders_list_orders",
            "orders_get_order",
            "orders_get_internal_audit",
            "describe_capabilities",
        }
        assert app.config.http_tokens() == {}
    finally:
        app.close()


@pytest.mark.asyncio
async def test_without_an_authorization_block_the_audit_identity_stays_unknown(tmp_path):
    app = Legacy2McpApp(_config(tmp_path, [_adapter()]))
    try:
        await _stdio_session(app, lambda s: s.call_tool("describe_capabilities", {}))
    finally:
        app.close()

    assert {line["identity"] for line in _audit(tmp_path)} == {"unknown"}


# --- hidden tools over a real MCP session -----------------------------------


async def _stdio_session(app: Legacy2McpApp, body):
    """A real ClientSession against app.mcp_server over the SDK's in-memory
    transport, which (like stdio) carries no HTTP request."""
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        server_task = asyncio.create_task(
            app.mcp_server.run(*server_streams, app.mcp_server.create_initialization_options())
        )
        try:
            async with ClientSession(*client_streams) as session:
                await session.initialize()
                return await body(session)
        finally:
            server_task.cancel()
            try:
                await server_task
            except (asyncio.CancelledError, Exception):
                pass


@pytest.mark.asyncio
async def test_a_hidden_tool_is_missing_from_list_tools_and_answers_unknown_tool(tmp_path):
    app = Legacy2McpApp(_config(tmp_path, [_adapter({"denied_tool_patterns": ["get_internal_*"]})]))

    async def body(session):
        listed = await session.list_tools()
        hidden = await session.call_tool("orders_get_internal_audit", {})
        missing = await session.call_tool("orders_no_such_tool", {})
        caps = await session.call_tool("describe_capabilities", {})
        return listed, hidden, missing, caps

    try:
        listed, hidden, missing, caps = await _stdio_session(app, body)
    finally:
        app.close()

    names = {t.name for t in listed.tools}
    assert "orders_get_internal_audit" not in names
    assert {"orders_get_order", "orders_list_orders", "describe_capabilities"} <= names
    # the same error shape as a tool that doesn't exist, so nothing reveals it is there
    assert hidden.is_error is True
    assert hidden.content[0].text == "Unknown tool: 'orders_get_internal_audit'"
    assert missing.content[0].text == "Unknown tool: 'orders_no_such_tool'"
    assert "orders_get_internal_audit" not in caps.content[0].text


def test_a_pattern_that_matches_nothing_logs_a_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="legacy2mcp.server"):
        app = Legacy2McpApp(_config(tmp_path, [_adapter({"allowed_tool_patterns": ["get_*", "selcet_*"]})]))
    app.close()

    assert "pattern 'selcet_*' matches none" in caplog.text
    assert "'get_*'" not in caplog.text


# --- the stdio role ---------------------------------------------------------


@pytest.mark.asyncio
async def test_over_stdio_the_role_is_stdio_role_in_every_audit_line(tmp_path):
    authz = AuthorizationConfig(stdio_role="operator")
    app = Legacy2McpApp(_config(tmp_path, [_adapter()], authorization=authz))

    async def body(session):
        await session.call_tool("describe_capabilities", {})
        await session.call_tool("orders_get_order", {"order_id": "not-a-number"})

    try:
        await _stdio_session(app, body)
    finally:
        app.close()

    lines = _audit(tmp_path)
    assert [line["event"] for line in lines] == [
        "tool_call_start",
        "tool_call_success",
        "tool_call_start",
        "tool_call_error",
    ]
    assert {line["identity"] for line in lines} == {"stdio:operator"}


@pytest.mark.asyncio
async def test_an_http_server_never_gives_a_requestless_call_the_stdio_role(tmp_path):
    authz = AuthorizationConfig(stdio_role="operator")
    server = ServerConfig(name="t", transport="http")
    app = Legacy2McpApp(_config(tmp_path, [_adapter()], server=server, authorization=authz))
    try:
        await _stdio_session(app, lambda s: s.call_tool("describe_capabilities", {}))
    finally:
        app.close()

    assert {line["identity"] for line in _audit(tmp_path)} == {"unknown"}


# --- HTTP roles -------------------------------------------------------------


def _http_app(tmp_path, monkeypatch, *, legacy=True, adapters=None) -> Legacy2McpApp:
    monkeypatch.setenv("L2M_READER_TOKEN", READER_TOKEN)
    monkeypatch.setenv("L2M_OPERATOR_TOKEN", OPERATOR_TOKEN)
    monkeypatch.setenv("L2M_LEGACY_TOKEN", LEGACY_TOKEN)
    server = ServerConfig(
        name="test-authz-http",
        transport="http",
        port=_free_port(),
        token_env="L2M_LEGACY_TOKEN" if legacy else None,
    )
    authz = AuthorizationConfig(
        roles={"reader": {"token_env": "L2M_READER_TOKEN"}, "operator": {"token_env": "L2M_OPERATOR_TOKEN"}}
    )
    if adapters is None:
        adapters = [_adapter({"denied_tool_patterns": ["get_internal_*"]})]
    return Legacy2McpApp(_config(tmp_path, adapters, server=server, authorization=authz))


async def _http_session(url: str, token: str):
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10) as http:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                await session.call_tool("describe_capabilities", {})
                hidden = await session.call_tool("orders_get_internal_audit", {})
                return sorted(t.name for t in listed.tools), hidden


@pytest.mark.asyncio
async def test_over_http_each_token_resolves_its_own_role(tmp_path, monkeypatch):
    with _Running(_http_app(tmp_path, monkeypatch)) as running:
        reader_tools, reader_hidden = await _http_session(running.url, READER_TOKEN)
        operator_tools, operator_hidden = await _http_session(running.url, OPERATOR_TOKEN)
        legacy_tools, _ = await _http_session(running.url, LEGACY_TOKEN)
        unknown = _post(running.url, {"Authorization": "Bearer not-a-configured-token"})

    identities = [line["identity"] for line in _audit(tmp_path)]
    # describe_capabilities (start, success) then the hidden tool (denied)
    assert identities == ["http:reader"] * 3 + ["http:operator"] * 3 + [f"http:{LEGACY_TOKEN_LABEL}"] * 3
    # static patterns apply to every role alike when the adapter has no roles map
    assert reader_tools == operator_tools == legacy_tools == [
        "describe_capabilities",
        "orders_get_order",
        "orders_list_orders",
    ]
    for hidden in (reader_hidden, operator_hidden):
        assert hidden.is_error is True
        assert hidden.content[0].text == "Unknown tool: 'orders_get_internal_audit'"
    assert unknown[0] == 401


@pytest.mark.asyncio
async def test_the_single_shared_token_still_works_on_its_own(tmp_path, monkeypatch):
    monkeypatch.setenv("L2M_LEGACY_TOKEN", LEGACY_TOKEN)
    server = ServerConfig(name="t", transport="http", port=_free_port(), token_env="L2M_LEGACY_TOKEN")
    app = Legacy2McpApp(_config(tmp_path, [_adapter({"denied_tool_patterns": ["get_internal_*"]})], server=server))

    with _Running(app) as running:
        tools, _ = await _http_session(running.url, LEGACY_TOKEN)
        missing = _post(running.url)

    assert "orders_get_order" in tools
    assert missing[0] == 401
    # no roles configured: the audit log reads as it did before roles existed
    assert {line["identity"] for line in _audit(tmp_path)} == {"unknown"}


@pytest.mark.asyncio
async def test_role_tokens_work_without_the_shared_token(tmp_path, monkeypatch):
    with _Running(_http_app(tmp_path, monkeypatch, legacy=False)) as running:
        tools, _ = await _http_session(running.url, READER_TOKEN)
        legacy = _post(running.url, {"Authorization": f"Bearer {LEGACY_TOKEN}"})

    assert "orders_get_order" in tools
    assert legacy[0] == 401


@pytest.mark.asyncio
async def test_the_middleware_puts_the_role_in_the_request_state_and_checks_every_token(monkeypatch):
    seen = []
    compared = []

    async def inner(scope, receive, send):
        seen.append(scope["state"][ROLE_STATE_KEY])

    import legacy2mcp.http_auth as http_auth

    real = http_auth.hmac.compare_digest
    monkeypatch.setattr(http_auth.hmac, "compare_digest", lambda a, b: compared.append(b) or real(a, b))
    middleware = BearerTokenMiddleware(
        inner, tokens={READER_TOKEN: "reader", OPERATOR_TOKEN: "operator", LEGACY_TOKEN: None}
    )

    scope = {"type": "http", "headers": [(b"authorization", f"Bearer {READER_TOKEN}".encode())], "state": {}}
    await middleware(scope, None, None)

    assert seen == ["reader"]
    # no early return on the first match: all three tokens are compared
    assert len(compared) == 3


def test_the_middleware_refuses_an_empty_token():
    async def inner(scope, receive, send):
        pass

    with pytest.raises(ValueError, match="no empty token"):
        BearerTokenMiddleware(inner, tokens={"": "reader"})
    with pytest.raises(ValueError, match="at least one token"):
        BearerTokenMiddleware(inner)


# --- config -----------------------------------------------------------------


def test_per_role_patterns_on_an_adapter_are_checked():
    assert _adapter({"roles": {"reader": ["get_*"]}}).authorization.roles == {"reader": ["get_*"]}
    assert _adapter({"roles": {}}).authorization.roles == {}
    assert _adapter({"denied_tool_patterns": ["x"]}).authorization.roles is None
    with pytest.raises(ValidationError, match="may only use letters"):
        _adapter({"roles": {"read er": ["get_*"]}})
    with pytest.raises(ValidationError, match="for role 'reader' must not be empty"):
        _adapter({"roles": {"reader": [""]}})


def test_a_misspelled_authorization_key_is_refused():
    with pytest.raises(ValidationError, match="allow_tool_patterns"):
        _adapter({"allow_tool_patterns": ["get_*"]})
    with pytest.raises(ValidationError, match="role"):
        AuthorizationConfig(role={"reader": {"token_env": "X"}})


def test_an_empty_pattern_is_refused():
    with pytest.raises(ValidationError, match="must not be empty"):
        _adapter({"allowed_tool_patterns": [" "]})


def test_stdio_role_must_be_a_defined_role_when_roles_exist():
    with pytest.raises(ValidationError, match="stdio_role 'admin' is not one of authorization.roles"):
        AuthorizationConfig(stdio_role="admin", roles={"reader": {"token_env": "R"}})
    assert AuthorizationConfig(stdio_role="admin").stdio_role == "admin"


def test_role_names_and_token_envs_are_checked():
    with pytest.raises(ValidationError, match="may only use letters"):
        AuthorizationConfig(roles={"server.token_env": {"token_env": "R"}})
    with pytest.raises(ValidationError, match="use the same token_env"):
        AuthorizationConfig(roles={"a": {"token_env": "R"}, "b": {"token_env": "R"}})


def test_two_entries_sharing_a_token_fail_at_startup(tmp_path, monkeypatch):
    monkeypatch.setenv("L2M_READER_TOKEN", READER_TOKEN)
    monkeypatch.setenv("L2M_LEGACY_TOKEN", READER_TOKEN)
    config = _config(
        tmp_path,
        [],
        server=ServerConfig(transport="http", token_env="L2M_LEGACY_TOKEN"),
        authorization=AuthorizationConfig(roles={"reader": {"token_env": "L2M_READER_TOKEN"}}),
    )
    with pytest.raises(ConfigError, match="hold the same token"):
        config.http_tokens()


def test_an_unset_role_token_is_a_config_error(tmp_path, monkeypatch):
    monkeypatch.delenv("L2M_UNSET_ROLE_TOKEN", raising=False)
    config = _config(
        tmp_path,
        [],
        server=ServerConfig(transport="http"),
        authorization=AuthorizationConfig(roles={"reader": {"token_env": "L2M_UNSET_ROLE_TOKEN"}}),
    )
    with pytest.raises(ConfigError, match="'L2M_UNSET_ROLE_TOKEN' is not set"):
        config.http_tokens()


def test_role_tokens_satisfy_the_beyond_localhost_check():
    authz = AuthorizationConfig(roles={"reader": {"token_env": "R"}})
    config = Legacy2McpConfig(server=ServerConfig(transport="http", host="0.0.0.0"), authorization=authz)
    assert config.server.host == "0.0.0.0"


def test_the_yaml_shape_from_the_design_loads(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "server:\n  transport: http\n"
        "authorization:\n  stdio_role: operator\n  roles:\n"
        "    reader: {token_env: L2M_READER_TOKEN}\n    operator: {token_env: L2M_OPERATOR_TOKEN}\n"
        "adapters:\n  - id: orders\n    type: rest\n    config: {base_url: 'http://127.0.0.1:9'}\n"
        "    authorization:\n      allowed_tool_patterns: ['get_*', 'list_*']\n"
        "      denied_tool_patterns: ['get_internal_*']\n",
        encoding="utf-8",
    )
    config = load_config(str(path))

    assert config.authorization.stdio_role == "operator"
    assert sorted(config.authorization.roles) == ["operator", "reader"]
    assert config.adapters[0].authorization.denied_tool_patterns == ["get_internal_*"]


def test_run_refuses_http_when_a_role_token_is_unset(tmp_path, monkeypatch, capsys):
    from legacy2mcp import cli

    monkeypatch.delenv("L2M_UNSET_ROLE_TOKEN", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(
        "server:\n  transport: http\n"
        "authorization:\n  roles:\n    reader: {token_env: L2M_UNSET_ROLE_TOKEN}\n"
        "security:\n  audit:\n    enabled: false\nadapters: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.argv", ["legacy2mcp", "run", "--config", str(config)])

    with pytest.raises(SystemExit) as excinfo:
        cli.main()

    assert excinfo.value.code == 1
    assert "'L2M_UNSET_ROLE_TOKEN' is not set" in capsys.readouterr().err


# --- per-role patterns ------------------------------------------------------

ROLE_PATTERNS = {"reader": ["get_*", "list_*"], "auditor": ["get_internal_*"]}


def _billing() -> AdapterConfig:
    """A second adapter with no roles map: every caller keeps seeing it."""
    return AdapterConfig(
        id="billing",
        type="rest",
        config={
            "base_url": "http://127.0.0.1:9",
            "endpoints": [{"name": "list_invoices", "method": "GET", "path": "/invoices"}],
        },
    )


def _stdio_app(tmp_path, stdio_role, authz=None, **server) -> Legacy2McpApp:
    adapters = [_adapter(authz or {"roles": ROLE_PATTERNS}), _billing()]
    authorization = AuthorizationConfig(stdio_role=stdio_role) if stdio_role else None
    server_config = ServerConfig(name="test-authz-roles", **server)
    return Legacy2McpApp(
        _config(tmp_path, adapters, server=server_config, authorization=authorization)
    )


async def _list_and_describe(session):
    listed = await session.list_tools()
    caps = await session.call_tool("describe_capabilities", {})
    described = sorted(t["name"] for t in json.loads(caps.content[0].text)["tools"])
    return sorted(t.name for t in listed.tools), described


def test_the_policy_checks_the_role_only_when_a_roles_map_exists():
    policy = ToolPolicy(allowed=None, denied=(), roles={"reader": ("get_*",), "nobody": ()})
    assert policy.permits_role("get_order", "reader")
    assert not policy.permits_role("list_orders", "reader")
    # an unlisted role, a listed role with no patterns, and no role at all get nothing
    assert not policy.permits_role("get_order", "operator")
    assert not policy.permits_role("get_order", "nobody")
    assert not policy.permits_role("get_order", None)
    # no roles map: every caller passes this step
    assert ToolPolicy(allowed=None, denied=()).permits_role("get_order", None)
    assert not ToolPolicy(allowed=None, denied=(), roles={}).permits_role("get_order", "reader")


@pytest.mark.asyncio
async def test_a_listed_role_sees_only_its_patterns_tools(tmp_path):
    app = _stdio_app(tmp_path, "reader")
    try:
        listed, described = await _stdio_session(app, _list_and_describe)
    finally:
        app.close()

    assert listed == [
        "billing_list_invoices",
        "describe_capabilities",
        "orders_get_internal_audit",
        "orders_get_order",
        "orders_list_orders",
    ]
    assert described == [n for n in listed if n != "describe_capabilities"]


@pytest.mark.asyncio
async def test_each_role_sees_its_own_patterns(tmp_path):
    app = _stdio_app(tmp_path, "auditor")
    try:
        listed, described = await _stdio_session(app, _list_and_describe)
    finally:
        app.close()

    assert listed == ["billing_list_invoices", "describe_capabilities", "orders_get_internal_audit"]
    assert described == ["billing_list_invoices", "orders_get_internal_audit"]


@pytest.mark.asyncio
async def test_an_unlisted_role_sees_none_of_that_adapters_tools(tmp_path):
    app = _stdio_app(tmp_path, "operator")
    try:
        listed, described = await _stdio_session(app, _list_and_describe)
    finally:
        app.close()

    # nothing from "orders" (it has a roles map without "operator"); "billing" is unchanged
    assert listed == ["billing_list_invoices", "describe_capabilities"]
    assert described == ["billing_list_invoices"]


@pytest.mark.asyncio
async def test_a_caller_with_no_role_sees_none_of_a_roles_mapped_adapters_tools(tmp_path):
    no_role = _stdio_app(tmp_path, None)
    # an HTTP server never gives a requestless call the stdio role either
    requestless = _stdio_app(tmp_path, "reader", transport="http")
    try:
        no_role_listed, _ = await _stdio_session(no_role, _list_and_describe)
        requestless_listed, _ = await _stdio_session(requestless, _list_and_describe)
    finally:
        no_role.close()
        requestless.close()

    assert (
        no_role_listed == requestless_listed == ["billing_list_invoices", "describe_capabilities"]
    )


@pytest.mark.asyncio
async def test_a_refused_call_answers_unknown_tool_and_leaves_one_denied_line(tmp_path):
    app = _stdio_app(tmp_path, "auditor")
    refused = {
        "orders_get_order": "role",  # served, but not to this role
        "orders_create_order": "not_served",  # hidden by the write gate
        "orders_no_such_tool": "not_served",
    }

    async def body(session):
        return [await session.call_tool(name, {"note": "caller-value"}) for name in refused]

    try:
        results = await _stdio_session(app, body)
    finally:
        app.close()

    # the caller gets the same answer each time; only the audit log tells them apart
    assert all(result.is_error for result in results)
    assert [r.content[0].text for r in results] == [f"Unknown tool: '{name}'" for name in refused]
    lines = _audit(tmp_path)
    assert all(isinstance(line.pop("timestamp"), float) for line in lines)
    # exact lines, so the arguments are known to be absent
    assert lines == [
        {"event": "tool_call_denied", "tool": name, "identity": "stdio:auditor", "reason": reason}
        for name, reason in refused.items()
    ]


@pytest.mark.asyncio
async def test_a_long_refused_tool_name_is_cut_in_the_audit_line_only(tmp_path):
    app = _stdio_app(tmp_path, "auditor")
    name = "x" * 5000
    try:
        with pytest.raises(ValueError) as refused:
            await app._dispatch(name, {}, role="auditor")
    finally:
        app.close()

    assert str(refused.value) == f"Unknown tool: '{name}'"
    assert [line["tool"] for line in _audit(tmp_path)] == ["x" * 200 + "..."]


@pytest.mark.asyncio
async def test_a_refused_tool_name_cannot_forge_a_second_audit_line(tmp_path):
    app = _stdio_app(tmp_path, "auditor")
    name = 'orders_x"}\n{"event": "tool_call_success", "tool": "orders_get_order"}\r\x00'
    try:
        with pytest.raises(ValueError):
            await app._dispatch(name, {}, role="auditor")
    finally:
        app.close()

    # read raw: the caller's newline must stay escaped inside the one line
    raw = (tmp_path / "audit.log").read_bytes()
    end = os.linesep.encode()  # "\r\n" on Windows
    assert raw.endswith(end)
    raw = raw.removesuffix(end)
    assert not any(byte in raw for byte in (b"\n", b"\r", b"\x00"))
    line = json.loads(raw)
    assert (line["event"], line["tool"]) == ("tool_call_denied", name)


@pytest.mark.asyncio
async def test_a_refused_call_still_answers_unknown_tool_when_the_audit_write_fails(tmp_path, caplog):
    app = _stdio_app(tmp_path, "auditor")
    (tmp_path / "audit.log").mkdir()  # opening a directory for append fails
    try:
        with caplog.at_level(logging.ERROR, logger="legacy2mcp.server"):
            with pytest.raises(ValueError) as refused:
                await app._dispatch("orders_get_order", {}, role="auditor")
    finally:
        app.close()

    # the caller never sees the audit path; the operator does, in the server log
    assert str(refused.value) == "Unknown tool: 'orders_get_order'"
    assert "Could not write the audit line for a refused tool call" in caplog.text
    assert "audit.log" in caplog.text


@pytest.mark.asyncio
async def test_a_refused_call_writes_nothing_when_auditing_is_off(tmp_path):
    config = _config(tmp_path, [_adapter({"roles": ROLE_PATTERNS})])
    config.security.audit.enabled = False
    app = Legacy2McpApp(config)
    try:
        with pytest.raises(ValueError, match=r"^Unknown tool: 'orders_get_order'$"):
            await app._dispatch("orders_get_order", {}, role="auditor")
    finally:
        app.close()

    assert not (tmp_path / "audit.log").exists()


@pytest.mark.asyncio
async def test_the_stdio_role_reaches_the_tool_and_the_audit_line(tmp_path):
    app = _stdio_app(tmp_path, "reader")

    async def body(session):
        # a validation error, so no request leaves for the (absent) REST service
        return await session.call_tool("orders_get_order", {"order_id": "not-a-number"})

    try:
        result = await _stdio_session(app, body)
    finally:
        app.close()

    assert result.is_error is True
    assert "Unknown tool" not in result.content[0].text
    lines = _audit(tmp_path)
    assert [line["event"] for line in lines] == ["tool_call_start", "tool_call_error"]
    assert {line["identity"] for line in lines} == {"stdio:reader"}


def test_role_patterns_only_narrow_the_static_patterns_and_the_write_gate(tmp_path):
    authz = {"denied_tool_patterns": ["get_internal_*"], "roles": {"reader": ["*"]}}
    app = _stdio_app(tmp_path, "reader", authz=authz)
    try:
        visible = set(app._visible_tools("reader"))
    finally:
        app.close()

    # "*" brings back neither the denied tool nor create_order, a write with writes off
    assert visible == {
        "billing_list_invoices",
        "describe_capabilities",
        "orders_get_order",
        "orders_list_orders",
    }


def test_adapters_without_a_roles_map_are_unchanged(tmp_path):
    app = _stdio_app(tmp_path, "reader", authz={"denied_tool_patterns": ["get_internal_*"]})
    try:
        assert app._role_rules == {}
        assert app._visible_tools(None) is app._tools
        assert set(app._visible_tools("anyone")) == {
            "billing_list_invoices",
            "describe_capabilities",
            "orders_get_order",
            "orders_list_orders",
        }
    finally:
        app.close()


def test_a_role_or_role_pattern_that_matches_nothing_logs_a_warning(tmp_path, caplog):
    authz = {"roles": {"reader": ["get_*", "selcet_*"], "raeder": ["list_*"]}}
    with caplog.at_level(logging.WARNING, logger="legacy2mcp.server"):
        _stdio_app(tmp_path, "reader", authz=authz).close()

    assert "role 'reader' pattern 'selcet_*' matches none of its tools" in caplog.text
    assert "authorization role 'raeder' is neither in top-level authorization.roles" in caplog.text
    assert "'get_*'" not in caplog.text
    assert "'list_*'" not in caplog.text
    assert "role 'reader' is neither" not in caplog.text


def test_an_empty_roles_map_logs_a_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="legacy2mcp.server"):
        app = _stdio_app(tmp_path, "reader", authz={"roles": {}})
    try:
        assert set(app._visible_tools("reader")) == {
            "billing_list_invoices",
            "describe_capabilities",
        }
    finally:
        app.close()

    assert "authorization.roles is empty, so no caller sees any of its tools" in caplog.text


async def _http_role_session(url: str, token: str):
    """tools/list, describe_capabilities, then two probes: a tool the allow/deny
    patterns hide from everyone, and orders_get_order with an argument that
    fails validation, so a caller allowed to use it gets a validation error
    and never reaches the network."""
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10) as http:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed, described = await _list_and_describe(session)
                denied = await session.call_tool("orders_get_internal_audit", {})
                probe = await session.call_tool("orders_get_order", {"order_id": "not-a-number"})
                return listed, described, denied.content[0].text, probe.content[0].text


ROLE_HIDDEN = "Unknown tool: 'orders_get_order'"


@pytest.mark.asyncio
async def test_over_http_each_token_gets_its_roles_tools(tmp_path, monkeypatch):
    authz = {
        "roles": {"reader": ["get_*", "list_*"], "operator": ["*"]},
        "denied_tool_patterns": ["get_internal_*"],
    }
    adapters = [_adapter(authz), _billing()]
    with _Running(_http_app(tmp_path, monkeypatch, adapters=adapters)) as running:
        reader = await _http_role_session(running.url, READER_TOKEN)
        operator = await _http_role_session(running.url, OPERATOR_TOKEN)
        legacy = await _http_role_session(running.url, LEGACY_TOKEN)

    denied = "Unknown tool: 'orders_get_internal_audit'"
    expected = [
        "billing_list_invoices",
        "describe_capabilities",
        "orders_get_order",
        "orders_list_orders",
    ]
    described = [n for n in expected if n != "describe_capabilities"]
    assert reader[:3] == operator[:3] == (expected, described, denied)
    # both roles may call orders_get_order: the bad argument fails validation instead
    for _, _, _, probe in (reader, operator):
        assert "Unknown tool" not in probe
        assert "failed schema validation" in probe
    # server.token_env's token has no role: nothing from "orders", "billing" unchanged
    assert legacy == (
        ["billing_list_invoices", "describe_capabilities"],
        ["billing_list_invoices"],
        denied,
        ROLE_HIDDEN,
    )
    identities = {line["identity"] for line in _audit(tmp_path)}
    assert identities == {"http:reader", "http:operator", f"http:{LEGACY_TOKEN_LABEL}"}


@pytest.mark.asyncio
async def test_over_http_an_unlisted_role_gets_nothing_from_a_roles_mapped_adapter(
    tmp_path, monkeypatch
):
    adapters = [_adapter({"roles": {"operator": ["*"]}}), _billing()]
    with _Running(_http_app(tmp_path, monkeypatch, legacy=False, adapters=adapters)) as running:
        reader = await _http_role_session(running.url, READER_TOKEN)
        operator = await _http_role_session(running.url, OPERATOR_TOKEN)

    assert reader[0] == ["billing_list_invoices", "describe_capabilities"]
    assert reader[1] == ["billing_list_invoices"]
    assert reader[3] == ROLE_HIDDEN
    assert "orders_get_order" in operator[0]
    assert "orders_get_internal_audit" in operator[0]
    assert "Unknown tool" not in operator[3]
    assert "failed schema validation" in operator[3]


def test_the_yaml_shape_with_roles_loads(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "authorization:\n  stdio_role: reader\n"
        "adapters:\n  - id: orders\n    type: rest\n    config: {base_url: 'http://127.0.0.1:9'}\n"
        "    authorization:\n      roles:\n        reader: ['select_*']\n"
        "        operator: ['select_*', 'insert_*']\n",
        encoding="utf-8",
    )
    config = load_config(str(path))

    assert config.adapters[0].authorization.roles == {
        "reader": ["select_*"],
        "operator": ["select_*", "insert_*"],
    }
