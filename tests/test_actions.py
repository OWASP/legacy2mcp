"""
Issue #589 PR 1: the physical-world action safety layer.

Uses an in-memory fake device adapter wired through the real
`Legacy2McpApp` discovery, registration, `_dispatch`, real MCP client/server
in-memory transport (for elicitation) and audit log. No hardware, no network.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal

import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from pydantic import ValidationError

import legacy2mcp.server as server_module
from legacy2mcp.config import (
    ActionPolicyConfig,
    ActionsConfig,
    AdapterConfig,
    AuditConfig,
    AuthorizationConfig,
    ConfigError,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
    load_config,
)
from legacy2mcp.security.actions import (
    ActionGuard,
    ActionRefused,
    RiskLevel,
    token_fingerprint,
)
from legacy2mcp.security.audit import AuditLogger
from legacy2mcp.server import Legacy2McpApp
from tests.fake_device_adapter import DEVICE_ID, ConfirmNamedAdapter, FakeDeviceAdapter

OPERATOR = "stdio:operator"


def _config(
    tmp_path,
    actions,
    *,
    security_actions=None,
    audit_enabled=True,
    authorization=None,
    endpoints=None,
    allow_writes=False,
    adapter_id="home",
    adapter_authorization=None,
):
    if endpoints is not None:
        adapter = AdapterConfig(
            id=adapter_id,
            type="rest",
            config={
                "base_url": "http://127.0.0.1:9",
                "allow_write_operations": allow_writes,
                "endpoints": endpoints,
            },
            authorization=adapter_authorization,
            actions=actions,
        )
    else:
        adapter = AdapterConfig(
            id=adapter_id,
            type="rest",
            config={"base_url": "http://127.0.0.1:9"},
            authorization=adapter_authorization,
            actions=actions,
        )
    return Legacy2McpConfig(
        server=ServerConfig(name="test-actions"),
        authorization=authorization or AuthorizationConfig(stdio_role="operator"),
        adapters=[adapter],
        security=SecurityConfig(
            audit=AuditConfig(enabled=audit_enabled, path=str(tmp_path / "audit.log")),
            actions=security_actions or ActionsConfig(),
        ),
    )


def _app(monkeypatch, tmp_path, actions, **kwargs):
    clock = kwargs.pop("clock", None)
    fake = FakeDeviceAdapter(adapter_id=kwargs.get("adapter_id", "home"))
    monkeypatch.setattr(server_module, "build_adapter", lambda cfg: fake)
    config = _config(tmp_path, actions, **kwargs)
    app = Legacy2McpApp(config, action_clock=clock)
    return app, fake


def _lines(tmp_path) -> list[dict]:
    path = tmp_path / "audit.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _events(tmp_path) -> list[str]:
    return [line["event"] for line in _lines(tmp_path)]


async def _call(app, name, arguments, *, identity=OPERATOR, role="operator", ctx=None):
    content = await app._dispatch(name, arguments, identity=identity, role=role, ctx=ctx)
    return json.loads(content[0].text)


async def _stdio_session(app, body, elicitation_callback=None):
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        server_task = asyncio.create_task(
            app.mcp_server.run(*server_streams, app.mcp_server.create_initialization_options())
        )
        try:
            async with ClientSession(
                *client_streams, elicitation_callback=elicitation_callback
            ) as session:
                await session.initialize()
                return await body(session)
        finally:
            server_task.cancel()
            try:
                await server_task
            except (asyncio.CancelledError, Exception):
                pass


# --- fail-closed registration and classification ----------------------------


def test_undeclared_write_and_critical_action_are_not_registered(monkeypatch, tmp_path):
    actions = {
        "set_thermostat": ActionPolicyConfig(),
        "unlock_door": ActionPolicyConfig(confirmation="tool_call"),
        "move_robot": ActionPolicyConfig(),  # adapter declares critical: still hidden in v1
        "mystery_write": ActionPolicyConfig(),  # no ActionSpec: startup config error
    }
    with pytest.raises(ValueError, match="no ActionSpec"):
        _app(monkeypatch, tmp_path, actions)

    actions.pop("mystery_write")
    app, fake = _app(monkeypatch, tmp_path, actions)
    try:
        names = set(app._tools)
        assert "home_get_lock_state" in names
        assert "home_set_thermostat" in names
        assert "home_unlock_door" in names
        assert "confirm_action" in names
        # fail-closed: an undeclared write is hidden, a critical action is not exposed
        assert "home_mystery_write" not in names
        assert "home_move_robot" not in names
    finally:
        app.close()


def test_undeclared_write_is_hidden_even_when_not_mentioned_in_config(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path, {"set_thermostat": ActionPolicyConfig()})
    try:
        assert "home_mystery_write" not in app._tools
        with pytest.raises(ValueError, match="Unknown tool"):
            asyncio.run(app._dispatch("home_mystery_write", {"device_id": DEVICE_ID}))
    finally:
        app.close()


def test_config_may_raise_risk_but_never_lower_it(monkeypatch, tmp_path):
    raised = {
        "set_thermostat": ActionPolicyConfig(risk="high", confirmation="tool_call"),
    }
    app, fake = _app(monkeypatch, tmp_path, raised)
    try:
        registered = app.actions.registered_action("home_set_thermostat")
        assert registered is not None
        assert registered.risk is RiskLevel.HIGH
        # raised from low to high: now it needs confirmation and does not run directly
        result = asyncio.run(
            _call(app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 22})
        )
        assert result["status"] == "confirmation_required"
        assert result["risk"] == "high"
        assert fake.action_invoke_count == 0
    finally:
        app.close()

    lowered = {"unlock_door": ActionPolicyConfig(risk="low")}
    with pytest.raises(ValueError, match="never lower"):
        _app(monkeypatch, tmp_path, lowered)


def test_config_critical_risk_is_a_config_error(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
server:
  name: test
adapters:
  - id: home
    type: rest
    config:
      base_url: http://127.0.0.1:9
    actions:
      unlock_door:
        risk: critical
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(str(config_path))
    assert "critical" in str(excinfo.value)

    with pytest.raises(ValidationError):
        ActionPolicyConfig(risk="read")


def test_action_config_key_must_name_a_declared_action(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="no ActionSpec"):
        _app(monkeypatch, tmp_path, {"get_lock_state": ActionPolicyConfig()})
    with pytest.raises(ValueError, match="matches none"):
        _app(monkeypatch, tmp_path, {"no_such_tool": ActionPolicyConfig()})


def test_config_device_arg_must_match_the_adapter_declaration(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="device_arg"):
        _app(
            monkeypatch,
            tmp_path,
            {"unlock_door": ActionPolicyConfig(device_arg="other_id")},
        )
    app, _ = _app(
        monkeypatch,
        tmp_path,
        {"unlock_door": ActionPolicyConfig(device_arg="device_id")},
    )
    app.close()


def test_audit_must_be_enabled_for_an_action_surface(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="security.audit.enabled"):
        _app(
            monkeypatch,
            tmp_path,
            {"set_thermostat": ActionPolicyConfig()},
            audit_enabled=False,
        )


def test_non_action_adapters_keep_the_old_write_gate(tmp_path):
    endpoints = [
        {"name": "list_orders", "method": "GET", "path": "/orders"},
        {"name": "create_order", "method": "POST", "path": "/orders", "write": True},
    ]
    allowed = Legacy2McpApp(_config(tmp_path, None, endpoints=endpoints, allow_writes=True))
    denied = Legacy2McpApp(_config(tmp_path, None, endpoints=endpoints, allow_writes=False))
    try:
        assert "home_create_order" in allowed._tools
        assert "home_create_order" not in denied._tools
    finally:
        allowed.close()
        denied.close()


def test_missing_or_blank_device_argument_is_refused(monkeypatch, tmp_path):
    app, fake = _app(monkeypatch, tmp_path, {"set_thermostat": ActionPolicyConfig()})
    try:
        with pytest.raises(ValueError, match="device_id"):
            asyncio.run(_call(app, "home_set_thermostat", {"device_id": "  ", "temperature": 22}))
        assert fake.action_invoke_count == 0
        refusals = [line for line in _lines(tmp_path) if line["event"] == "action_refusal"]
        assert refusals[-1]["reason"] == "missing_device"
        assert refusals[-1]["risk"] == "low"
    finally:
        app.close()


# --- low risk direct action -------------------------------------------------


async def test_low_risk_action_runs_directly_and_is_audited(monkeypatch, tmp_path):
    app, fake = _app(monkeypatch, tmp_path, {"set_thermostat": ActionPolicyConfig()})
    try:
        result = await _call(
            app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 21.5}
        )
    finally:
        app.close()

    assert result == {
        "status": "completed",
        "tool": "home_set_thermostat",
        "risk": "low",
        "device": DEVICE_ID,
        "result": {"device_id": DEVICE_ID, "thermostat": 21.5, "ok": True},
    }
    assert fake.action_invoke_count == 1
    lines = _lines(tmp_path)
    events = [line["event"] for line in lines]
    assert "action_dispatch" in events and "action_success" in events
    dispatch = next(line for line in lines if line["event"] == "action_dispatch")
    assert dispatch["risk"] == "low"
    assert dispatch["device"] == DEVICE_ID
    assert dispatch["identity"] == OPERATOR
    assert dispatch["method"] == "direct"
    assert dispatch["arguments"] == {"device_id": DEVICE_ID, "temperature": 21.5}
    success = next(line for line in lines if line["event"] == "action_success")
    assert success["risk"] == "low"
    assert "duration_ms" in success


async def test_sensitive_action_arguments_are_redacted_in_action_audit(monkeypatch, tmp_path):
    app, fake = _app(
        monkeypatch,
        tmp_path,
        {"set_access_pin": ActionPolicyConfig()},
        security_actions=ActionsConfig(dry_run=True),
    )
    try:
        result = await _call(app, "home_set_access_pin", {"device_id": DEVICE_ID, "pin": "123456"})
    finally:
        app.close()

    assert result["status"] == "dry_run"
    assert fake.action_invoke_count == 0
    lines = _lines(tmp_path)
    dry = next(line for line in lines if line["event"] == "action_dry_run")
    assert dry["arguments"] == {"device_id": DEVICE_ID, "pin": "[redacted]"}
    assert dry["risk"] == "low"
    assert "123456" not in (tmp_path / "audit.log").read_text(encoding="utf-8")


# --- confirmation: tool_call (opt-in) ---------------------------------------


async def test_high_risk_tool_call_flow_is_single_use_and_bound(monkeypatch, tmp_path):
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(monkeypatch, tmp_path, actions)
    try:
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        assert prepared["status"] == "confirmation_required"
        assert prepared["risk"] == "high"
        assert prepared["confirmation_method"] == "tool_call"
        assert prepared["summary"] == f"Unlock the {DEVICE_ID} door"
        assert prepared["device"] == DEVICE_ID
        token = prepared["token"]
        assert len(token) >= 22  # >= 128 bits from secrets.token_urlsafe(32)
        assert fake.action_invoke_count == 0
        assert fake.state[DEVICE_ID]["locked"] is True
        raw_audit = (tmp_path / "audit.log").read_text(encoding="utf-8")
        assert token not in raw_audit
        prepare = next(line for line in _lines(tmp_path) if line["event"] == "action_prepare")
        assert prepare["token_fingerprint"] == token_fingerprint(token)
        assert prepare["risk"] == "high"
        assert prepare["method"] == "tool_call"

        confirmed = await _call(app, "confirm_action", {"token": token})
        assert confirmed == {
            "status": "completed",
            "tool": "home_unlock_door",
            "risk": "high",
            "device": DEVICE_ID,
            "result": {"device_id": DEVICE_ID, "locked": False, "ok": True},
        }
        assert fake.action_invoke_count == 1
        assert fake.state[DEVICE_ID]["locked"] is False

        # Replay: refused, never invokes a second time.
        with pytest.raises(ValueError, match="already been used"):
            await _call(app, "confirm_action", {"token": token})
        assert fake.action_invoke_count == 1

        # The confirm tool call audit never records the raw token.
        lines = _lines(tmp_path)
        assert token not in (tmp_path / "audit.log").read_text(encoding="utf-8")
        confirm_starts = [
            line for line in lines
            if line["event"] == "tool_call_start" and line["tool"] == "confirm_action"
        ]
        assert confirm_starts and confirm_starts[0]["arguments"] == {"token": "[redacted]"}
        replay_refusal = next(
            line
            for line in lines
            if line["event"] == "action_refusal" and line["reason"] == "token_replayed"
        )
        # A known closed token keeps the action's audit context.
        assert replay_refusal["tool"] == "home_unlock_door"
        assert replay_refusal["risk"] == "high"
        assert replay_refusal["device"] == DEVICE_ID
        assert replay_refusal["token_fingerprint"] == token_fingerprint(token)
        confirm_event = next(line for line in lines if line["event"] == "action_confirm")
        assert confirm_event["token_fingerprint"] == token_fingerprint(token)
        assert confirm_event["method"] == "tool_call"
        assert any(line["event"] == "action_success" and line["method"] == "tool_call" for line in lines)
    finally:
        app.close()


def test_tool_call_confirmation_is_off_by_default(monkeypatch, tmp_path):
    app, fake = _app(monkeypatch, tmp_path, {"unlock_door": ActionPolicyConfig()})
    try:
        assert "confirm_action" not in app._tools

        async def body():
            with pytest.raises(ValueError, match="does not support MCP elicitation"):
                await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
            assert not hasattr(app.actions, "_pending") or not app.actions._pending

        asyncio.run(body())
        assert fake.action_invoke_count == 0
        refusals = [line for line in _lines(tmp_path) if line["event"] == "action_refusal"]
        assert refusals[-1]["reason"] == "elicitation_unsupported"
        assert refusals[-1]["method"] == "elicitation"
    finally:
        app.close()


async def test_confirm_token_expires(monkeypatch, tmp_path):
    now = [1000.0]
    actions = {
        "unlock_door": ActionPolicyConfig(
            confirmation="tool_call", confirmation_ttl_seconds=10
        )
    }
    app, fake = _app(monkeypatch, tmp_path, actions, clock=lambda: now[0])
    try:
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        token = prepared["token"]
        now[0] += 11
        with pytest.raises(ValueError, match="expired"):
            await _call(app, "confirm_action", {"token": token})
        assert fake.action_invoke_count == 0
        refusals = [line for line in _lines(tmp_path) if line["event"] == "action_refusal"]
        assert refusals[-1]["reason"] == "token_expired"
        assert refusals[-1]["token_fingerprint"] == token_fingerprint(token)
        assert refusals[-1]["tool"] == "home_unlock_door"
        assert refusals[-1]["risk"] == "high"
        assert refusals[-1]["device"] == DEVICE_ID
    finally:
        app.close()


async def test_confirm_token_is_bound_to_identity_and_role(monkeypatch, tmp_path):
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(monkeypatch, tmp_path, actions)
    try:
        prepared = await _call(
            app, "home_unlock_door", {"device_id": DEVICE_ID},
            identity="stdio:alice", role="operator",
        )
        token = prepared["token"]

        with pytest.raises(ValueError, match="different caller"):
            await _call(app, "confirm_action", {"token": token},
                        identity="stdio:bob", role="operator")
        with pytest.raises(ValueError, match="different role"):
            await _call(app, "confirm_action", {"token": token},
                        identity="stdio:alice", role="viewer")
        assert fake.action_invoke_count == 0
        reasons = [line["reason"] for line in _lines(tmp_path) if line["event"] == "action_refusal"]
        assert "identity_mismatch" in reasons and "role_mismatch" in reasons

        # A wrong caller does not burn the legitimate caller's token.
        result = await _call(app, "confirm_action", {"token": token},
                             identity="stdio:alice", role="operator")
        assert result["status"] == "completed"
        assert fake.action_invoke_count == 1
    finally:
        app.close()


async def test_confirm_token_is_bound_to_the_prepared_arguments(monkeypatch, tmp_path):
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(monkeypatch, tmp_path, actions)
    try:
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        token = prepared["token"]
        with pytest.raises(ActionRefused) as excinfo:
            await app.actions.handle_confirm(
                token,
                identity=OPERATOR,
                role="operator",
                adapter_lookup=lambda name: app._tools.get(name),
                arguments={"device_id": "back-door"},
            )
        assert excinfo.value.reason == "arguments_mismatch"
        assert fake.action_invoke_count == 0
        assert any(
            line["event"] == "action_refusal" and line["reason"] == "arguments_mismatch"
            for line in _lines(tmp_path)
        )
        # Token is still usable for the exact prepared arguments.
        result = await app.actions.handle_confirm(
            token,
            identity=OPERATOR,
            role="operator",
            adapter_lookup=lambda name: app._tools.get(name),
            arguments={"device_id": DEVICE_ID},
        )
        assert result["status"] == "completed"
        assert fake.action_invoke_count == 1
    finally:
        app.close()


async def test_concurrent_confirm_executes_exactly_once(monkeypatch, tmp_path):
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(monkeypatch, tmp_path, actions)
    try:
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        token = prepared["token"]
        gate = asyncio.Event()
        fake.gate = gate

        first = asyncio.create_task(_call(app, "confirm_action", {"token": token}))
        for _ in range(100):
            if fake.action_invoke_count == 1:
                break
            await asyncio.sleep(0.01)
        assert fake.action_invoke_count == 1

        second = asyncio.create_task(_call(app, "confirm_action", {"token": token}))
        results = await asyncio.gather(second, return_exceptions=True)
        assert isinstance(results[0], ValueError)
        assert "already been used" in str(results[0])
        assert not first.done()

        gate.set()
        first_result = await first
        assert first_result["status"] == "completed"
        assert fake.action_invoke_count == 1
        assert fake.state[DEVICE_ID]["locked"] is False
    finally:
        app.close()


# --- confirmation: MCP elicitation (default) --------------------------------


async def test_high_risk_elicitation_accept_runs_once(monkeypatch, tmp_path):
    seen = []

    async def accept(context, params):
        seen.append(params)
        return server_mcp_types().ElicitResult(action="accept", content={"confirm": True})

    app, fake = _app(monkeypatch, tmp_path, {"unlock_door": ActionPolicyConfig()})
    try:
        async def body(session):
            return await session.call_tool(
                "home_unlock_door", {"device_id": DEVICE_ID}
            )

        result = await _stdio_session(app, body, elicitation_callback=accept)
        assert result.is_error is not True
        payload = json.loads(result.content[0].text)
        assert payload["status"] == "completed"
        assert payload["result"]["locked"] is False
        assert fake.action_invoke_count == 1
        assert len(seen) == 1
        assert seen[0].message.startswith("Confirm high-risk action")
        assert f"Unlock the {DEVICE_ID} door" in seen[0].message
        assert seen[0].requested_schema["properties"]["confirm"]["type"] == "boolean"
        lines = _lines(tmp_path)
        methods = [
            line.get("method") for line in lines
            if line["event"] in {"action_prepare", "action_confirm", "action_dispatch", "action_success"}
        ]
        assert methods == ["elicitation", "elicitation", "elicitation", "elicitation"]
        assert any(line["identity"] == OPERATOR for line in lines if line["event"] == "action_confirm")
    finally:
        app.close()


@pytest.mark.parametrize(
    ("action", "content", "reason"),
    [
        ("decline", None, "declined"),
        ("cancel", None, "cancelled"),
        ("accept", {"confirm": False}, "declined"),
    ],
)
async def test_high_risk_elicitation_non_positive_refuses_and_sends_nothing(
    monkeypatch, tmp_path, action, content, reason
):
    async def callback(context, params):
        return server_mcp_types().ElicitResult(action=action, content=content)

    app, fake = _app(monkeypatch, tmp_path, {"unlock_door": ActionPolicyConfig()})
    try:
        async def body(session):
            return await session.call_tool("home_unlock_door", {"device_id": DEVICE_ID})

        result = await _stdio_session(app, body, elicitation_callback=callback)
        assert result.is_error is True
        assert fake.action_invoke_count == 0
        refusals = [line for line in _lines(tmp_path) if line["event"] == "action_refusal"]
        assert refusals[-1]["reason"] == reason
        assert refusals[-1]["risk"] == "high"
        assert refusals[-1]["method"] == "elicitation"
        assert not any(line["event"] == "action_dispatch" for line in _lines(tmp_path))
    finally:
        app.close()


async def test_high_risk_without_elicitation_capability_refuses(monkeypatch, tmp_path):
    app, fake = _app(monkeypatch, tmp_path, {"unlock_door": ActionPolicyConfig()})
    try:
        async def body(session):
            return await session.call_tool("home_unlock_door", {"device_id": DEVICE_ID})

        result = await _stdio_session(app, body)  # no elicitation_callback
        assert result.is_error is True
        assert "does not support MCP elicitation" in result.content[0].text
        assert fake.action_invoke_count == 0
        refusal = next(line for line in _lines(tmp_path) if line["event"] == "action_refusal")
        assert refusal["reason"] == "elicitation_unsupported"
    finally:
        app.close()


def server_mcp_types():
    import mcp.types as types

    return types


# --- unknown outcome must never be retried ----------------------------------


async def test_timeout_after_send_reports_unknown_and_does_not_retry(monkeypatch, tmp_path):
    app, fake = _app(monkeypatch, tmp_path, {"set_thermostat": ActionPolicyConfig()})
    try:
        fake.next_exception = TimeoutError("device did not answer")
        result = await _call(
            app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 23}
        )
        assert result["status"] == "unknown"
        assert result["tool"] == "home_set_thermostat"
        assert result["risk"] == "low"
        assert result["device"] == DEVICE_ID
        assert set(result["check_with"]) == {"home_get_lock_state", "home_get_robot_position"}
        assert "not retried" in result["message"]
        assert fake.action_invoke_count == 1
        lines = _lines(tmp_path)
        assert [line["event"] for line in lines if line["event"].startswith("action_")] == [
            "action_dispatch",
            "action_unknown",
        ]
        unknown = next(line for line in lines if line["event"] == "action_unknown")
        assert "device did not answer" in unknown["error"]
    finally:
        app.close()


async def test_unknown_adapter_error_after_send_is_unknown(monkeypatch, tmp_path):
    app, fake = _app(monkeypatch, tmp_path, {"set_thermostat": ActionPolicyConfig()})
    try:
        from legacy2mcp.adapters.base import AdapterError

        fake.next_exception = AdapterError("connection reset after send", outcome_unknown=True)
        result = await _call(
            app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 23}
        )
        assert result["status"] == "unknown"
        assert any(line["event"] == "action_unknown" for line in _lines(tmp_path))
    finally:
        app.close()


async def test_timeout_on_confirmed_action_consumes_token_and_returns_unknown(monkeypatch, tmp_path):
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(monkeypatch, tmp_path, actions)
    try:
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        token = prepared["token"]
        fake.next_exception = TimeoutError("lost connection")
        result = await _call(app, "confirm_action", {"token": token})
        assert result["status"] == "unknown"
        assert fake.action_invoke_count == 1

        with pytest.raises(ValueError, match="already been used"):
            await _call(app, "confirm_action", {"token": token})
        assert fake.action_invoke_count == 1
        assert any(line["event"] == "action_unknown" for line in _lines(tmp_path))
    finally:
        app.close()


async def test_definite_adapter_error_is_an_error_not_unknown(monkeypatch, tmp_path):
    from legacy2mcp.adapters.base import AdapterError

    app, fake = _app(monkeypatch, tmp_path, {"set_thermostat": ActionPolicyConfig()})
    try:
        fake.next_exception = AdapterError("device rejected the command")
        with pytest.raises(ValueError, match="device rejected"):
            await _call(app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 23})
        events = _events(tmp_path)
        assert "action_error" in events
        assert "action_unknown" not in events
        assert "tool_call_error" in events
        assert fake.action_invoke_count == 1
    finally:
        app.close()


# --- dry run ----------------------------------------------------------------


async def test_dry_run_sends_nothing_for_low_and_high_actions(monkeypatch, tmp_path):
    actions = {
        "set_thermostat": ActionPolicyConfig(),
        "unlock_door": ActionPolicyConfig(confirmation="tool_call"),
        "reboot_hub": ActionPolicyConfig(),
    }
    app, fake = _app(
        monkeypatch,
        tmp_path,
        actions,
        security_actions=ActionsConfig(dry_run=True),
    )
    try:
        low = await _call(
            app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 25}
        )
        assert low["status"] == "dry_run"
        assert low["summary"] == f"Set the {DEVICE_ID} thermostat to 25 degrees"
        high = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        assert high["status"] == "dry_run"
        assert "token" not in high
        fallback = await _call(app, "home_reboot_hub", {"device_id": DEVICE_ID})
        assert fallback["status"] == "dry_run"
        assert "reboot_hub" in fallback["summary"] and DEVICE_ID in fallback["summary"]
    finally:
        app.close()

    assert fake.action_invoke_count == 0
    lines = _lines(tmp_path)
    dry_events = [line for line in lines if line["event"] == "action_dry_run"]
    assert len(dry_events) == 3
    assert [e["risk"] for e in dry_events] == ["low", "high", "low"]
    assert not any(
        line["event"] in {"action_dispatch", "action_confirm", "action_prepare"} for line in lines
    )


# --- emergency stop ---------------------------------------------------------


async def test_emergency_stop_config_disables_writes_and_keeps_reads(monkeypatch, tmp_path):
    actions = {
        "set_thermostat": ActionPolicyConfig(),
        "unlock_door": ActionPolicyConfig(confirmation="tool_call"),
    }
    app, fake = _app(
        monkeypatch,
        tmp_path,
        actions,
        security_actions=ActionsConfig(emergency_stop=True),
    )
    try:
        with pytest.raises(ValueError, match="Emergency stop"):
            await _call(app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 22})
        with pytest.raises(ValueError, match="Emergency stop"):
            await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        read = await _call(app, "home_get_lock_state", {"device_id": DEVICE_ID})
        assert read["locked"] is True
    finally:
        app.close()

    assert fake.action_invoke_count == 0
    refusals = [line for line in _lines(tmp_path) if line["event"] == "action_refusal"]
    assert refusals and all(r["reason"] == "emergency_stop" for r in refusals)
    assert {r["risk"] for r in refusals} == {"low", "high"}
    assert not any(line["event"] == "action_dispatch" for line in _lines(tmp_path))


async def test_emergency_stop_sentinel_file_works_without_restart_and_ends_pending(
    monkeypatch, tmp_path
):
    sentinel = tmp_path / "estop"
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(
        monkeypatch,
        tmp_path,
        actions,
        security_actions=ActionsConfig(emergency_stop_file=str(sentinel)),
    )
    try:
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        token = prepared["token"]

        sentinel.write_text("stop", encoding="utf-8")
        with pytest.raises(ValueError, match="Emergency stop"):
            await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        with pytest.raises(ValueError, match="Emergency stop"):
            await _call(app, "confirm_action", {"token": token})
        assert fake.action_invoke_count == 0
        read = await _call(app, "home_get_lock_state", {"device_id": DEVICE_ID})
        assert read["locked"] is True

        # Removing the file clears the file stop, but the pending token was ended.
        sentinel.unlink()
        assert app.actions.is_emergency_stopped() is False
        with pytest.raises(ValueError, match="cancelled"):
            await _call(app, "confirm_action", {"token": token})
        assert fake.action_invoke_count == 0
        cancelled_refusal = next(
            line
            for line in _lines(tmp_path)
            if line["event"] == "action_refusal" and line["reason"] == "token_cancelled"
        )
        assert cancelled_refusal["tool"] == "home_unlock_door"
        assert cancelled_refusal["risk"] == "high"
        assert cancelled_refusal["device"] == DEVICE_ID

        # A fresh prepare/confirm works again once the stop is cleared.
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        result = await _call(app, "confirm_action", {"token": prepared["token"]})
        assert result["status"] == "completed"
        assert fake.action_invoke_count == 1
    finally:
        app.close()


async def test_emergency_stop_signal_latches_and_cannot_be_cleared_by_a_caller(
    monkeypatch, tmp_path
):
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(
        monkeypatch,
        tmp_path,
        actions,
        security_actions=ActionsConfig(emergency_stop_file=str(tmp_path / "absent-estop")),
    )
    try:
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        token = prepared["token"]
        app.actions.trigger_signal_stop()  # same latch the signal handler sets

        assert app.actions.is_emergency_stopped() is True
        with pytest.raises(ValueError, match="Emergency stop"):
            await _call(app, "confirm_action", {"token": token})
        with pytest.raises(ValueError, match="Emergency stop"):
            await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        # reads stay usable
        assert (await _call(app, "home_get_lock_state", {"device_id": DEVICE_ID}))["locked"] is True
        # no MCP caller can clear it
        with pytest.raises(ValueError, match="Unknown tool"):
            await _call(app, "clear_emergency_stop", {})
        assert app.actions.is_emergency_stopped() is True
        assert fake.action_invoke_count == 0
    finally:
        app.close()


@pytest.mark.skipif(os.name == "nt", reason="SIGUSR1 is POSIX-only")
def test_emergency_stop_signal_handler_posix(monkeypatch, tmp_path):
    app, fake = _app(monkeypatch, tmp_path, {"set_thermostat": ActionPolicyConfig()})
    try:
        app.actions.install_signal_handlers()
        signal.raise_signal(signal.SIGUSR1)
        assert app.actions.is_emergency_stopped() is True
        with pytest.raises(ValueError, match="Emergency stop"):
            asyncio.run(
                _call(app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 20})
            )
        assert fake.action_invoke_count == 0
    finally:
        app.close()


# --- audit write failure ----------------------------------------------------


async def test_disabling_action_writes_when_the_action_audit_write_fails(monkeypatch, tmp_path):
    actions = {"set_thermostat": ActionPolicyConfig(), "unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(monkeypatch, tmp_path, actions)
    original = app.audit.log_action

    def failing(event, **kwargs):
        if event in {"action_dispatch", "action_prepare"}:
            raise OSError("disk full")
        return original(event, **kwargs)

    monkeypatch.setattr(app.audit, "log_action", failing)
    try:
        with pytest.raises(ValueError, match="Could not write the audit log"):
            await _call(
                app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 22}
            )
        with pytest.raises(ValueError, match="Could not write the audit log"):
            await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        assert fake.action_invoke_count == 0
        assert not app.actions._pending
    finally:
        app.close()


async def test_a_failing_call_start_audit_refuses_the_action(monkeypatch, tmp_path):
    app, fake = _app(monkeypatch, tmp_path, {"set_thermostat": ActionPolicyConfig()})
    try:
        # A directory can't be opened as the append-only audit file.
        app.audit.path = tmp_path
        with pytest.raises(ValueError, match="Could not write the audit log"):
            await _call(
                app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 22}
            )
        assert fake.action_invoke_count == 0
    finally:
        app.close()


# --- review follow-ups ------------------------------------------------------


async def test_ordinary_adapter_tool_named_confirm_action_is_not_intercepted(
    monkeypatch, tmp_path
):
    adapter = ConfirmNamedAdapter("confirm", {})
    monkeypatch.setattr(server_module, "build_adapter", lambda cfg: adapter)
    app = Legacy2McpApp(_config(tmp_path, None, adapter_id="confirm"))
    try:
        assert app._tools["confirm_action"][0] is adapter
        result = await _call(app, "confirm_action", {"value": "hello"})
        assert result == {"value": "hello"}
    finally:
        app.close()


async def test_adapter_with_reserved_actions_id_is_kept_and_closed(monkeypatch, tmp_path):
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(monkeypatch, tmp_path, actions, adapter_id="_actions")
    try:
        assert app._adapters["_actions"] is fake
        assert app._tools["confirm_action"][0] is not fake

        prepared = await _call(app, "_actions_unlock_door", {"device_id": DEVICE_ID})
        assert prepared["status"] == "confirmation_required"
        result = await _call(app, "confirm_action", {"token": prepared["token"]})
        assert result["status"] == "completed"
        assert fake.action_invoke_count == 1
    finally:
        app.close()
    assert fake.closed is True


async def test_unknown_check_with_is_filtered_by_caller_role(monkeypatch, tmp_path):
    adapter_authorization = {
        "roles": {
            "operator": ["get_lock_state", "set_thermostat"],
            "admin": ["*"],
        }
    }
    app, fake = _app(
        monkeypatch,
        tmp_path,
        {"set_thermostat": ActionPolicyConfig()},
        adapter_authorization=adapter_authorization,
    )
    try:
        fake.next_exception = TimeoutError("device did not answer")
        operator_result = await _call(
            app, "home_set_thermostat", {"device_id": DEVICE_ID, "temperature": 22}
        )
        assert operator_result["status"] == "unknown"
        assert operator_result["check_with"] == ["home_get_lock_state"]

        fake.next_exception = TimeoutError("device did not answer")
        admin_result = await _call(
            app,
            "home_set_thermostat",
            {"device_id": DEVICE_ID, "temperature": 22},
            identity="stdio:admin",
            role="admin",
        )
        assert admin_result["status"] == "unknown"
        assert set(admin_result["check_with"]) == {
            "home_get_lock_state",
            "home_get_robot_position",
        }
    finally:
        app.close()


async def test_elicit_confirmation_refused_if_stop_observed_while_pending(
    monkeypatch, tmp_path
):
    sentinel = tmp_path / "estop"
    started = asyncio.Event()
    release = asyncio.Event()

    async def callback(context, params):
        started.set()
        await release.wait()
        return server_mcp_types().ElicitResult(action="accept", content={"confirm": True})

    app, fake = _app(
        monkeypatch,
        tmp_path,
        {"unlock_door": ActionPolicyConfig()},
        security_actions=ActionsConfig(emergency_stop_file=str(sentinel)),
    )
    try:
        async def body(session):
            call = asyncio.create_task(
                session.call_tool("home_unlock_door", {"device_id": DEVICE_ID})
            )
            await started.wait()
            sentinel.write_text("stop", encoding="utf-8")
            assert app.actions.is_emergency_stopped() is True
            sentinel.unlink()
            assert app.actions.is_emergency_stopped() is False
            release.set()
            return await call

        result = await _stdio_session(app, body, elicitation_callback=callback)
        assert result.is_error is True
        assert "Emergency stop" in result.content[0].text
        assert fake.action_invoke_count == 0
        lines = _lines(tmp_path)
        refusal = next(
            line
            for line in lines
            if line["event"] == "action_refusal" and line["reason"] == "emergency_stop"
        )
        assert refusal["tool"] == "home_unlock_door"
        assert refusal["method"] == "elicitation"
        assert not any(line["event"] == "action_dispatch" for line in lines)
    finally:
        app.close()


async def test_cancelled_action_is_audited_as_unknown_and_token_stays_consumed(
    monkeypatch, tmp_path
):
    actions = {"unlock_door": ActionPolicyConfig(confirmation="tool_call")}
    app, fake = _app(monkeypatch, tmp_path, actions)
    try:
        prepared = await _call(app, "home_unlock_door", {"device_id": DEVICE_ID})
        token = prepared["token"]
        gate = asyncio.Event()
        fake.gate = gate

        task = asyncio.create_task(_call(app, "confirm_action", {"token": token}))
        for _ in range(200):
            if fake.action_invoke_count == 1:
                break
            await asyncio.sleep(0.01)
        assert fake.action_invoke_count == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        lines = _lines(tmp_path)
        unknown = next(line for line in lines if line["event"] == "action_unknown")
        assert "Cancelled" in unknown["error"]
        assert unknown["tool"] == "home_unlock_door"
        assert unknown["risk"] == "high"
        assert unknown["device"] == DEVICE_ID
        with pytest.raises(ValueError, match="already been used"):
            await _call(app, "confirm_action", {"token": token})
        assert fake.action_invoke_count == 1
    finally:
        app.close()


async def test_ordinary_write_is_refused_when_stop_latches_during_validation(
    monkeypatch, tmp_path
):
    endpoints = [
        {"name": "list_orders", "method": "GET", "path": "/orders"},
        {"name": "create_order", "method": "POST", "path": "/orders", "write": True},
    ]
    app = Legacy2McpApp(_config(tmp_path, None, endpoints=endpoints, allow_writes=True))
    original = app.audit.log_call_start

    def start_then_stop(name, arguments, identity="unknown"):
        result = original(name, arguments, identity=identity)
        app.actions.trigger_signal_stop()
        return result

    monkeypatch.setattr(app.audit, "log_call_start", start_then_stop)
    try:
        with pytest.raises(ValueError, match="Emergency stop is active"):
            await _call(app, "home_create_order", {})
        denied = [
            line
            for line in _lines(tmp_path)
            if line["event"] == "tool_call_denied" and line.get("reason") == "emergency_stop"
        ]
        assert denied
    finally:
        app.close()


def test_nul_stop_file_is_rejected_and_malformed_path_is_an_active_stop(tmp_path):
    with pytest.raises(ValidationError, match="NUL"):
        ActionsConfig(emergency_stop_file="bad\x00path")

    settings = ActionsConfig(emergency_stop_file=str(tmp_path / "stop"))
    settings.emergency_stop_file = "bad\x00path"  # bypasses the validator
    audit = AuditLogger(path=str(tmp_path / "audit.log"), enabled=True)
    guard = ActionGuard(settings, audit)
    assert guard.is_emergency_stopped() is True
