"""ONC RPC (Sun RPC) adapter: one tool per allowlisted procedure of a ``.x``
definition, called over TCP with AUTH_NONE (RFC 5531).

A procedure is a read only when its name starts with a read verb as a whole word
or the config says ``read_only: true``; writes are hidden unless
``allow_write_operations`` is set. Each call gets one connection and one
deadline, and nothing is retried. Replies are treated as hostile, and errors
never quote a reply or an argument.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.grpc.adapter import is_read_method
from legacy2mcp.adapters.hl7.adapter import _connect
from legacy2mcp.adapters.oncrpc.xdr import (
    Definition,
    Reader,
    XdrError,
    XdrType,
    decode,
    encode,
    json_schema,
)
from legacy2mcp.config import OncRpcAdapterSettings, OncRpcProcedureSettings
from legacy2mcp.discovery.heuristics import looks_like_write

logger = logging.getLogger("legacy2mcp.adapters.oncrpc.adapter")

PORTMAPPER_PORT = 111
_PORTMAPPER_PROGRAM, _PORTMAPPER_VERSION, _PORTMAPPER_GETPORT = 100000, 2, 3
_TCP = 6
_MAX_DEFINITION_BYTES = 1024 * 1024
_LAST_FRAGMENT = 0x80000000
_MAX_VERIFIER_BYTES = 400

# What a server answers when it did not run the procedure.
_NOT_RUN = {
    1: "does not serve this program (PROG_UNAVAIL)",
    2: "does not serve this version of the program (PROG_MISMATCH)",
    3: "does not have this procedure (PROC_UNAVAIL)",
    4: "could not decode the arguments (GARBAGE_ARGS)",
}
_SYSTEM_ERR = 5
_DENIED = {
    0: "does not speak this RPC version (RPC_MISMATCH)",
    1: "refused the AUTH_NONE credential (AUTH_ERROR)",
}


class _Refused(XdrError):
    """The server said it did not run the call."""


@dataclass(frozen=True)
class _Rpc:
    program: int
    version: int
    procedure: int
    arguments: XdrType
    result: XdrType | None


def is_read(name: str) -> bool:
    """gRPC's whole-word verb rule. In a name that starts in capitals, a capital
    doesn't mark where a word starts, so only `_`, a digit or the end of the name
    does: `GET_BALANCE` is a read; `LISTEN` and `GETATTRv3` are not."""
    return is_read_method(name.lower() if name[:2].isupper() else name)


def _classify(op: OncRpcProcedureSettings) -> tuple[bool, str]:
    """(is_write, classification_source) for one listed procedure."""
    if op.write:
        return True, "write_override"
    if op.read_only:
        return False, "read_only_override"
    return not is_read(op.name), "verb"


def _recv_exactly(sock: socket.socket, size: int, time_left: Callable[[], float]) -> bytes:
    data = bytearray()
    while len(data) < size:
        sock.settimeout(time_left())
        chunk = sock.recv(min(size - len(data), 65536))
        if not chunk:
            raise ConnectionError("closed before a complete reply")
        data += chunk
    return bytes(data)


def _read_record(sock: socket.socket, time_left: Callable[[], float], max_bytes: int) -> bytes:
    """One record-marked message, its fragments joined and capped in total."""
    record = bytearray()
    while True:
        (header,) = struct.unpack(">I", _recv_exactly(sock, 4, time_left))
        length, last = header & ~_LAST_FRAGMENT, header & _LAST_FRAGMENT
        if len(record) + length > max_bytes:
            raise XdrError("sent a reply larger than max_response_bytes")
        if not length and not last:  # or a peer could keep the loop going forever
            raise XdrError("sent an empty fragment")
        record += _recv_exactly(sock, length, time_left)
        if last:
            return bytes(record)


def _result_bytes(record: bytes, xid: int) -> bytes:
    """The result inside a reply to call ``xid``."""
    reader = Reader(record)
    if reader.unsigned() != xid:
        raise XdrError("answered another call (wrong transaction id)")
    if reader.unsigned() != 1:
        raise XdrError("sent a message that is not a reply")
    status = reader.unsigned()
    if status == 1:
        raise _Refused(_DENIED.get(reader.unsigned(), "denied the call"))
    if status != 0:
        raise XdrError("sent an unknown reply status")
    reader.unsigned()  # the verifier's flavor; AUTH_NONE has nothing to check
    length = reader.unsigned()
    if length > _MAX_VERIFIER_BYTES:
        raise XdrError("sent an oversized verifier")
    reader.take(length)
    accept = reader.unsigned()
    if accept in _NOT_RUN:
        raise _Refused(_NOT_RUN[accept])
    if accept:
        raise XdrError(
            "reported a system error (SYSTEM_ERR)"
            if accept == _SYSTEM_ERR
            else "did not accept the call"
        )
    return record[reader.position :]


def _rpc(
    address: tuple[str, int],
    target: tuple[int, int, int],
    arguments: bytes,
    time_left: Callable[[], float],
    max_bytes: int,
    on_send: Callable[[], None] = lambda: None,
) -> bytes:
    """Call (program, version, procedure) on its own connection and return the
    result's bytes. ``on_send`` runs once the server may receive the call."""
    xid = secrets.randbits(32)
    # xid, CALL, RPC version 2, the target, then an AUTH_NONE credential and verifier.
    message = struct.pack(">10I", xid, 0, 2, *target, 0, 0, 0, 0) + arguments
    with _connect(*address, time_left) as sock:
        sock.settimeout(time_left())
        on_send()
        sock.sendall(struct.pack(">I", _LAST_FRAGMENT | len(message)) + message)
        record = _read_record(sock, time_left, max_bytes)
    return _result_bytes(record, xid)


def _problem(exc: OSError | XdrError) -> str:
    """What went wrong, to follow the name of the peer and a colon."""
    if isinstance(exc, TimeoutError):
        return "did not answer in time"
    if isinstance(exc, OSError):
        return f"could not be reached or dropped the connection ({type(exc).__name__})"
    return str(exc)


class OncRpcAdapter(BaseAdapter):
    adapter_type = "oncrpc"

    def __init__(self, adapter_id: str, settings: OncRpcAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        # tool name -> resolved procedure; only exposed tools are in here.
        self._tool_index: dict[str, _Rpc] = {}

    def _error(self, problem: str) -> AdapterError:
        return AdapterError(f"Adapter '{self.adapter_id}': {problem}")

    # --- discovery --------------------------------------------------------

    def _load_definition(self) -> Definition:
        path = self.settings.definition
        try:
            with Path(path).open("rb") as file:
                data = file.read(_MAX_DEFINITION_BYTES + 1)
        except OSError as exc:
            raise self._error(f"definition '{path}' could not be read: {exc.strerror}") from None
        if len(data) > _MAX_DEFINITION_BYTES:
            raise self._error(f"definition '{path}' is larger than 1 MiB")
        try:
            # latin-1 reads any byte, so a comment may be in any encoding.
            return Definition(data.decode("latin-1"))
        except XdrError as exc:
            raise self._error(f"definition '{path}': {exc}") from None

    def discover_tools(self) -> list[ToolDefinition]:
        """Reads the definition only; nothing is sent to the server."""
        self._tool_index = {}  # a failed repeat must leave no tool callable
        settings = self.settings
        definition = self._load_definition()
        try:
            program, version, procedures = definition.program(settings.program, settings.version)
        except XdrError as exc:
            raise self._error(str(exc)) from None
        logger.warning(
            "Adapter '%s': ONC RPC traffic to %s is neither encrypted nor authenticated.",
            self.adapter_id,
            settings.host,
        )
        tools: list[ToolDefinition] = []
        index: dict[str, _Rpc] = {}
        for op in settings.procedures:
            # Every listed procedure must exist and be usable, exposed or not.
            procedure = procedures.get(op.name)
            if procedure is None:
                raise self._error(
                    f"procedure '{op.name}' is not in version '{settings.version}' of "
                    f"program '{settings.program}'"
                )
            try:
                number = definition.unsigned(procedure.number, "the procedure number")
                arguments, result = definition.resolve(procedure)
            except XdrError as exc:
                raise self._error(f"procedure '{op.name}': {exc}") from None
            is_write, source = _classify(op)
            if is_write and not settings.allow_write_operations:
                logger.info(
                    "Skipping ONC RPC procedure %s on adapter '%s': it is a write (%s) and "
                    "allow_write_operations is false.",
                    op.name,
                    self.adapter_id,
                    source,
                )
                continue
            if op.read_only and looks_like_write(op.name):
                logger.warning(
                    "ONC RPC procedure %s on adapter '%s' is marked read_only but its name "
                    "looks like a write; it is exposed as a read.",
                    op.name,
                    self.adapter_id,
                )
            tool_name = f"{self.adapter_id}_{op.name}"
            index[tool_name] = _Rpc(program, version, number, arguments, result)
            tools.append(
                ToolDefinition(
                    name=tool_name,
                    description=f"ONC RPC {procedure.signature} (adapter: {self.adapter_id}).",
                    input_schema=json_schema(arguments),
                    metadata={
                        "adapter_type": "oncrpc",
                        "adapter_id": self.adapter_id,
                        "oncrpc_program": settings.program,
                        "oncrpc_program_number": program,
                        "oncrpc_version": settings.version,
                        "oncrpc_version_number": version,
                        "oncrpc_procedure": op.name,
                        "oncrpc_procedure_number": number,
                        "write": is_write,
                        "side_effect": "write" if is_write else "read",
                        "classification_source": source,
                    },
                )
            )
        self._tool_index = index
        return tools

    # --- invocation -------------------------------------------------------

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        rpc = self._tool_index.get(tool_name)
        if rpc is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        try:
            payload = encode(rpc.arguments, arguments)
        except XdrError as exc:
            raise AdapterError(f"Tool '{tool_name}': {exc}.") from None
        return await asyncio.to_thread(self._call, tool_name, rpc, payload)

    def _lookup_port(
        self, tool_name: str, rpc: _Rpc, time_left: Callable[[], float]
    ) -> int:
        """Ask the portmapper on the configured host for the program's TCP port."""
        host = self.settings.host
        where = f"Tool '{tool_name}': the portmapper at {host}:{PORTMAPPER_PORT}"
        try:
            reply = _rpc(
                (host, PORTMAPPER_PORT),
                (_PORTMAPPER_PROGRAM, _PORTMAPPER_VERSION, _PORTMAPPER_GETPORT),
                struct.pack(">4I", rpc.program, rpc.version, _TCP, 0),
                time_left,
                self.settings.max_response_bytes,
            )
            port = decode(XdrType("int", 0, 2**32 - 1), reply)
        except (OSError, XdrError) as exc:
            raise AdapterError(f"{where}: {_problem(exc)}.") from None
        if port == 0:
            raise AdapterError(f"{where} has no TCP port registered for this program.")
        if port > 65535:
            raise AdapterError(f"{where} answered with a port that doesn't exist.")
        return port

    def _call(self, tool_name: str, rpc: _Rpc, payload: bytes) -> Any:
        """One blocking call; the deadline covers the port lookup too."""
        deadline = time.monotonic() + self.settings.timeout_seconds

        def time_left() -> float:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            return remaining

        port = self.settings.port
        if port is None:
            port = self._lookup_port(tool_name, rpc, time_left)
        sent: list[bool] = []
        try:
            reply = _rpc(
                (self.settings.host, port),
                (rpc.program, rpc.version, rpc.procedure),
                payload,
                time_left,
                self.settings.max_response_bytes,
                on_send=lambda: sent.append(True),
            )
            return decode(rpc.result, reply)
        except (OSError, XdrError) as exc:
            doubt = ""
            if sent and not isinstance(exc, _Refused):
                doubt = " The server may still have run the call."
            raise AdapterError(
                f"Tool '{tool_name}': {self.settings.host}:{port}: {_problem(exc)}.{doubt}"
            ) from None
