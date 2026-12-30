"""Tests for physical-world action safety (#589) with a fake device adapter."""

from __future__ import annotations

import json
import os
import signal
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from legacy2mcp.adapters.base import BaseAdapter, ToolDefinition
from legacy2mcp.adapters.registry import ADAPTERS
from legacy2mcp.config import (
    ActionPreconditionConfig,
    ActionRuleConfig,
    ActionsSecurityConfig,
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
)
from legacy2mcp.security.actions import (
    CONFIRMATION_TOOL_NAME,
    ActionRefusalError,
    ActionRule,
    ActionSafetyGuard,
    PreconditionSpec,
)
from legacy2mcp.security.audit import AuditLogger
from legacy2mcp.server import Legacy2McpApp


class FakeDeviceAdapter(BaseAdapter):
    adapter_type = "rest"

    def __init__(self, adapter_id: str, settings: Any):
        super().__init__(adapter_id, settings)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.vehicle_gear = "park"
        self.timeout_tools: set[str] = set()

    def discover_tools(self) -> list[ToolDefinition]:
        def _tool(short: str, write: bool, props: dict[str, Any]) -> ToolDefinition:
            return ToolDefinition(
                name=f"{self.adapter_id}_{short}",
                description=short,
                input_schema={"type": "object", "properties": props, "required": ["device_id"]},
                metadata={"write": write},
            )

        return [
            _tool("get_status", False, {"device_id": {"type": "string"}}),
            _tool("set_light", True, {"device_id": {"type": "string"}, "on": {"type": "boolean"}}),
            _tool("unlock_door", True, {"device_id": {"type": "string"}}),
            _tool("factory_reset", True, {"device_id": {"type": "string"}}),
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((tool_name, dict(arguments)))
        short = tool_name[len(f"{self.adapter_id}_"):]
        if short in self.timeout_tools:
            raise TimeoutError("device timed out")
        if short == "get_status":
            return {"device_id": arguments["device_id"], "vehicle": {"gear": self.vehicle_gear}}
        return {"ok": True, "tool": short, "arguments": arguments}


def _audit_events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _make_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    dry_run: bool = False,
    emergency_stop: bool = False,
    emergency_stop_file: str | None = None,
) -> tuple[Legacy2McpApp, Path]:
    monkeypatch.setitem(ADAPTERS, "rest", FakeDeviceAdapter)
    audit_path = tmp_path / "audit.log"
    cfg = Legacy2McpConfig(
        adapters=[
            AdapterConfig(
                id="home",
                type="rest",
                config={"base_url": "http://localhost:9999"},
                actions={
                    "set_light": ActionRuleConfig(risk="low"),
                    "unlock_door": ActionRuleConfig(
                        risk="critical",
                        rate_limit=3,
                        rate_limit_window_seconds=3600,
                        cooldown_seconds=10.0,
                        precondition=ActionPreconditionConfig(
                            tool="get_status", field="vehicle.gear", equals="park"
                        ),
                        summary_template="Unlock door '{device_id}'",
                    ),
                },
            )
        ],
        security=SecurityConfig(
            audit=AuditConfig(path=str(audit_path), enabled=True),
            actions=ActionsSecurityConfig(
                dry_run=dry_run,
                emergency_stop=emergency_stop,
                emergency_stop_file=emergency_stop_file,
            ),
        ),
    )
    return Legacy2McpApp(cfg), audit_path


async def test_undeclared_write_tool_hidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, _ = _make_app(tmp_path, monkeypatch)
    assert "home_get_status" in app._tools
    assert "home_set_light" in app._tools
    assert "home_factory_reset" not in app._tools
    with pytest.raises(ValueError, match="Unknown tool"):
        await app._dispatch("home_factory_reset", {"device_id": "d1"})


async def test_low_risk_executes_and_audits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, audit_path = _make_app(tmp_path, monkeypatch)
    res = await app._dispatch("home_set_light", {"device_id": "lamp_1", "on": True})
    assert json.loads(res[0].text)["ok"] is True
    events = [r for r in _audit_events(audit_path) if r["event"].startswith("action_")]
    assert events[-1]["event"] == "action_executed"
    assert events[-1]["risk"] == "low"
    assert events[-1]["device_id"] == "lamp_1"


async def test_critical_prepare_confirm_and_single_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, audit_path = _make_app(tmp_path, monkeypatch)
    adapter: FakeDeviceAdapter = app._adapters["home"]  # type: ignore[assignment]

    prep = json.loads(
        (await app._dispatch("home_unlock_door", {"device_id": "front"}, identity="stdio:owner"))[0].text
    )
    assert prep["status"] == "confirmation_required"
    assert prep["risk"] == "critical"
    assert prep["summary"] == "Unlock door 'front'"
    assert [c[0] for c in adapter.calls] == ["home_get_status"]

    with pytest.raises(ActionRefusalError, match="different caller"):
        await app._dispatch(CONFIRMATION_TOOL_NAME, {"token": prep["token"]}, identity="stdio:guest")

    conf = json.loads(
        (await app._dispatch(CONFIRMATION_TOOL_NAME, {"token": prep["token"]}, identity="stdio:owner"))[0].text
    )
    assert conf["ok"] is True and conf["tool"] == "unlock_door"

    with pytest.raises(ActionRefusalError, match="Invalid or already used"):
        await app._dispatch(CONFIRMATION_TOOL_NAME, {"token": prep["token"]}, identity="stdio:owner")

    events = [r for r in _audit_events(audit_path) if r["event"].startswith("action_")]
    assert [e["event"] for e in events] == [
        "action_prepare", "action_refused", "action_confirm", "action_executed", "action_refused",
    ]


async def test_token_expiry_and_elicitation(tmp_path: Path):
    audit = AuditLogger(str(tmp_path / "audit.log"))
    now = [100.0]
    guard = ActionSafetyGuard(audit, clock=lambda: now[0])
    guard.register_rule("unlock", ActionRule(risk="critical", confirmation_ttl_seconds=30))
    guard.register_rule("thermostat", ActionRule(risk="high"))

    async def invoke(_n: str, _a: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    prep = await guard.execute_guarded("unlock", {"device_id": "d1"}, invoke, identity="u1")
    now[0] = 131.0
    with pytest.raises(ActionRefusalError, match="expired"):
        guard.confirm(prep["token"], identity="u1")

    async def decline(_s: str, _r: str) -> bool:
        return False

    async def approve(_s: str, _r: str) -> bool:
        return True

    with pytest.raises(ActionRefusalError, match="declined"):
        await guard.execute_guarded("thermostat", {"device_id": "t1"}, invoke, elicit_fn=decline)
    assert await guard.execute_guarded("thermostat", {"device_id": "t1"}, invoke, elicit_fn=approve) == {"ok": True}


async def test_rate_limit_and_cooldown_per_device(tmp_path: Path):
    audit = AuditLogger(str(tmp_path / "audit.log"))
    now = [1000.0]
    guard = ActionSafetyGuard(audit, clock=lambda: now[0])
    guard.register_rule(
        "unlock", ActionRule(risk="low", rate_limit=2, rate_limit_window_seconds=3600, cooldown_seconds=15.0)
    )

    async def invoke(_n: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, **args}

    await guard.execute_guarded("unlock", {"device_id": "door_a"}, invoke)
    await guard.execute_guarded("unlock", {"device_id": "door_b"}, invoke)

    with pytest.raises(ActionRefusalError, match="Cooldown active"):
        await guard.execute_guarded("unlock", {"device_id": "door_a"}, invoke)

    now[0] += 20.0
    await guard.execute_guarded("unlock", {"device_id": "door_a"}, invoke)

    now[0] += 20.0
    with pytest.raises(ActionRefusalError, match="Rate limit exceeded"):
        await guard.execute_guarded("unlock", {"device_id": "door_a"}, invoke)

    now[0] += 3600.0
    assert (await guard.execute_guarded("unlock", {"device_id": "door_a"}, invoke))["ok"] is True


async def test_allowed_hours_and_precondition(tmp_path: Path):
    audit = AuditLogger(str(tmp_path / "audit.log"))
    cur_dt = [datetime(2026, 12, 31, 2, 0, tzinfo=ZoneInfo("UTC"))]
    guard = ActionSafetyGuard(audit, now_fn=lambda _tz: cur_dt[0])
    guard.register_rule(
        "garage",
        ActionRule(
            risk="low",
            allowed_hours="07:00-22:00",
            precondition=PreconditionSpec(tool="car_status", field="gear", equals="park"),
        ),
    )

    async def invoke(_n: str, _a: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    gear = ["drive"]

    async def read_fn(_t: str, _a: dict[str, Any]) -> dict[str, Any]:
        return {"gear": gear[0]}

    with pytest.raises(ActionRefusalError, match="07:00-22:00"):
        await guard.execute_guarded("garage", {"device_id": "car1"}, invoke, read_fn=read_fn)

    cur_dt[0] = datetime(2026, 12, 31, 10, 0, tzinfo=ZoneInfo("UTC"))
    with pytest.raises(ActionRefusalError, match="Precondition not met"):
        await guard.execute_guarded("garage", {"device_id": "car1"}, invoke, read_fn=read_fn)

    gear[0] = "park"
    assert await guard.execute_guarded("garage", {"device_id": "car1"}, invoke, read_fn=read_fn) == {"ok": True}


async def test_dry_run_and_timeout_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, audit_path = _make_app(tmp_path, monkeypatch, dry_run=True)
    adapter: FakeDeviceAdapter = app._adapters["home"]  # type: ignore[assignment]
    res = json.loads((await app._dispatch("home_set_light", {"device_id": "k1", "on": False}))[0].text)
    assert res["status"] == "dry_run" and adapter.calls == []

    app2, audit2 = _make_app(tmp_path / "t2", monkeypatch)
    adapter2: FakeDeviceAdapter = app2._adapters["home"]  # type: ignore[assignment]
    adapter2.timeout_tools.add("set_light")
    res2 = json.loads((await app2._dispatch("home_set_light", {"device_id": "p1", "on": True}))[0].text)
    assert res2["status"] == "unknown" and len(adapter2.calls) == 1
    assert any(r["event"] == "action_unknown" for r in _audit_events(audit2))
    assert any(r["event"] == "action_dry_run" for r in _audit_events(audit_path))


async def test_emergency_stop_file_and_signal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    stop_file = tmp_path / "EMERGENCY_STOP"
    app, audit_path = _make_app(tmp_path, monkeypatch, emergency_stop_file=str(stop_file))
    assert json.loads((await app._dispatch("home_set_light", {"device_id": "h1", "on": True}))[0].text)["ok"]

    stop_file.write_text("stop", encoding="utf-8")
    with pytest.raises(ActionRefusalError, match="Emergency stop file exists"):
        await app._dispatch("home_set_light", {"device_id": "h1", "on": False})

    stop_file.unlink()
    sig = app.action_guard.install_signal_handler()
    if hasattr(signal, "SIGUSR1"):
        os.kill(os.getpid(), sig)
    else:
        app.action_guard.trigger_emergency_stop()
    with pytest.raises(ActionRefusalError, match="signal|Emergency stop"):
        await app._dispatch("home_set_light", {"device_id": "h1", "on": False})

    refused = [r for r in _audit_events(audit_path) if r["event"] == "action_refused"]
    assert len(refused) == 2 and all(r["reason"] for r in refused)
