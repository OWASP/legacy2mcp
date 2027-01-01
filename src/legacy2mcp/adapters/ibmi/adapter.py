"""Allowlisted IBM i program and service-program calls over XMLSERVICE CGI."""

from __future__ import annotations

import os
import re
from decimal import Decimal, InvalidOperation
from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

import requests
from defusedxml import ElementTree

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.ibmi.settings import (
    IbmiAdapterSettings,
    IbmiOperationSettings,
    IbmiParameterSettings,
)

_MESSAGE_ID = re.compile(r"\b[A-Z]{3}[0-9]{4}\b")
_INTEGER_TEXT = re.compile(r"^[+-]?[0-9]+$")


def _xml_type(param: IbmiParameterSettings) -> tuple[str, bool]:
    kind = param.kind
    if kind in {"char", "varchar"}:
        size = int(param.type[param.type.index("(") + 1 : -1])
        return f"{size}A", kind == "varchar"
    if kind in {"packed", "zoned"}:
        p, s = map(int, param.type[param.type.index("(") + 1 : -1].split(","))
        return f"{p}{'p' if kind == 'packed' else 's'}{s}", False
    return "10i0", False


def _decimal_pattern(param: IbmiParameterSettings) -> str:
    precision, scale = map(int, param.type[param.type.index("(") + 1 : -1].split(","))
    integer_digits = precision - scale
    integer_part = "0" if integer_digits == 0 else f"(?:0|[1-9][0-9]{{0,{integer_digits - 1}}})"
    fractional_part = f"(?:\\.[0-9]{{1,{scale}}})?" if scale else ""
    return f"^-?{integer_part}{fractional_part}$"


def _validate_value(param: IbmiParameterSettings, value: Any) -> str:
    kind = param.kind
    if kind in {"char", "varchar"}:
        if not isinstance(value, str):
            raise AdapterError(f"Parameter '{param.name}' must be a string.")
        size = int(param.type[param.type.index("(") + 1 : -1])
        # XMLSERVICE performs CCSID conversion. Restricting the v1 input to
        # single-byte ASCII makes the configured RPG A(n) width unambiguous.
        try:
            value.encode("ascii")
        except UnicodeEncodeError as exc:
            raise AdapterError(f"Parameter '{param.name}' must contain ASCII characters in v1.") from exc
        if len(value) > size:
            raise AdapterError(f"Parameter '{param.name}' exceeds its configured length.")
        return value
    if kind in {"packed", "zoned"}:
        if not isinstance(value, str):
            raise AdapterError(f"Parameter '{param.name}' must be a decimal string.")
        if re.fullmatch(_decimal_pattern(param), value) is None:
            raise AdapterError(f"Parameter '{param.name}' does not fit its configured decimal precision and scale.")
        try:
            number = Decimal(str(value))
        except InvalidOperation as exc:
            raise AdapterError(f"Parameter '{param.name}' must be a finite decimal number.") from exc
        if not number.is_finite():
            raise AdapterError(f"Parameter '{param.name}' must be a finite decimal number.")
        precision, scale = map(int, param.type[param.type.index("(") + 1 : -1].split(","))
        tup = number.as_tuple()
        fractional = max(-tup.exponent, 0)
        integer_digits = max(len(tup.digits) + tup.exponent, 0)
        if fractional > scale or integer_digits > precision - scale:
            raise AdapterError(f"Parameter '{param.name}' does not fit its configured decimal precision and scale.")
        return format(number, "f")
    if isinstance(value, bool) or not isinstance(value, int):
        raise AdapterError(f"Parameter '{param.name}' must be an integer.")
    if not -(2**31) <= value <= 2**31 - 1:
        raise AdapterError(f"Parameter '{param.name}' is outside the XMLSERVICE 10i0 signed 32-bit range.")
    return str(value)


def _schema(param: IbmiParameterSettings) -> dict[str, Any]:
    if param.kind in {"char", "varchar"}:
        size = int(param.type[param.type.index("(") + 1 : -1])
        schema: dict[str, Any] = {"type": "string", "maxLength": size}
    elif param.kind == "int":
        schema = {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1}
    else:
        schema = {
            "type": "string",
            "pattern": _decimal_pattern(param),
            "description": f"Exact decimal string for {param.type}; no rounding is performed.",
        }
    if param.description:
        existing_description = schema.get("description")
        schema["description"] = (
            f"{existing_description} {param.description}"
            if existing_description
            else param.description
        )
    return schema


def _build_xml(operation: IbmiOperationSettings, arguments: dict[str, Any]) -> bytes:
    root = Element("script")
    attrs = {"name": operation.program or operation.service_program or "", "lib": operation.library}
    if operation.procedure:
        attrs["func"] = operation.procedure
    pgm = SubElement(root, "pgm", attrs)
    for param in operation.parameters:
        parm = SubElement(pgm, "parm", {"io": param.direction})
        kind, varying = _xml_type(param)
        data_attrs = {"type": kind, "var": param.name}
        if varying:
            data_attrs["varying"] = "on"
        data = SubElement(parm, "data", data_attrs)
        if param.direction in {"in", "both"} and param.name in arguments:
            data.text = _validate_value(param, arguments[param.name])
    return tostring(root, encoding="utf-8", xml_declaration=True)


def _parse_xml(payload: bytes, operation: IbmiOperationSettings) -> dict[str, Any]:
    try:
        root = ElementTree.fromstring(payload)
    except Exception as exc:
        raise AdapterError("XMLSERVICE returned malformed or unsafe XML.") from exc
    error_nodes = [n for n in root.iter() if n.tag.rsplit("}", 1)[-1].lower() in {"error", "failure"}]
    if error_nodes:
        # Only preserve a bounded message identifier. Nested joblog/error text
        # is intentionally not returned because it can contain sensitive data.
        error_text = " ".join(
            part
            for error in error_nodes
            for node in error.iter()
            for part in (node.text or "", *node.attrib.values())
        )
        msg = _MESSAGE_ID.search(error_text)
        if msg is None:
            errnoxml = next(
                (n.text.strip() for error in error_nodes for n in error.iter()
                 if n.tag.rsplit("}", 1)[-1].lower() == "errnoxml" and n.text
                 and re.fullmatch(r"[0-9]{7}", n.text.strip())),
                None,
            )
            suffix = f" ({errnoxml})" if errnoxml else ""
        else:
            suffix = f" ({msg.group(0)})"
        raise AdapterError(f"XMLSERVICE reported an IBM i program error{suffix}.")
    pgms = [n for n in root.iter() if n.tag.rsplit("}", 1)[-1] == "pgm"]
    if len(pgms) != 1:
        raise AdapterError("XMLSERVICE returned an unexpected response.")
    pgm = pgms[0]
    expected_name = operation.program or operation.service_program
    returned_name = pgm.get("name")
    returned_library = pgm.get("lib")
    returned_function = pgm.get("func")
    if returned_name is not None and returned_name.upper() != expected_name:
        raise AdapterError("XMLSERVICE response program identity did not match the configured operation.")
    if returned_library is not None and returned_library.upper() != operation.library:
        raise AdapterError("XMLSERVICE response library identity did not match the configured operation.")
    if returned_function is not None and returned_function.upper() != operation.procedure:
        raise AdapterError("XMLSERVICE response procedure identity did not match the configured operation.")
    if any(n.tag.rsplit("}", 1)[-1] == "return" for n in pgms[0]):
        raise AdapterError("XMLSERVICE returned an unsupported operation return value.")
    returned = [n for n in pgms[0] if n.tag.rsplit("}", 1)[-1] == "parm"]
    # XMLSERVICE's documented output preserves the input script order and
    # returns each simple PGM parameter in that order. If an endpoint omits
    # io="in" nodes, fail closed rather than shift output positions.
    if len(returned) != len(operation.parameters):
        raise AdapterError("XMLSERVICE returned a different number of parameters than configured.")
    result: dict[str, Any] = {}
    for position, (param, parm) in enumerate(zip(operation.parameters, returned, strict=True), start=1):
        if param.direction not in {"out", "both"}:
            continue
        data_nodes = [n for n in parm if n.tag.rsplit("}", 1)[-1] == "data"]
        if len(data_nodes) != 1:
            raise AdapterError(f"XMLSERVICE returned an invalid value for parameter {position} ('{param.name}').")
        raw_value = data_nodes[0].text or ""
        try:
            if param.kind == "int":
                text_value = raw_value.strip()
                if not _INTEGER_TEXT.fullmatch(text_value):
                    raise ValueError("not an integer")
                parsed: Any = int(text_value)
                _validate_value(param, parsed)
            elif param.kind in {"packed", "zoned"}:
                parsed = _validate_value(param, raw_value.strip())
            else:
                size = int(param.type[param.type.index("(") + 1 : -1])
                if len(raw_value) > size:
                    raise ValueError("character value exceeds configured width")
                parsed = raw_value
        except (AdapterError, ValueError, InvalidOperation) as exc:
            raise AdapterError(f"XMLSERVICE returned an invalid value for parameter '{param.name}'.") from exc
        result[param.name] = parsed
    return result


class IbmiAdapter(BaseAdapter):
    adapter_type = "ibmi"

    def __init__(self, adapter_id: str, settings: IbmiAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._operations: dict[str, IbmiOperationSettings] = {}

    def _tool_name(self, op: IbmiOperationSettings) -> str:
        return f"{self.adapter_id}_{op.name}"

    def discover_tools(self) -> list[ToolDefinition]:
        self._operations.clear()
        tools = []
        for op in [*self.settings.programs, *self.settings.procedures]:
            if not op.read_only and not self.settings.allow_write_operations:
                continue
            name = self._tool_name(op)
            if name in self._operations:
                raise AdapterError("Configured IBM i tool names collide after adapter ID prefixing.")
            self._operations[name] = op
            inputs = [p for p in op.parameters if p.direction in {"in", "both"}]
            schema: dict[str, Any] = {"type": "object", "properties": {p.name: _schema(p) for p in inputs}, "additionalProperties": False}
            required = [p.name for p in inputs if p.required]
            if required:
                schema["required"] = required
            tools.append(ToolDefinition(name, op.description or f"Call allowlisted IBM i operation {op.name}.", schema,
                metadata={"adapter_type": self.adapter_type, "side_effect": "read" if op.read_only else "write", "audit_log_arguments": []}))
        return tools

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        op = self._operations.get(tool_name)
        if op is None:
            raise AdapterError("Unknown IBM i tool.")
        if not op.read_only and not self.settings.allow_write_operations:
            raise AdapterError("Write-like IBM i operations are disabled.")
        allowed = {p.name for p in op.parameters if p.direction in {"in", "both"}}
        if set(arguments) - allowed:
            raise AdapterError("Unexpected IBM i tool argument.")
        for p in op.parameters:
            if p.direction in {"in", "both"} and p.required and p.name not in arguments:
                raise AdapterError(f"Missing required parameter '{p.name}'.")
            if p.name in arguments:
                _validate_value(p, arguments[p.name])
        username, password = os.environ.get(self.settings.username_env), os.environ.get(self.settings.password_env)
        if not username or not password:
            raise AdapterError("IBM i credentials are unavailable from the configured environment variables.")
        xmlin = _build_xml(op, arguments)
        fields = {"db2": self.settings.db2, "uid": username, "pwd": password, "ipc": "*NA", "ctl": "*here", "xmlin": xmlin.decode("utf-8"), "xmlout": str(self.settings.xmlout_bytes)}
        response = None
        try:
            response = requests.post(self.settings.endpoint_url, data=fields, timeout=self.settings.timeout_seconds, stream=True, allow_redirects=False)
            if 300 <= response.status_code < 400:
                raise AdapterError("XMLSERVICE endpoint returned an unexpected redirect.")
            if not 200 <= response.status_code < 300:
                raise AdapterError("XMLSERVICE endpoint returned an HTTP error.")
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit():
                declared = content_length.lstrip("0") or "0"
                maximum = str(self.settings.max_response_bytes)
                if len(declared) > len(maximum) or (
                    len(declared) == len(maximum) and declared > maximum
                ):
                    raise AdapterError("XMLSERVICE response exceeded the configured byte limit.")
            chunks = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                if len(chunks) + len(chunk) > self.settings.max_response_bytes:
                    raise AdapterError("XMLSERVICE response exceeded the configured byte limit.")
                chunks.extend(chunk)
            return _parse_xml(bytes(chunks), op)
        except AdapterError as exc:
            if not op.read_only:
                raise AdapterError(f"{exc} The write outcome is uncertain and may have taken effect.") from exc
            raise
        except (requests.Timeout, requests.ConnectionError) as exc:
            if not op.read_only:
                raise AdapterError("XMLSERVICE request attempt failed; the write outcome is uncertain and may have taken effect.") from exc
            raise AdapterError("XMLSERVICE request attempt failed; the read result is unavailable.") from exc
        except requests.RequestException as exc:
            if not op.read_only:
                raise AdapterError("XMLSERVICE request attempt failed; the write outcome is uncertain and may have taken effect.") from exc
            raise AdapterError("XMLSERVICE request attempt failed; the read result is unavailable.") from exc
        finally:
            if response is not None:
                response.close()
