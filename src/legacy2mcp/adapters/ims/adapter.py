"""IBM IMS Connect adapter (`type: ims`) over TCP/IP (with optional TLS).

Each allowlisted transaction becomes one MCP tool ``<adapter_id>_<name>`` with
a closed JSON Schema (``additionalProperties: false``) built from its configured
fixed-width fields. Every transaction is treated as a write unless its entry
explicitly sets ``read_only: true``; writes stay hidden unless
``allow_write_operations: true``.

Status note: the byte codec is verified against IBM's documented HWSIMSCB /
HWSSMPL0 / HWSSMPL1 IRM, RSM, CSM, and LLZZ specifications and tested against
an in-process fake server, and has not yet been verified against a live z/OS
IMS Connect instance.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from legacy2mcp.adapters.base import (
    AdapterError,
    BaseAdapter,
    ToolDefinition,
    missing_ca_key_usage_message,
)
from legacy2mcp.adapters.hl7.adapter import _connect
from legacy2mcp.adapters.ims.settings import ImsAdapterSettings, ImsTransactionSettings
from legacy2mcp.adapters.ims.wire import (
    ImsField,
    ImsRequestStatusError,
    ImsWireError,
    IrmHeader,
    decode_fields,
    decode_ims_response,
    encode_ims_request,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _TransactionPlan:
    settings: ImsTransactionSettings
    is_write: bool
    input_fields: tuple[ImsField, ...]
    response_fields: tuple[ImsField, ...]


def _field_schema(field_cfg: Any) -> dict[str, Any]:
    if field_cfg.type == "integer":
        limit = 10**field_cfg.length - 1
        min_limit = -(10 ** max(field_cfg.length - 1, 0) - 1) if field_cfg.length > 1 else 0
        schema: dict[str, Any] = {
            "type": "integer",
            "minimum": min_limit,
            "maximum": limit,
        }
    else:
        schema = {
            "type": "string",
            "maxLength": field_cfg.length,
        }
    if field_cfg.description:
        schema["description"] = field_cfg.description
    return schema


def _transaction_schema(tx: ImsTransactionSettings) -> dict[str, Any]:
    properties = {field.name: _field_schema(field) for field in tx.fields}
    required = [field.name for field in tx.fields if field.required]
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def _recv_exactly(sock: Any, size: int, time_left: Callable[[], float]) -> bytes:
    data = bytearray()
    while len(data) < size:
        sock.settimeout(time_left())
        chunk = sock.recv(min(size - len(data), 65536))
        if not chunk:
            raise ConnectionError("closed the connection before a complete reply")
        data += chunk
    return bytes(data)


def ims_exchange(
    host: str,
    port: int,
    request_frame: bytes,
    *,
    timeout: float,
    max_response_bytes: int,
    max_segments: int,
    codepage: str,
    tls_context: ssl.SSLContext | None = None,
    on_send: Callable[[], None] = lambda: None,
) -> tuple[tuple[str, ...], tuple[bytes, ...], int | None]:
    """Send one LLLL-framed IMS request and decode the response under one deadline."""
    deadline = time.monotonic() + timeout

    def time_left() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    raw = _connect(host, port, time_left)
    try:
        raw.settimeout(time_left())
        sock = tls_context.wrap_socket(raw, server_hostname=host) if tls_context else raw
    except BaseException:
        raw.close()
        raise

    with sock:
        sock.settimeout(time_left())
        on_send()
        sock.sendall(request_frame)
        llll_bytes = _recv_exactly(sock, 4, time_left)
        (total_len,) = struct.unpack(">I", llll_bytes)
        if total_len < 4:
            raise ImsWireError("IMS Connect returned an invalid LLLL length (< 4).")
        if total_len > max_response_bytes:
            raise ImsWireError(
                f"IMS Connect response length ({total_len} bytes) exceeds max_response_bytes ({max_response_bytes})."
            )
        body = _recv_exactly(sock, total_len - 4, time_left)

    reply = decode_ims_response(body, codepage=codepage, max_segments=max_segments)
    return reply.segments, reply.raw_segments, reply.csm_flags


class ImsAdapter(BaseAdapter):
    """MCP adapter exposing allowlisted IBM IMS Connect transactions."""

    adapter_type = "ims"

    def __init__(self, adapter_id: str, settings: ImsAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._plans: dict[str, _TransactionPlan] = {}

    def _tls_context(self) -> ssl.SSLContext | None:
        if not self.settings.tls:
            return None
        try:
            ca_file, cert_file, key_file = self.settings.resolve_tls_files()
            context = ssl.create_default_context(cafile=ca_file)
            if cert_file is not None:
                context.load_cert_chain(cert_file, key_file, password="")
        except OSError as exc:
            raise AdapterError(
                f"Could not load the IMS TLS files: {exc.strerror or type(exc).__name__}"
            ) from exc
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        return context

    def discover_tools(self) -> list[ToolDefinition]:
        self._plans = {}
        if not self.settings.tls:
            if (
                self.settings.racf_password_env is not None
                and self.settings.allow_plaintext_racf_password
            ):
                logger.warning(
                    "Adapter '%s': tls is off and allow_plaintext_racf_password is true, so "
                    "the IMS Connect RACF password is sent unencrypted to %s:%d; use only "
                    "for an isolated test LPAR or behind an AT-TLS tunnel.",
                    self.adapter_id,
                    self.settings.host,
                    self.settings.port,
                )
            elif self.settings.transactions:
                logger.warning(
                    "Adapter '%s': tls is off, so IMS Connect traffic to %s:%d is unencrypted. "
                    "Set tls: true if your IMS Connect or AT-TLS listener supports TLS.",
                    self.adapter_id,
                    self.settings.host,
                    self.settings.port,
                )

        tools: list[ToolDefinition] = []
        plans: dict[str, _TransactionPlan] = {}
        for tx in self.settings.transactions:
            # Never guess read/write from transaction names; write unless read_only=True.
            is_write = not tx.read_only
            if is_write and not self.settings.allow_write_operations:
                logger.info(
                    "Skipping IMS transaction %s (%s) on adapter '%s': read_only is false "
                    "and allow_write_operations is false.",
                    tx.name,
                    tx.code,
                    self.adapter_id,
                )
                continue

            tool_name = f"{self.adapter_id}_{tx.name}"
            plans[tool_name] = _TransactionPlan(
                settings=tx,
                is_write=is_write,
                input_fields=tuple(ImsField(f.name, f.length, f.type) for f in tx.fields),
                response_fields=tuple(
                    ImsField(f.name, f.length, f.type) for f in tx.response_fields
                ),
            )
            description = tx.description or (
                f"Invoke IMS Connect transaction {tx.code} on datastore {self.settings.datastore} "
                f"(adapter: {self.adapter_id})."
            )
            metadata: dict[str, Any] = {
                "adapter_type": self.adapter_type,
                "adapter_id": self.adapter_id,
                "ims_transaction_code": tx.code,
                "ims_datastore": self.settings.datastore,
                "commit_mode": tx.commit_mode,
                "codepage": self.settings.codepage,
                "write": is_write,
                "side_effect": "write" if is_write else "read",
            }
            if self.settings.redact_audit_arguments:
                metadata["audit_log_arguments"] = []

            tools.append(
                ToolDefinition(
                    name=tool_name,
                    description=description,
                    input_schema=_transaction_schema(tx),
                    metadata=metadata,
                )
            )
        self._plans = plans
        return tools

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        plan = self._plans.get(tool_name)
        if plan is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")

        try:
            userid, group, password = self.settings.resolve_racf_credentials()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc

        header = IrmHeader(
            transaction_code=plan.settings.code,
            datastore=self.settings.datastore,
            client_id=self.settings.client_id,
            exit_id=self.settings.exit_id,
            lterm=self.settings.lterm,
            racf_userid=userid,
            racf_group=group,
            racf_password=password,
            commit_mode=plan.settings.commit_mode,
        )
        try:
            frame = encode_ims_request(
                header, plan.input_fields, arguments, codepage=self.settings.codepage
            )
        except ImsWireError as exc:
            raise AdapterError(f"Tool '{tool_name}': {exc}") from None

        tls_context = self._tls_context()
        return await asyncio.to_thread(
            self._execute, tool_name, plan, frame, tls_context
        )

    def _execute(
        self,
        tool_name: str,
        plan: _TransactionPlan,
        frame: bytes,
        tls_context: ssl.SSLContext | None,
    ) -> dict[str, Any]:
        where = f"{self.settings.host}:{self.settings.port}"
        sent = False

        def mark_sent() -> None:
            nonlocal sent
            sent = True

        try:
            segments, raw_segments, csm_flags = ims_exchange(
                self.settings.host,
                self.settings.port,
                frame,
                timeout=self.settings.timeout_seconds,
                max_response_bytes=self.settings.max_response_bytes,
                max_segments=self.settings.max_segments,
                codepage=self.settings.codepage,
                tls_context=tls_context,
                on_send=mark_sent,
            )
        except TimeoutError:
            # A timeout after sending (or on a write call) leaves backend state uncertain.
            raise AdapterError(
                f"Tool '{tool_name}': IMS Connect {where} did not answer in time; "
                "a write may have taken effect. Check the backend before retrying."
            ) from None
        except ssl.SSLCertVerificationError as exc:
            message = missing_ca_key_usage_message(exc, f"IMS Connect {where}")
            if message is not None:
                raise AdapterError(message) from None
            doubt = (
                " A write may have taken effect; check the backend before retrying."
                if sent
                else ""
            )
            raise AdapterError(
                f"Tool '{tool_name}': {where}: {type(exc).__name__}: {exc}.{doubt}"
            ) from None
        except ImsRequestStatusError as exc:
            raise AdapterError(f"Tool '{tool_name}': {where}: {exc}") from None
        except (ImsWireError, OSError, UnicodeError) as exc:
            doubt = (
                " A write may have taken effect; check the backend before retrying."
                if sent and not isinstance(exc, ImsRequestStatusError)
                else ""
            )
            detail = (
                exc.args[0]
                if isinstance(exc, ImsWireError) and exc.args
                else f"could not complete exchange ({type(exc).__name__})"
            )
            raise AdapterError(f"Tool '{tool_name}': {where}: {detail}.{doubt}") from None

        result: dict[str, Any] = {
            "transaction_code": plan.settings.code,
            "datastore": self.settings.datastore,
            "segments": list(segments),
        }
        if csm_flags is not None:
            result["csm_flags"] = csm_flags
        if plan.response_fields:
            joined_bytes = b"".join(raw_segments)
            try:
                result["fields"] = decode_fields(
                    plan.response_fields, joined_bytes, codepage=self.settings.codepage
                )
            except ImsWireError as exc:
                raise AdapterError(f"Tool '{tool_name}': {exc}") from None
        return result
