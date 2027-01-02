"""
Audit logging.

v0.1 keeps this intentionally simple: one JSON line per tool call,
appended to a local file. That's enough to answer "who called what,
when, with what arguments, and did it succeed" during an incident --
which is the actual question audit logs get used to answer in
practice. OpenTelemetry export and pluggable sinks (stdout, OTLP) are
straightforward additions later (see docs/roadmap.md) but add
dependencies and configuration surface this MVP doesn't need yet.

`identity` is the caller's role, prefixed with its transport:
`stdio:<authorization.stdio_role>`, or `http:<role>` for the role whose
bearer token the HTTP request carried (see http_auth.py). It is "unknown"
when no role applies, which is every call when no `authorization` block
is configured.

A call refused with "Unknown tool" never starts, so it gets a single
`tool_call_denied` line with the reason and without the arguments.

A tool that handles sensitive values has its arguments passed through
`redact_arguments` first. The HL7 adapter uses this for patient identifiers
and whole messages.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

import jsonschema

REDACTED = "[redacted]"
UNDECLARED = "[undeclared]"
MAX_DENIED_NAME = 200
AUDIT_WRITE_ERROR = "Audit log write failed."
CALL_RAN_AUDIT_ERROR = "The call ran but couldn't be audit-logged; don't retry it."


class AuditWriteError(OSError):
    """An audit record could not be appended."""

    def __init__(self, message: str = AUDIT_WRITE_ERROR) -> None:
        super().__init__(message)


def replace_non_finite_floats(value: Any, *, as_strings: bool) -> Any:
    """Return a copy of ``value`` with non-finite floats made JSON-safe.

    When ``as_strings`` is True, ``NaN``, ``Infinity`` and ``-Infinity`` become
    their string names so audit evidence is preserved; otherwise they become
    ``None`` (JSON ``null``). Non-finite dict keys always become strings since
    JSON object keys must be strings, and are suffixed if that name collides
    with an existing string key or another non-finite key.
    """
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if as_strings:
            if math.isnan(value):
                return "NaN"
            return "-Infinity" if value < 0 else "Infinity"
        return None
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        # Reserve non-renamed keys first so a non-finite float key never
        # silently overwrites a pre-existing string key in either order.
        taken = {k for k in value if not (isinstance(k, float) and not math.isfinite(k))}
        for k, v in value.items():
            safe_v = replace_non_finite_floats(v, as_strings=as_strings)
            if isinstance(k, float) and not math.isfinite(k):
                safe_k = replace_non_finite_floats(k, as_strings=True)
                if safe_k in taken:
                    candidate = f"{safe_k} (float)"
                    suffix = 2
                    while candidate in taken:
                        candidate = f"{safe_k} (float {suffix})"
                        suffix += 1
                    safe_k = candidate
                taken.add(safe_k)
            else:
                safe_k = k
            result[safe_k] = safe_v
        return result
    if isinstance(value, list):
        return [replace_non_finite_floats(item, as_strings=as_strings) for item in value]
    if isinstance(value, tuple):
        return tuple(replace_non_finite_floats(item, as_strings=as_strings) for item in value)
    return value


def redact_arguments(
    arguments: dict[str, Any], input_schema: dict[str, Any], loggable: Collection[str]
) -> dict[str, Any]:
    """What may be logged of a call to a tool that handles sensitive values.

    Only a value named in ``loggable`` is kept, and only when it fits its own
    schema: calls are logged before validation, so a caller could otherwise put
    anything there. Every other value is replaced. Arguments the tool never
    declared are only counted, since the caller made up their names too."""
    properties = input_schema.get("properties", {})

    def shown(name: str, value: Any) -> Any:
        if name not in loggable:
            return REDACTED
        try:
            jsonschema.validate(instance=value, schema=properties[name])
        except jsonschema.ValidationError:
            return REDACTED
        return value

    logged = {name: shown(name, value) for name, value in arguments.items() if name in properties}
    if len(logged) < len(arguments):
        logged[UNDECLARED] = len(arguments) - len(logged)
    return logged


class AuditLogger:
    def __init__(self, path: str, enabled: bool = True):
        self.path = Path(path)
        self.enabled = enabled
        self._lock = threading.Lock()
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, record: dict[str, Any]) -> None:
        if not self.enabled:
            return
        line = json.dumps(
            replace_non_finite_floats(record, as_strings=True),
            default=str,
            allow_nan=False,
        )
        try:
            with self._lock:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except OSError as exc:
            raise AuditWriteError() from exc

    def log_call_start(self, tool_name: str, arguments: dict[str, Any], identity: str = "unknown") -> float:
        started_at = time.time()
        self._write(
            {
                "event": "tool_call_start",
                "tool": tool_name,
                "identity": identity,
                "arguments": arguments,
                "timestamp": started_at,
            }
        )
        return started_at

    def log_call_denied(self, tool_name: str, reason: str, identity: str = "unknown") -> None:
        """A call refused before it started. The arguments are left out: a tool
        that isn't registered has no schema to say which values are sensitive.
        A long name is cut, since the caller may have made it up."""
        if len(tool_name) > MAX_DENIED_NAME:
            tool_name = tool_name[:MAX_DENIED_NAME] + "..."
        self._write(
            {
                "event": "tool_call_denied",
                "tool": tool_name,
                "identity": identity,
                "reason": reason,
                "timestamp": time.time(),
            }
        )

    def log_call_success(self, tool_name: str, started_at: float, identity: str = "unknown") -> None:
        now = time.time()
        try:
            self._write(
                {
                    "event": "tool_call_success",
                    "tool": tool_name,
                    "identity": identity,
                    "duration_ms": round((now - started_at) * 1000, 2),
                    "timestamp": now,
                }
            )
        except AuditWriteError as exc:
            raise AuditWriteError(CALL_RAN_AUDIT_ERROR) from exc

    def log_call_error(self, tool_name: str, started_at: float, error: str, identity: str = "unknown") -> None:
        now = time.time()
        self._write(
            {
                "event": "tool_call_error",
                "tool": tool_name,
                "identity": identity,
                "error": error,
                "duration_ms": round((now - started_at) * 1000, 2),
                "timestamp": now,
            }
        )

    def log_action(
        self,
        event: str,
        *,
        tool: str,
        risk: str,
        identity: str = "unknown",
        device: str | None = None,
        method: str | None = None,
        token_fingerprint: str | None = None,
        reason: str | None = None,
        error: str | None = None,
        arguments: dict[str, Any] | None = None,
        duration_ms: float | None = None,
    ) -> None:
        """One physical-world action audit event (#589).

        `event` is one of `action_prepare`, `action_confirm`, `action_refusal`,
        `action_dry_run`, `action_dispatch`, `action_success`, `action_error` or
        `action_unknown`. `token_fingerprint` is a short hash, never the token;
        `arguments` must already have passed through `redact_arguments` when the
        tool handles sensitive values.
        """
        record: dict[str, Any] = {
            "event": event,
            "tool": tool,
            "risk": risk,
            "identity": identity,
            "timestamp": time.time(),
        }
        if device is not None:
            record["device"] = device
        if method is not None:
            record["method"] = method
        if token_fingerprint is not None:
            record["token_fingerprint"] = token_fingerprint
        if reason is not None:
            record["reason"] = reason
        if error is not None:
            record["error"] = error
        if arguments is not None:
            record["arguments"] = arguments
        if duration_ms is not None:
            record["duration_ms"] = duration_ms
        self._write(record)
