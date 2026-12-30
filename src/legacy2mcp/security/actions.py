"""Physical-world safety guard for device write actions (issue #589)."""

from __future__ import annotations

import asyncio
import secrets
import signal
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from legacy2mcp.security.audit import AuditLogger

RiskLevel = Literal["low", "high", "critical"]
CONFIRMATION_TOOL_NAME = "confirm_action"


class ActionRefusalError(ValueError):
    def __init__(self, reason: str, *, risk: str, device_id: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.risk = risk
        self.device_id = device_id


@dataclass(frozen=True)
class PreconditionSpec:
    tool: str
    field: str
    equals: Any


@dataclass(frozen=True)
class ActionRule:
    risk: RiskLevel
    confirmation_ttl_seconds: int = 60
    rate_limit: int | None = None
    rate_limit_window_seconds: int = 3600
    cooldown_seconds: float = 0.0
    allowed_hours: str | None = None
    device_arg: str = "device_id"
    precondition: PreconditionSpec | None = None
    summary_template: str | None = None


@dataclass
class PendingConfirmation:
    token: str
    tool_name: str
    arguments: dict[str, Any]
    risk: RiskLevel
    identity: str
    device_id: str | None
    summary: str
    expires_at: float


def _in_allowed_hours(window: str, now: datetime) -> bool:
    start_s, end_s = window.split("-", 1)
    start = int(start_s[:2]) * 60 + int(start_s[3:])
    end = int(end_s[:2]) * 60 + int(end_s[3:])
    cur = now.hour * 60 + now.minute
    return start <= cur < end if start <= end else (cur >= start or cur < end)


def _read_path(payload: Any, path: str) -> tuple[bool, Any]:
    cur = payload
    for part in path.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _summary(tool: str, args: dict[str, Any], risk: RiskLevel, template: str | None = None) -> str:
    if template:
        try:
            return template.format(**args)
        except (KeyError, ValueError):
            pass
    if not args:
        return f"Execute {risk}-risk action '{tool}'."
    joined = ", ".join(f"{k}={v!r}" for k, v in sorted(args.items()))
    return f"Execute {risk}-risk action '{tool}' with {joined}."


class ActionSafetyGuard:
    def __init__(
        self,
        audit: AuditLogger,
        *,
        dry_run: bool = False,
        emergency_stop: bool = False,
        emergency_stop_file: str | None = None,
        timezone_name: str = "UTC",
        clock: Callable[[], float] | None = None,
        now_fn: Callable[[ZoneInfo], datetime] | None = None,
    ):
        self.audit = audit
        self.dry_run = dry_run
        self.emergency_stop = emergency_stop
        self.emergency_stop_file = Path(emergency_stop_file) if emergency_stop_file else None
        self.tz = ZoneInfo(timezone_name)
        self._clock = clock or time.monotonic
        self._now_fn = now_fn or (lambda tz: datetime.now(tz))
        self._signal_stopped = False
        self._lock = threading.Lock()
        self._rules: dict[str, ActionRule] = {}
        self._pending: dict[str, PendingConfirmation] = {}
        self._history: dict[tuple[str, str], deque[float]] = {}
        self._last_executed: dict[tuple[str, str], float] = {}

    def register_rule(self, tool_name: str, rule: ActionRule) -> None:
        self._rules[tool_name] = rule

    def get_rule(self, tool_name: str) -> ActionRule | None:
        return self._rules.get(tool_name)

    def has_rules(self) -> bool:
        return bool(self._rules)

    def trigger_emergency_stop(self) -> None:
        self._signal_stopped = True

    def clear_emergency_stop(self) -> None:
        self._signal_stopped = False

    def install_signal_handler(self, sig: int | None = None) -> int:
        target = getattr(signal, "SIGUSR1", getattr(signal, "SIGBREAK", signal.SIGTERM)) if sig is None else sig
        signal.signal(target, lambda _s, _f: self.trigger_emergency_stop())
        return target

    def is_emergency_stopped(self) -> tuple[bool, str | None]:
        if self.emergency_stop:
            return True, "Emergency stop is enabled in config."
        if self._signal_stopped:
            return True, "Emergency stop triggered via signal."
        if self.emergency_stop_file and self.emergency_stop_file.exists():
            return True, f"Emergency stop file exists: '{self.emergency_stop_file}'."
        return False, None

    def _refuse(
        self, tool: str, risk: str, reason: str, *, identity: str, device_id: str | None = None
    ) -> ActionRefusalError:
        self.audit.log_action_event(
            "refused", tool, risk, identity=identity, device_id=device_id, reason=reason
        )
        return ActionRefusalError(reason, risk=risk, device_id=device_id)

    def _check_gates(
        self, tool: str, args: dict[str, Any], rule: ActionRule, identity: str
    ) -> str | None:
        raw_id = args.get(rule.device_arg)
        device_id = None if raw_id is None else str(raw_id)

        stopped, stop_reason = self.is_emergency_stopped()
        if stopped:
            raise self._refuse(
                tool, rule.risk, stop_reason or "Emergency stop active.",
                identity=identity, device_id=device_id,
            )

        if rule.allowed_hours and not _in_allowed_hours(rule.allowed_hours, self._now_fn(self.tz)):
            raise self._refuse(
                tool, rule.risk, f"Action '{tool}' only allowed during {rule.allowed_hours}.",
                identity=identity, device_id=device_id,
            )

        now = self._clock()
        key = (tool, device_id or "_default")
        with self._lock:
            if rule.cooldown_seconds > 0 and key in self._last_executed:
                elapsed = now - self._last_executed[key]
                if elapsed < rule.cooldown_seconds:
                    wait = round(rule.cooldown_seconds - elapsed, 2)
                    raise self._refuse(
                        tool, rule.risk, f"Cooldown active for '{tool}' ({wait}s left).",
                        identity=identity, device_id=device_id,
                    )
            if rule.rate_limit is not None:
                hist = self._history.setdefault(key, deque())
                cutoff = now - rule.rate_limit_window_seconds
                while hist and hist[0] <= cutoff:
                    hist.popleft()
                if len(hist) >= rule.rate_limit:
                    raise self._refuse(
                        tool, rule.risk,
                        f"Rate limit exceeded for '{tool}' ({rule.rate_limit}/{rule.rate_limit_window_seconds}s).",
                        identity=identity, device_id=device_id,
                    )
        return device_id

    def prepare(
        self, tool: str, args: dict[str, Any], rule: ActionRule, *, identity: str = "unknown"
    ) -> dict[str, Any]:
        raw_id = args.get(rule.device_arg)
        device_id = None if raw_id is None else str(raw_id)
        summary = _summary(tool, args, rule.risk, rule.summary_template)
        token = secrets.token_urlsafe(24)
        pending = PendingConfirmation(
            token=token, tool_name=tool, arguments=dict(args), risk=rule.risk,
            identity=identity, device_id=device_id, summary=summary,
            expires_at=self._clock() + rule.confirmation_ttl_seconds,
        )
        with self._lock:
            self._pending[token] = pending
        self.audit.log_action_event(
            "prepare", tool, rule.risk, identity=identity, device_id=device_id,
            extra={"expires_in_seconds": rule.confirmation_ttl_seconds, "summary": summary},
        )
        return {
            "status": "confirmation_required",
            "token": token,
            "expires_in_seconds": rule.confirmation_ttl_seconds,
            "risk": rule.risk,
            "summary": summary,
            "confirm_with": CONFIRMATION_TOOL_NAME,
        }

    def confirm(self, token: str, *, identity: str = "unknown") -> PendingConfirmation:
        now = self._clock()
        with self._lock:
            pending = self._pending.get(token)
            if pending is None:
                raise self._refuse(
                    CONFIRMATION_TOOL_NAME, "high",
                    "Invalid or already used confirmation token.", identity=identity,
                )
            if pending.identity != identity:
                raise self._refuse(
                    pending.tool_name, pending.risk,
                    "Confirmation token belongs to a different caller.",
                    identity=identity, device_id=pending.device_id,
                )
            del self._pending[token]
            if now > pending.expires_at:
                raise self._refuse(
                    pending.tool_name, pending.risk,
                    "Confirmation token expired.",
                    identity=identity, device_id=pending.device_id,
                )
        self.audit.log_action_event(
            "confirm", pending.tool_name, pending.risk,
            identity=identity, device_id=pending.device_id,
        )
        return pending

    async def execute_guarded(
        self,
        tool: str,
        args: dict[str, Any],
        invoke_fn: Callable[[str, dict[str, Any]], Awaitable[Any]],
        *,
        identity: str = "unknown",
        confirmed: bool = False,
        read_fn: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
        elicit_fn: Callable[[str, RiskLevel], Awaitable[bool]] | None = None,
    ) -> Any:
        rule = self._rules.get(tool)
        if rule is None:
            return await invoke_fn(tool, args)

        device_id = self._check_gates(tool, args, rule, identity)

        if rule.precondition is not None:
            if read_fn is None:
                raise self._refuse(
                    tool, rule.risk, "Precondition reader unavailable.",
                    identity=identity, device_id=device_id,
                )
            read_args = {rule.device_arg: device_id} if device_id is not None else {}
            try:
                state = await read_fn(rule.precondition.tool, read_args)
            except Exception as exc:
                raise self._refuse(
                    tool, rule.risk, f"Precondition check failed: {exc}",
                    identity=identity, device_id=device_id,
                ) from exc
            found, actual = _read_path(state, rule.precondition.field)
            if not found or actual != rule.precondition.equals:
                raise self._refuse(
                    tool, rule.risk,
                    f"Precondition not met: {rule.precondition.field}={actual!r} (expected {rule.precondition.equals!r}).",
                    identity=identity, device_id=device_id,
                )

        if rule.risk in ("high", "critical") and not confirmed:
            if elicit_fn is not None:
                if not await elicit_fn(_summary(tool, args, rule.risk, rule.summary_template), rule.risk):
                    raise self._refuse(
                        tool, rule.risk, "Action declined via elicitation.",
                        identity=identity, device_id=device_id,
                    )
                self.audit.log_action_event(
                    "confirm", tool, rule.risk, identity=identity, device_id=device_id,
                    extra={"method": "elicitation"},
                )
            else:
                return self.prepare(tool, args, rule, identity=identity)

        if self.dry_run:
            self.audit.log_action_event(
                "dry_run", tool, rule.risk, identity=identity, device_id=device_id,
                extra={"arguments": args},
            )
            return {"status": "dry_run", "tool": tool, "risk": rule.risk, "arguments": args}

        try:
            result = await invoke_fn(tool, args)
        except (TimeoutError, asyncio.TimeoutError):
            reason = "Action timed out after dispatch; outcome unknown. Check state with a read tool instead of retrying."
            self.audit.log_action_event(
                "unknown", tool, rule.risk, identity=identity, device_id=device_id, reason=reason
            )
            return {"status": "unknown", "tool": tool, "risk": rule.risk, "reason": reason}
        except Exception as exc:
            self.audit.log_action_event(
                "error", tool, rule.risk, identity=identity, device_id=device_id, reason=str(exc)
            )
            raise

        now = self._clock()
        key = (tool, device_id or "_default")
        with self._lock:
            self._history.setdefault(key, deque()).append(now)
            self._last_executed[key] = now
        self.audit.log_action_event(
            "executed", tool, rule.risk, identity=identity, device_id=device_id
        )
        return result
