"""
The adapter contract every legacy-system connector implements.

v0.1 ships one concrete adapter (SoapAdapter). The interface is kept
deliberately narrow -- discover_tools() + invoke() -- so a future
DbAdapter or QueueAdapter (see docs/roadmap.md) can be dropped in
without touching the MCP server core in server.py.
"""

from __future__ import annotations

import ssl
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from legacy2mcp.security.actions import ActionSpec


@dataclass
class ToolDefinition:
    """One MCP tool, discovered from the underlying legacy system."""

    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] = field(default_factory=dict)
    # Free-form provenance info surfaced in `legacy2mcp inspect` and
    # useful for audit logs (e.g. {"wsdl_operation": "GetRecordStatus"}).
    # `audit_log_arguments`, a list of argument names, marks a tool that handles
    # sensitive values: the audit log keeps only those arguments' values.
    metadata: dict[str, Any] = field(default_factory=dict)
    # Physical-world action declaration (#589). A write tool on a device
    # adapter must carry one; the action guard uses it to classify the tool and
    # config's `adapters[].actions` allowlists it.
    action: ActionSpec | None = None


class AdapterError(Exception):
    """Raised for adapter-level failures (connection, invocation, mapping)."""

    def __init__(
        self,
        message: str,
        *,
        audit_message: str | None = None,
        outcome_unknown: bool = False,
    ):
        super().__init__(message)
        self.audit_message = audit_message
        # True when the request may have reached the device before the failure
        # (for example a timeout after sending), so the action's outcome is
        # unknown and it must not be retried automatically (#589).
        self.outcome_unknown = outcome_unknown


class BaseAdapter(ABC):
    """Base class for all legacy2mcp adapters."""

    #: short machine-readable adapter type, e.g. "soap"
    adapter_type: str = "base"

    #: True for an adapter that can act on the physical world (#589). Once an
    #: adapter declares an action surface, every mutating tool it discovers must
    #: carry an `ActionSpec` and be allowlisted in `adapters[].actions`, or it
    #: is not registered at all. Adapters that never declare one keep the old
    #: `allow_write_operations` gate and are otherwise unchanged.
    action_surface: bool = False

    def __init__(self, adapter_id: str, config: dict[str, Any]):
        self.adapter_id = adapter_id
        self.config = config

    @abstractmethod
    def discover_tools(self) -> list[ToolDefinition]:
        """Introspect the underlying system and return the tools it exposes."""
        raise NotImplementedError

    @abstractmethod
    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """
        Invoke a previously-discovered tool with already-validated
        arguments. Must return a JSON-serializable value.
        """
        raise NotImplementedError

    def close(self) -> None:
        """Optional cleanup hook (closing connections, etc.). No-op by default."""
        return None


def missing_ca_key_usage_message(
    exc: ssl.SSLCertVerificationError,
    endpoint: str,
) -> str | None:
    """Explain OpenSSL's VERIFY_X509_STRICT missing-CA-keyUsage failure, or return None."""
    detail = exc.verify_message or str(exc)
    if "ca cert does not include key usage extension" not in detail.lower():
        return None
    return (
        f"TLS verification failed for {endpoint}: the CA certificate has no keyUsage "
        "extension (rejected under strict X.509 verification). Reissue the CA certificate "
        "with keyUsage = critical, keyCertSign, cRLSign."
    )
