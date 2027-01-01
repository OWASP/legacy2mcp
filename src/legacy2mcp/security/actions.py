"""
Physical-world action safety layer (#589).

This is a protocol-level guard for adapters that act on the physical world: a
door lock, a thermostat, a garage door, a vehicle. It is deliberately small:

* Every mutating tool of a device adapter must declare an `ActionSpec` (risk
  and the argument that names the device) and be allowlisted in config under
  `adapters[].actions`. Anything undeclared is not registered.
* Config may keep or raise an action's declared risk, never lower it.
  `critical` is kept in the classification enum but is not registered at all in
  v1.
* `high` actions need a human confirmation: MCP elicitation by default, or the
  two-call `confirm_action(token)` flow only when the operator opts in per
  action with `confirmation: tool_call`.
* An emergency stop (config switch, sentinel file, or process signal) disables
  every write action without a restart, keeps read tools usable, and ends all
  pending confirmations.
* A timeout or lost connection after sending is reported as `unknown`, is
  never retried automatically, and consumes the action's single-use token.
* Every prepare, confirm, refusal, dry run, dispatch and outcome is written to
  the audit log with the risk level, device, method and a token fingerprint
  (never the token itself).

This is NOT a functional-safety system and it cannot recall an action already
sent to a device. It does not replace a device's own interlocks or limits, and
it cannot protect against a compromised adapter, config or process. See
`docs/security.md` and `docs/configuration.md`.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import secrets
import signal
import string
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from legacy2mcp.adapters.base import BaseAdapter, ToolDefinition
    from legacy2mcp.config import ActionPolicyConfig, ActionsConfig, AdapterConfig
    from legacy2mcp.security.audit import AuditLogger

logger = logging.getLogger("legacy2mcp.actions")

CONFIRM_ACTION_TOOL = "confirm_action"
TOKEN_BYTES = 32  # 256 bits from secrets, well above the 128-bit minimum
SUMMARY_MAX_LENGTH = 1000
CLOSED_TOKEN_RETENTION_SECONDS = 3600.0
MAX_USED_TOKENS = 4096


class RiskLevel(str, Enum):
    """Classification of a tool's effect. Ordered read < low < high < critical."""

    READ = "read"
    LOW = "low"
    HIGH = "high"
    CRITICAL = "critical"


_RISK_ORDER = {
    RiskLevel.READ: 0,
    RiskLevel.LOW: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}


def risk_rank(risk: RiskLevel) -> int:
    return _RISK_ORDER[risk]


@dataclass(frozen=True)
class ActionSpec:
    """What a device adapter declares about one mutating tool.

    The adapter owns this classification (only it knows what a command really
    does); config owns whether the tool may be exposed and may only keep or
    raise the risk, never lower it.
    """

    risk: RiskLevel
    device_arg: str
    summary_template: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.risk, RiskLevel):
            try:
                object.__setattr__(self, "risk", RiskLevel(self.risk))
            except ValueError as exc:
                raise ValueError(
                    f"ActionSpec.risk must be one of low, high, critical; got {self.risk!r}"
                ) from exc
        if self.risk is RiskLevel.READ:
            raise ValueError("ActionSpec.risk must be low, high or critical, not read")
        if not isinstance(self.device_arg, str) or not self.device_arg.strip():
            raise ValueError("ActionSpec.device_arg must be a non-empty argument name")
        if self.summary_template is not None and not isinstance(self.summary_template, str):
            raise ValueError("ActionSpec.summary_template must be a string or None")


class ActionRefused(Exception):
    """An action was refused before it was sent to the device."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


def is_mutating_tool(tool_def: ToolDefinition) -> bool:
    """Whether a tool can change something (and so needs the action layer on a
    device adapter). Uses the same metadata convention as the rest of the
    codebase: `write` or a `side_effect` other than `read`, or a declared
    ActionSpec."""
    if tool_def.action is not None:
        return True
    metadata = tool_def.metadata or {}
    if metadata.get("write"):
        return True
    side_effect = metadata.get("side_effect")
    return side_effect is not None and side_effect != "read"


def tool_short_name(adapter_id: str, tool_name: str) -> str:
    """The tool name without its `<adapter_id>_` prefix, the form config uses."""
    prefix = f"{adapter_id}_"
    return tool_name[len(prefix) :] if tool_name.startswith(prefix) else tool_name


def token_fingerprint(token: str) -> str:
    """A short, non-reversible fingerprint safe to put in the audit log."""
    return hashlib.sha256(token.encode("utf-8", errors="replace")).hexdigest()[:16]


def _canonical_arguments(arguments: Mapping[str, Any]) -> str:
    return json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class RegisteredAction:
    tool_name: str
    adapter_id: str
    short_name: str
    spec: ActionSpec
    risk: RiskLevel
    confirmation: str  # "elicitation" | "tool_call"
    ttl_seconds: float
    device_arg: str
    input_schema: dict[str, Any]
    loggable_arguments: Any  # list[str] | None


@dataclass(frozen=True)
class _PendingAction:
    tool_name: str
    arguments: dict[str, Any]
    canonical_arguments: str
    identity: str
    role: str | None
    device: str
    risk: RiskLevel
    expires_at: float
    fingerprint: str
    method: str = "tool_call"


@dataclass(frozen=True)
class _ClosedToken:
    reason: str  # "used" | "expired" | "cancelled"
    prune_at: float
    # The action the token belonged to, so a refusal for a known closed token
    # keeps the tool, risk and device in the audit log.
    tool_name: str | None = None
    risk: str | None = None
    device: str | None = None


def _elicitation_supported(ctx: Any) -> bool:
    """Whether this request's client supports form-mode elicitation."""
    session = getattr(ctx, "session", None)
    if session is None:
        return False
    try:
        if not getattr(session, "can_send_request", True):
            return False
        capabilities = getattr(session, "client_capabilities", None)
        elicitation = getattr(capabilities, "elicitation", None) if capabilities is not None else None
        return elicitation is not None and getattr(elicitation, "form", None) is not None
    except Exception:  # defensive: treat an unknown capability state as unsupported
        return False


class ActionGuard:
    """Server-owned guard for physical-world actions (#589)."""

    def __init__(
        self,
        settings: ActionsConfig,
        audit: AuditLogger,
        *,
        clock: Callable[[], float] | None = None,
    ):
        self.settings = settings
        self.audit = audit
        self._clock = clock or time.time
        self._registered: dict[str, RegisteredAction] = {}
        self._pending: dict[str, _PendingAction] = {}
        self._closed_tokens: dict[str, _ClosedToken] = {}
        self._read_tools: dict[str, list[str]] = {}
        self._lock = threading.RLock()
        self._signal_stopped = False
        self._signal_handlers_installed = False
        # Incremented every time an active emergency stop is observed, so a
        # pending elicitation that was answered after a stop (even if the stop
        # was later cleared, e.g. the sentinel file removed) is refused.
        self._stop_generation = 0

    # -- registration --------------------------------------------------------

    def register_adapter(
        self,
        adapter_config: AdapterConfig,
        adapter: BaseAdapter,
        tool_defs: list[ToolDefinition],
    ) -> list[ToolDefinition]:
        """Apply the fail-closed action rules to one adapter's discovered tools.

        Returns the tools that may be registered. Adapters that do not declare
        an action surface and have no ActionSpec tools pass through unchanged,
        keeping the pre-#589 write gates.
        """
        policies = adapter_config.actions or {}
        has_action = any(tool.action is not None for tool in tool_defs)
        action_surface = bool(getattr(adapter, "action_surface", False)) or has_action

        if not action_surface:
            if policies:
                self._validate_policy_keys(adapter_config, tool_defs, policies)
            return tool_defs

        if not self.audit.enabled:
            raise ValueError(
                f"Adapter '{adapter_config.id}' declares a physical action surface, but "
                "security.audit.enabled is false. An unaudited physical action must not run."
            )

        self._validate_policy_keys(adapter_config, tool_defs, policies)

        kept: list[ToolDefinition] = []
        for tool in tool_defs:
            short = tool_short_name(adapter_config.id, tool.name)
            mutating = is_mutating_tool(tool)
            if tool.action is None:
                if mutating:
                    logger.warning(
                        "Adapter '%s': hiding write tool '%s' -- it has no ActionSpec declaration "
                        "(fail-closed).",
                        adapter_config.id,
                        tool.name,
                    )
                    continue
                kept.append(tool)  # a read tool, untouched
                continue

            if not isinstance(tool.action, ActionSpec):
                logger.warning(
                    "Adapter '%s': hiding tool '%s' -- its action declaration is not an ActionSpec.",
                    adapter_config.id,
                    tool.name,
                )
                continue

            policy = policies.get(short)
            if policy is None:
                logger.warning(
                    "Adapter '%s': hiding action tool '%s' -- it is not allowlisted under "
                    "adapters[].actions.",
                    adapter_config.id,
                    tool.name,
                )
                continue

            declared = tool.action
            properties = (tool.input_schema or {}).get("properties", {})
            device_arg = declared.device_arg
            if policy.device_arg is not None and policy.device_arg != device_arg:
                raise ValueError(
                    f"Adapter '{adapter_config.id}': actions.{short}.device_arg "
                    f"('{policy.device_arg}') does not match the adapter's declared "
                    f"ActionSpec.device_arg ('{device_arg}'). The adapter owns classification; "
                    "remove device_arg from the config or make it match."
                )
            if device_arg not in properties:
                logger.warning(
                    "Adapter '%s': hiding action tool '%s' -- its declared device_arg '%s' "
                    "is not an argument in its input schema.",
                    adapter_config.id,
                    tool.name,
                    device_arg,
                )
                continue

            risk = declared.risk
            if policy.risk is not None:
                if risk_rank(policy.risk) < risk_rank(risk):
                    raise ValueError(
                        f"Adapter '{adapter_config.id}': actions.{short}.risk "
                        f"('{policy.risk.value}') would lower the adapter's declared risk "
                        f"('{risk.value}'). Config may keep or raise an action's risk, never "
                        "lower it."
                    )
                if risk_rank(policy.risk) > risk_rank(risk):
                    risk = policy.risk

            if risk is RiskLevel.CRITICAL:
                logger.warning(
                    "Adapter '%s': not registering action tool '%s' -- risk is 'critical', "
                    "which is not exposed in v1.",
                    adapter_config.id,
                    tool.name,
                )
                continue

            ttl = policy.confirmation_ttl_seconds or self.settings.default_confirmation_ttl_seconds
            registered = RegisteredAction(
                tool_name=tool.name,
                adapter_id=adapter_config.id,
                short_name=short,
                spec=declared,
                risk=risk,
                confirmation=policy.confirmation,
                ttl_seconds=float(ttl),
                device_arg=device_arg,
                input_schema=tool.input_schema or {},
                loggable_arguments=(tool.metadata or {}).get("audit_log_arguments"),
            )
            self._registered[tool.name] = registered
            kept.append(tool)

        return kept

    def _validate_policy_keys(
        self,
        adapter_config: AdapterConfig,
        tool_defs: list[ToolDefinition],
        policies: Mapping[str, ActionPolicyConfig],
    ) -> None:
        by_short = {tool_short_name(adapter_config.id, t.name): t for t in tool_defs}
        for key in policies:
            if not key or not key.strip():
                raise ValueError(
                    f"Adapter '{adapter_config.id}': an adapters[].actions key must not be empty."
                )
            tool = by_short.get(key)
            if tool is None:
                raise ValueError(
                    f"Adapter '{adapter_config.id}': actions.{key} matches none of its "
                    "discovered tools."
                )
            if tool.action is None:
                raise ValueError(
                    f"Adapter '{adapter_config.id}': actions.{key} refers to a tool that has "
                    "no ActionSpec declaration; only declared actions can be allowlisted."
                )

    def note_served_tools(self, adapter_id: str, tool_defs: list[ToolDefinition]) -> None:
        """Remember the read-only tools served for an adapter, so an `unknown`
        outcome can point the caller at a read tool that checks the device."""
        self._read_tools[adapter_id] = sorted(
            tool.name for tool in tool_defs if not is_mutating_tool(tool)
        )

    def is_action(self, tool_name: str) -> bool:
        return tool_name in self._registered

    def registered_action(self, tool_name: str) -> RegisteredAction | None:
        return self._registered.get(tool_name)

    def needs_confirm_tool(self) -> bool:
        return any(action.confirmation == "tool_call" for action in self._registered.values())

    # -- emergency stop ------------------------------------------------------

    def _signal_number(self) -> int | None:
        if os.name == "nt":
            return getattr(signal, "SIGBREAK", None)
        return getattr(signal, "SIGUSR1", None)

    def install_signal_handlers(self) -> None:
        """Install the emergency-stop signal handler for this process.

        The handler only latches a flag (signal-handler safe); the next guard
        check clears pending tokens and refuses actions until the process
        restarts. Clearing is deliberately not an MCP tool.
        """
        if self._signal_handlers_installed:
            return
        signum = self._signal_number()
        if signum is None:
            return
        try:
            signal.signal(signum, self._on_emergency_signal)
            self._signal_handlers_installed = True
        except (ValueError, OSError) as exc:
            logger.warning("Could not install the emergency-stop signal handler: %s", exc)

    def _on_emergency_signal(self, signum: int | None, frame: Any) -> None:
        self._signal_stopped = True

    def trigger_signal_stop(self) -> None:
        """Latch the emergency stop as if the process signal had arrived."""
        self._signal_stopped = True

    def _stop_active(self) -> bool:
        if self.settings.emergency_stop or self._signal_stopped:
            return True
        sentinel = self.settings.emergency_stop_file
        if not sentinel:
            return False
        try:
            # `Path.exists()` swallows ValueError (for example a NUL byte in the
            # path) and reports False; `stat()` lets us treat any failure other
            # than "the file is not there" as an active stop.
            Path(sentinel).stat()
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as exc:
            logger.warning(
                "Could not check the emergency-stop file '%s' (%s); treating it as present.",
                sentinel,
                exc,
            )
            return True
        return True

    def is_emergency_stopped(self) -> bool:
        stopped = self._stop_active()
        if stopped:
            with self._lock:
                self._stop_generation += 1
            self._end_pending_for_stop()
        return stopped

    def _stop_generation_now(self) -> int:
        with self._lock:
            return self._stop_generation

    def _stop_observed_since(self, generation: int | None) -> bool:
        """Whether a stop was observed after `generation` was captured. Used by
        pending confirmations so a transient stop (for example a sentinel file
        created and removed) still invalidates them."""
        if generation is None:
            return False
        return self._stop_generation_now() != generation

    def _end_pending_for_stop(self) -> None:
        now = self._clock()
        with self._lock:
            for pending in self._pending.values():
                self._remember_closed(pending.fingerprint, "cancelled", now, pending)
            self._pending.clear()

    # -- token bookkeeping ---------------------------------------------------

    def _remember_closed(
        self,
        fingerprint: str,
        reason: str,
        now: float,
        pending: _PendingAction | None = None,
    ) -> None:
        self._closed_tokens[fingerprint] = _ClosedToken(
            reason=reason,
            prune_at=now + CLOSED_TOKEN_RETENTION_SECONDS,
            tool_name=pending.tool_name if pending is not None else None,
            risk=pending.risk.value if pending is not None else None,
            device=pending.device if pending is not None else None,
        )
        if len(self._closed_tokens) > MAX_USED_TOKENS:
            # Keep the newest entries; the exact old reason stops mattering.
            ordered = sorted(self._closed_tokens.items(), key=lambda item: item[1].prune_at)
            for key, _ in ordered[: len(self._closed_tokens) - MAX_USED_TOKENS]:
                self._closed_tokens.pop(key, None)

    def _prune_locked(self, now: float) -> None:
        expired = [
            token
            for token, pending in self._pending.items()
            if now > pending.expires_at
        ]
        for token in expired:
            pending = self._pending.pop(token)
            self._remember_closed(pending.fingerprint, "expired", now, pending)
        for fingerprint, closed in list(self._closed_tokens.items()):
            if now > closed.prune_at:
                self._closed_tokens.pop(fingerprint, None)

    # -- audit helpers -------------------------------------------------------

    def _logged_arguments(
        self, action: RegisteredAction, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        from legacy2mcp.security.audit import redact_arguments

        loggable = action.loggable_arguments
        if loggable is None:
            return dict(arguments)
        return redact_arguments(dict(arguments), action.input_schema, loggable)

    def _audit_event(
        self,
        event: str,
        *,
        tool: str,
        risk: str,
        identity: str,
        device: str | None = None,
        method: str | None = None,
        fingerprint: str | None = None,
        reason: str | None = None,
        error: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        duration_ms: float | None = None,
    ) -> None:
        self.audit.log_action(
            event,
            tool=tool,
            risk=risk,
            identity=identity,
            device=device,
            method=method,
            token_fingerprint=fingerprint,
            reason=reason,
            error=error,
            arguments=arguments,
            duration_ms=duration_ms,
        )

    def _audit_pre(self, event: str, **fields: Any) -> None:
        """A pre-dispatch audit write. Failure refuses the action."""
        try:
            self._audit_event(event, **fields)
        except OSError as exc:
            logger.error("Could not write action audit event '%s': %s", event, exc)
            raise ActionRefused(
                "audit_failed",
                "Could not write the audit log; the action was not sent to the device.",
            ) from exc

    def _audit_post(self, event: str, **fields: Any) -> None:
        """A post-dispatch audit write. The outcome is already known; a failed
        write is logged locally rather than changing the reported result."""
        try:
            self._audit_event(event, **fields)
        except OSError as exc:
            logger.error("Could not write action audit event '%s': %s", event, exc)

    def _refuse(
        self,
        *,
        tool: str,
        risk: str,
        identity: str,
        reason: str,
        message: str,
        device: str | None = None,
        method: str | None = None,
        fingerprint: str | None = None,
        arguments: Mapping[str, Any] | None = None,
    ) -> ActionRefused:
        try:
            self._audit_event(
                "action_refusal",
                tool=tool,
                risk=risk,
                identity=identity,
                device=device,
                method=method,
                fingerprint=fingerprint,
                reason=reason,
                arguments=arguments,
            )
        except OSError as exc:
            logger.error("Could not write action refusal audit event: %s", exc)
        return ActionRefused(reason, message)

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _method_for(action: RegisteredAction) -> str:
        if action.risk is RiskLevel.LOW:
            return "direct"
        return action.confirmation

    def _device_hint(self, action: RegisteredAction, arguments: Mapping[str, Any]) -> str | None:
        value = arguments.get(action.device_arg)
        if value is None or isinstance(value, (bool, dict, list, tuple, set)):
            return None
        text = str(value).strip()
        return text or None

    def _require_device(self, action: RegisteredAction, arguments: Mapping[str, Any]) -> str:
        device = self._device_hint(action, arguments)
        if device is None:
            raise ValueError("missing device")  # handled by caller's refusal
        return device

    def _summary(self, action: RegisteredAction, arguments: Mapping[str, Any], device: str) -> str:
        template = action.spec.summary_template
        mapping: dict[str, str] = {}
        for key, value in arguments.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                mapping[key] = "" if value is None else str(value)
            else:
                mapping[key] = json.dumps(value, sort_keys=True, default=str)
        mapping["device"] = device

        summary: str | None = None
        if template:
            try:
                names = [
                    field_name
                    for _, field_name, _, _ in string.Formatter().parse(template)
                    if field_name is not None
                ]
                if all(name.split(".")[0].split("[")[0] in mapping for name in names):
                    summary = template.format_map(mapping)
            except (KeyError, IndexError, ValueError, AttributeError):
                summary = None
        if not summary:
            summary = (
                f"Run {action.short_name} on device '{device}' with arguments "
                f"{json.dumps(arguments, sort_keys=True, default=str)}"
            )
        if len(summary) > SUMMARY_MAX_LENGTH:
            summary = summary[: SUMMARY_MAX_LENGTH - 3] + "..."
        return summary

    @staticmethod
    def _is_unknown_outcome(exc: BaseException) -> bool:
        from legacy2mcp.adapters.base import AdapterError

        if isinstance(exc, AdapterError) and getattr(exc, "outcome_unknown", False):
            return True
        return isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError))

    def _outcome_envelope(
        self,
        action: RegisteredAction,
        risk: RiskLevel,
        device: str,
        result: Any,
    ) -> dict[str, Any]:
        return {
            "status": "completed",
            "tool": action.tool_name,
            "risk": risk.value,
            "device": device,
            "result": result,
        }

    # -- direct call ---------------------------------------------------------

    async def handle_call(
        self,
        adapter: BaseAdapter,
        tool_def: ToolDefinition,
        arguments: dict[str, Any],
        *,
        identity: str,
        role: str | None,
        ctx: Any = None,
        permitted: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Handle a direct call to a registered action tool.

        Arguments have already been validated against the tool's schema by the
        server. `permitted`, when given, filters the read tools suggested for
        an unknown outcome to the ones the current caller may use. Returns a
        JSON-serializable result or raises ActionRefused / the adapter's
        exception.
        """
        action = self._registered.get(tool_def.name)
        if action is None:
            raise ActionRefused("not_registered", f"Unknown tool: '{tool_def.name}'")

        method = self._method_for(action)
        device_hint = self._device_hint(action, arguments)
        logged_arguments = self._logged_arguments(action, arguments)

        if self.is_emergency_stopped():
            raise self._refuse(
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=device_hint,
                method=method,
                reason="emergency_stop",
                message=(
                    "Emergency stop is active: this action was refused and nothing was sent "
                    "to the device."
                ),
                arguments=logged_arguments,
            )

        if device_hint is None:
            raise self._refuse(
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                method=method,
                reason="missing_device",
                message=(
                    f"Action '{action.short_name}' requires a non-empty '{action.device_arg}' "
                    "argument identifying the device."
                ),
                arguments=logged_arguments,
            )

        summary = self._summary(action, arguments, device_hint)

        if self.settings.dry_run:
            self._audit_pre(
                "action_dry_run",
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=device_hint,
                method=method,
                arguments=logged_arguments,
            )
            return {
                "status": "dry_run",
                "tool": action.tool_name,
                "risk": action.risk.value,
                "device": device_hint,
                "summary": summary,
                "arguments": arguments,
                "message": "Dry run: the action was not sent to the device.",
            }

        if action.risk is RiskLevel.LOW:
            return await self._execute(
                action,
                adapter,
                arguments,
                device=device_hint,
                identity=identity,
                method="direct",
                permitted=permitted,
            )

        # high risk: confirmation is mandatory
        if action.confirmation == "tool_call":
            return self._prepare_token(
                action,
                arguments,
                device=device_hint,
                identity=identity,
                role=role,
                summary=summary,
                logged_arguments=logged_arguments,
            )

        # default: MCP elicitation, a human confirmation through the client
        self._audit_pre(
            "action_prepare",
            tool=action.tool_name,
            risk=action.risk.value,
            identity=identity,
            device=device_hint,
            method="elicitation",
            arguments=logged_arguments,
        )
        stop_generation = self._stop_generation_now()
        accepted, reason, error = await self._elicit(ctx, action, summary, device_hint)
        if not accepted:
            message = self._elicitation_refusal_message(reason)
            raise self._refuse(
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=device_hint,
                method="elicitation",
                reason=reason,
                message=message,
                arguments=logged_arguments,
            )
        # A stop observed while the human was being asked ends this pending
        # confirmation too, even if the stop has since been cleared.
        if self.is_emergency_stopped() or self._stop_generation_now() != stop_generation:
            raise self._refuse(
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=device_hint,
                method="elicitation",
                reason="emergency_stop",
                message=(
                    "Emergency stop was activated while the confirmation was pending: the "
                    "action was refused and nothing was sent to the device."
                ),
                arguments=logged_arguments,
            )
        self._audit_pre(
            "action_confirm",
            tool=action.tool_name,
            risk=action.risk.value,
            identity=identity,
            device=device_hint,
            method="elicitation",
        )
        return await self._execute(
            action,
            adapter,
            arguments,
            device=device_hint,
            identity=identity,
            method="elicitation",
            permitted=permitted,
            stop_generation=stop_generation,
        )

    def _prepare_token(
        self,
        action: RegisteredAction,
        arguments: dict[str, Any],
        *,
        device: str,
        identity: str,
        role: str | None,
        summary: str,
        logged_arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        token = secrets.token_urlsafe(TOKEN_BYTES)
        fingerprint = token_fingerprint(token)
        now = self._clock()
        expires_at = now + action.ttl_seconds
        stored_arguments = copy.deepcopy(arguments)
        pending = _PendingAction(
            tool_name=action.tool_name,
            arguments=stored_arguments,
            canonical_arguments=_canonical_arguments(stored_arguments),
            identity=identity,
            role=role,
            device=device,
            risk=action.risk,
            expires_at=expires_at,
            fingerprint=fingerprint,
        )
        # Pre-dispatch audit write: if it fails, no token is issued.
        self._audit_pre(
            "action_prepare",
            tool=action.tool_name,
            risk=action.risk.value,
            identity=identity,
            device=device,
            method="tool_call",
            fingerprint=fingerprint,
            arguments=logged_arguments,
        )
        with self._lock:
            self._prune_locked(now)
            self._pending[token] = pending
        return {
            "status": "confirmation_required",
            "confirmation_required": True,
            "tool": action.tool_name,
            "risk": action.risk.value,
            "device": device,
            "summary": summary,
            "confirmation_method": "tool_call",
            "token": token,
            "expires_at": expires_at,
            "expires_in_seconds": action.ttl_seconds,
            "message": (
                f"High-risk action prepared but not sent. A human must confirm it by calling "
                f"{CONFIRM_ACTION_TOOL}(token) within {int(action.ttl_seconds)} seconds."
            ),
        }

    # -- elicitation ---------------------------------------------------------

    async def _elicit(
        self,
        ctx: Any,
        action: RegisteredAction,
        summary: str,
        device: str,
    ) -> tuple[bool, str, str | None]:
        if not _elicitation_supported(ctx):
            return False, "elicitation_unsupported", None
        schema = {
            "type": "object",
            "properties": {
                "confirm": {
                    "type": "boolean",
                    "title": "Confirm this action",
                    "description": f"Yes, perform this action: {summary}",
                }
            },
            "required": ["confirm"],
            "additionalProperties": False,
        }
        message = (
            f"Confirm {action.risk.value}-risk action on device '{device}': {summary}\n\n"
            "Accept and tick 'confirm' to send it to the device now. Decline or cancel to "
            "send nothing."
        )
        try:
            result = await ctx.session.elicit_form(
                message, schema, related_request_id=getattr(ctx, "request_id", None)
            )
        except Exception as exc:  # client error, no back-channel, etc.
            logger.info("Elicitation for action '%s' failed: %s", action.tool_name, exc)
            return False, "elicitation_failed", str(exc)
        result_action = getattr(result, "action", None)
        if result_action == "decline":
            return False, "declined", None
        if result_action == "cancel":
            return False, "cancelled", None
        if result_action != "accept":
            return False, "elicitation_failed", f"unexpected elicitation result: {result_action!r}"
        content = getattr(result, "content", None) or {}
        if content.get("confirm") is not True:
            return False, "declined", None
        return True, "accepted", None

    @staticmethod
    def _elicitation_refusal_message(reason: str) -> str:
        if reason == "elicitation_unsupported":
            return (
                "This high-risk action needs human confirmation, but this client does not "
                "support MCP elicitation. Nothing was sent. The operator can enable the "
                "two-call confirmation method for this action (confirmation: tool_call)."
            )
        if reason == "declined":
            return "The human declined the confirmation. Nothing was sent to the device."
        if reason == "cancelled":
            return "The confirmation prompt was cancelled. Nothing was sent to the device."
        return "Confirmation could not be completed. Nothing was sent to the device."

    # -- confirm_action ------------------------------------------------------

    async def handle_confirm(
        self,
        token: str,
        *,
        identity: str,
        role: str | None,
        adapter_lookup: Callable[[str], tuple[BaseAdapter, ToolDefinition] | None],
        arguments: dict[str, Any] | None = None,
        permitted: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Complete a `high` action prepared with `confirmation: tool_call`.

        Tokens are single-use and bound to the tool, canonical arguments, caller
        identity/role, device and expiry. Confirmation atomically consumes the
        token and re-runs every gate before invoking the adapter once.
        `permitted`, when given, filters the read tools suggested for an unknown
        outcome to the ones the current caller may use.
        """
        fingerprint = token_fingerprint(token if isinstance(token, str) else str(token))
        now = self._clock()

        if self.is_emergency_stopped():
            with self._lock:
                pending = self._pending.get(token) if isinstance(token, str) else None
                closed = self._closed_tokens.get(fingerprint)
            if pending is not None:
                tool = pending.tool_name
                risk = pending.risk.value
                device = pending.device
            elif closed is not None and closed.tool_name is not None:
                tool = closed.tool_name
                risk = closed.risk or "unknown"
                device = closed.device
            else:
                tool = CONFIRM_ACTION_TOOL
                risk = "unknown"
                device = None
            raise self._refuse(
                tool=tool,
                risk=risk,
                identity=identity,
                device=device,
                method="tool_call",
                fingerprint=fingerprint,
                reason="emergency_stop",
                message=(
                    "Emergency stop is active: the confirmation was refused and nothing was "
                    "sent to the device."
                ),
            )

        stop_generation = self._stop_generation_now()
        pending: _PendingAction | None = None
        with self._lock:
            self._prune_locked(now)
            if isinstance(token, str):
                pending = self._pending.get(token)
            if pending is None:
                closed = self._closed_tokens.get(fingerprint)
                if closed is not None and closed.reason == "used":
                    reason = "token_replayed"
                    message = "This confirmation token has already been used."
                elif closed is not None and closed.reason == "expired":
                    reason = "token_expired"
                    message = "This confirmation token has expired."
                elif closed is not None and closed.reason == "cancelled":
                    reason = "token_cancelled"
                    message = "This confirmation token was cancelled by an emergency stop."
                else:
                    reason = "unknown_token"
                    message = "Unknown confirmation token."
                if closed is not None and closed.tool_name is not None:
                    tool = closed.tool_name
                    risk = closed.risk or "unknown"
                    device = closed.device
                else:
                    tool = CONFIRM_ACTION_TOOL
                    risk = "unknown"
                    device = None
                method = "tool_call"
            elif now > pending.expires_at:
                self._pending.pop(token, None)
                self._remember_closed(fingerprint, "expired", now, pending)
                raise self._refuse(
                    tool=pending.tool_name,
                    risk=pending.risk.value,
                    identity=identity,
                    device=pending.device,
                    method="tool_call",
                    fingerprint=fingerprint,
                    reason="token_expired",
                    message="This confirmation token has expired; prepare the action again.",
                )
            elif pending.identity != identity:
                raise self._refuse(
                    tool=pending.tool_name,
                    risk=pending.risk.value,
                    identity=identity,
                    device=pending.device,
                    method="tool_call",
                    fingerprint=fingerprint,
                    reason="identity_mismatch",
                    message=(
                        "This confirmation token belongs to a different caller; it can only be "
                        "confirmed by the same identity and role that prepared it."
                    ),
                )
            elif pending.role != role:
                raise self._refuse(
                    tool=pending.tool_name,
                    risk=pending.risk.value,
                    identity=identity,
                    device=pending.device,
                    method="tool_call",
                    fingerprint=fingerprint,
                    reason="role_mismatch",
                    message=(
                        "This confirmation token was prepared by a caller with a different "
                        "role; it can only be confirmed by the same identity and role."
                    ),
                )
            elif arguments is not None and _canonical_arguments(arguments) != pending.canonical_arguments:
                raise self._refuse(
                    tool=pending.tool_name,
                    risk=pending.risk.value,
                    identity=identity,
                    device=pending.device,
                    method="tool_call",
                    fingerprint=fingerprint,
                    reason="arguments_mismatch",
                    message=(
                        "The confirmation arguments do not match the arguments the action was "
                        "prepared with; the token is bound to the prepared arguments."
                    ),
                )
            else:
                # Atomically claim: a concurrent confirm sees no token and fails.
                pending = self._pending.pop(token)
                self._remember_closed(fingerprint, "used", now, pending)

        if pending is None:
            raise self._refuse(
                tool=tool,
                risk=risk,
                identity=identity,
                device=device,
                method=method,
                fingerprint=fingerprint,
                reason=reason,
                message=message,
            )

        action = self._registered.get(pending.tool_name)
        if action is None:
            raise self._refuse(
                tool=pending.tool_name,
                risk=pending.risk.value,
                identity=identity,
                device=pending.device,
                method="tool_call",
                fingerprint=fingerprint,
                reason="not_registered",
                message="That action tool is no longer registered.",
            )

        entry = adapter_lookup(pending.tool_name)
        if entry is None:
            raise self._refuse(
                tool=pending.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=pending.device,
                method="tool_call",
                fingerprint=fingerprint,
                reason="not_registered",
                message="That action tool is no longer registered.",
            )
        adapter, tool_def = entry

        # Gate re-check at confirm, after consuming the token.
        if self.is_emergency_stopped():
            raise self._refuse(
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=pending.device,
                method="tool_call",
                fingerprint=fingerprint,
                reason="emergency_stop",
                message=(
                    "Emergency stop is active: the confirmation was refused and nothing was "
                    "sent to the device."
                ),
            )

        self._audit_pre(
            "action_confirm",
            tool=action.tool_name,
            risk=action.risk.value,
            identity=identity,
            device=pending.device,
            method="tool_call",
            fingerprint=fingerprint,
        )
        return await self._execute(
            action,
            adapter,
            pending.arguments,
            device=pending.device,
            identity=identity,
            method="tool_call",
            fingerprint=fingerprint,
            permitted=permitted,
            stop_generation=stop_generation,
        )

    # -- execution -----------------------------------------------------------

    async def _execute(
        self,
        action: RegisteredAction,
        adapter: BaseAdapter,
        arguments: dict[str, Any],
        *,
        device: str,
        identity: str,
        method: str,
        fingerprint: str | None = None,
        permitted: Callable[[str], bool] | None = None,
        stop_generation: int | None = None,
    ) -> dict[str, Any]:
        logged_arguments = self._logged_arguments(action, arguments)

        if self._stop_observed_since(stop_generation) or self.is_emergency_stopped():
            raise self._refuse(
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=device,
                method=method,
                fingerprint=fingerprint,
                reason="emergency_stop",
                message=(
                    "Emergency stop is active: the action was refused and nothing was sent "
                    "to the device."
                ),
                arguments=logged_arguments,
            )

        # Pre-dispatch audit write failure refuses the action.
        self._audit_pre(
            "action_dispatch",
            tool=action.tool_name,
            risk=action.risk.value,
            identity=identity,
            device=device,
            method=method,
            fingerprint=fingerprint,
            arguments=logged_arguments,
        )

        # Checked once more immediately before the adapter call.
        if self._stop_observed_since(stop_generation) or self.is_emergency_stopped():
            raise self._refuse(
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=device,
                method=method,
                fingerprint=fingerprint,
                reason="emergency_stop",
                message=(
                    "Emergency stop is active: the action was refused and nothing was sent "
                    "to the device."
                ),
                arguments=logged_arguments,
            )

        started_at = self._clock()
        try:
            result = await adapter.invoke(action.tool_name, arguments)
        except asyncio.CancelledError:
            # The request was cancelled while waiting for the device. The
            # command may already have reached it, so record an unknown outcome
            # (the token has already been consumed) and re-raise cancellation.
            duration_ms = round((self._clock() - started_at) * 1000, 2)
            self._audit_post(
                "action_unknown",
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=device,
                method=method,
                fingerprint=fingerprint,
                error="Cancelled while waiting for the device; outcome is unknown.",
                duration_ms=duration_ms,
            )
            raise
        except Exception as exc:
            duration_ms = round((self._clock() - started_at) * 1000, 2)
            loggable = action.loggable_arguments
            from legacy2mcp.adapters.base import AdapterError

            if isinstance(exc, AdapterError):
                detail = exc.audit_message or str(exc)
            elif loggable is not None:
                detail = type(exc).__name__
            else:
                detail = str(exc)

            if self._is_unknown_outcome(exc):
                self._audit_post(
                    "action_unknown",
                    tool=action.tool_name,
                    risk=action.risk.value,
                    identity=identity,
                    device=device,
                    method=method,
                    fingerprint=fingerprint,
                    error=detail,
                    duration_ms=duration_ms,
                )
                read_tools = self._read_tools.get(action.adapter_id, [])
                if permitted is not None:
                    read_tools = [name for name in read_tools if permitted(name)]
                return {
                    "status": "unknown",
                    "tool": action.tool_name,
                    "risk": action.risk.value,
                    "device": device,
                    "error": str(exc),
                    "message": (
                        "The command may have reached the device, but its outcome is unknown. "
                        "It was not retried automatically. Check the device state with a "
                        "read-only tool before deciding what to do."
                    ),
                    "check_with": read_tools,
                }

            self._audit_post(
                "action_error",
                tool=action.tool_name,
                risk=action.risk.value,
                identity=identity,
                device=device,
                method=method,
                fingerprint=fingerprint,
                error=detail,
                duration_ms=duration_ms,
            )
            raise

        duration_ms = round((self._clock() - started_at) * 1000, 2)
        self._audit_post(
            "action_success",
            tool=action.tool_name,
            risk=action.risk.value,
            identity=identity,
            device=device,
            method=method,
            fingerprint=fingerprint,
            duration_ms=duration_ms,
        )
        return self._outcome_envelope(action, action.risk, device, result)
