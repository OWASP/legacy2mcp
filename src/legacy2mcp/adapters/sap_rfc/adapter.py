"""Read-only SAP RFC/BAPI adapter with metadata-derived MCP tools."""

from __future__ import annotations

import base64
import importlib
import logging
import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Callable, Protocol

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import SapAdapterSettings, SapFunctionSettings, sap_tool_suffix

logger = logging.getLogger("legacy2mcp.adapters.sap_rfc")

_INPUT_DIRECTIONS = {"RFC_IMPORT", "RFC_CHANGING", "RFC_TABLES"}
_OUTPUT_DIRECTIONS = {"RFC_EXPORT", "RFC_CHANGING", "RFC_TABLES"}
_ERROR_RETURN_TYPES = {"A", "E", "X"}
_DOCS_URL = (
    "https://github.com/OWASP/legacy2mcp/blob/main/docs/adapters/sap_rfc.md#sap-rfc--bapi"
)


class SapConnection(Protocol):
    def get_function_description(self, function_name: str) -> Any: ...

    def call(
        self, function_name: str, options: dict[str, Any] | None = None, **parameters: Any
    ) -> dict[str, Any]: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[SapAdapterSettings], SapConnection]


def build_connection(settings: SapAdapterSettings) -> SapConnection:
    """Load a user-supplied PyRFC-compatible module only when SAP is used."""
    try:
        pyrfc = importlib.import_module("pyrfc")
    except (ImportError, OSError) as exc:
        raise AdapterError(
            "The SAP RFC adapter needs a 'pyrfc' module and SAP's NW RFC SDK installed "
            f"by the user. PyRFC is archived upstream; see {_DOCS_URL}."
        ) from exc

    try:
        connection_parameters = settings.connection.resolve()
        return pyrfc.Connection(**connection_parameters)
    except ValueError as exc:
        raise AdapterError(str(exc)) from exc
    except Exception as exc:
        key = getattr(exc, "key", "")
        safe_key = key if isinstance(key, str) and re.fullmatch(r"[A-Z0-9_]+", key) else ""
        detail = f": {safe_key}" if safe_key else ""
        raise AdapterError(
            f"Could not open the SAP RFC connection ({type(exc).__name__}{detail})."
        ) from exc


def _closed_object(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def _structure_schema(type_description: Any, depth: int) -> dict[str, Any]:
    if depth > 20:
        raise AdapterError("SAP type metadata is nested more than 20 levels deep.")
    fields = getattr(type_description, "fields", None)
    if fields is None:
        raise AdapterError("SAP structure metadata is missing its fields.")
    properties = {
        field["name"]: _type_schema(
            field.get("field_type", "RFCTYPE_CHAR"), field, depth=depth + 1
        )
        for field in fields
    }
    return _closed_object(properties)


def _string_schema(metadata: dict[str, Any], *, numeric: bool = False) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string"}
    length = metadata.get("nuc_length")
    if isinstance(length, int) and length > 0:
        schema["maxLength"] = length
    if numeric:
        schema["pattern"] = r"^[0-9]*$"
    return schema


def _type_schema(type_name: str, metadata: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    type_name = type_name.upper()
    type_description = metadata.get("type_description")

    if type_name == "RFCTYPE_STRUCTURE":
        return _structure_schema(type_description, depth)
    if type_name == "RFCTYPE_TABLE":
        return {"type": "array", "items": _structure_schema(type_description, depth)}
    if type_name in {"RFCTYPE_INT", "RFCTYPE_INT1", "RFCTYPE_INT2", "RFCTYPE_INT8"}:
        return {"type": "integer"}
    if type_name == "RFCTYPE_FLOAT":
        return {"type": "number"}
    if type_name in {"RFCTYPE_BCD", "RFCTYPE_DECF16", "RFCTYPE_DECF34"}:
        return {
            "type": "string",
            "pattern": r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$",
            "description": "Decimal string, kept as text to preserve SAP precision.",
        }
    if type_name == "RFCTYPE_NUM":
        return _string_schema(metadata, numeric=True)
    if type_name == "RFCTYPE_DATE":
        return {"type": "string", "pattern": r"^[0-9]{8}$", "description": "SAP date YYYYMMDD."}
    if type_name == "RFCTYPE_TIME":
        return {"type": "string", "pattern": r"^[0-9]{6}$", "description": "SAP time HHMMSS."}
    if type_name in {"RFCTYPE_BYTE", "RFCTYPE_XSTRING"}:
        return {"type": "string", "contentEncoding": "base64"}
    return _string_schema(metadata)


def _parameter_schema(parameter: dict[str, Any]) -> dict[str, Any]:
    if parameter["direction"] == "RFC_TABLES":
        metadata = dict(parameter)
        metadata["parameter_type"] = "RFCTYPE_TABLE"
        return _type_schema("RFCTYPE_TABLE", metadata)
    return _type_schema(parameter.get("parameter_type", "RFCTYPE_CHAR"), parameter)


def _function_schemas(parameters: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    input_properties: dict[str, Any] = {}
    output_properties: dict[str, Any] = {}
    required: list[str] = []

    for parameter in parameters:
        direction = parameter.get("direction")
        name = parameter["name"]
        if direction in _INPUT_DIRECTIONS:
            input_properties[name] = _parameter_schema(parameter)
            if not parameter.get("optional", False):
                required.append(name)
        if direction in _OUTPUT_DIRECTIONS:
            output_properties[name] = _parameter_schema(parameter)

    return _closed_object(input_properties, required), _closed_object(output_properties)


def _convert_input(value: Any, metadata: dict[str, Any]) -> Any:
    type_name = metadata.get("parameter_type") or metadata.get("field_type", "RFCTYPE_CHAR")
    if metadata.get("direction") == "RFC_TABLES":
        type_name = "RFCTYPE_TABLE"
    type_name = type_name.upper()
    type_description = metadata.get("type_description")

    if type_name == "RFCTYPE_STRUCTURE" and isinstance(value, dict):
        fields = {field["name"]: field for field in getattr(type_description, "fields", [])}
        return {key: _convert_input(item, fields[key]) for key, item in value.items()}
    if type_name == "RFCTYPE_TABLE" and isinstance(value, list):
        fields = {field["name"]: field for field in getattr(type_description, "fields", [])}
        return [
            {key: _convert_input(item, fields[key]) for key, item in row.items()}
            for row in value
        ]
    if type_name in {"RFCTYPE_BYTE", "RFCTYPE_XSTRING"} and isinstance(value, str):
        try:
            return base64.b64decode(value, validate=True)
        except ValueError as exc:
            raise AdapterError("SAP binary values must be valid base64 strings.") from exc
    return value


def _json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    if isinstance(value, time):
        return value.strftime("%H%M%S")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    return value


def _raise_for_return(function_name: str, result: dict[str, Any]) -> None:
    return_value = next((value for key, value in result.items() if key.upper() == "RETURN"), None)
    if return_value is None:
        return
    messages = return_value if isinstance(return_value, list) else [return_value]
    for message in messages:
        if not isinstance(message, dict):
            continue
        message_type = str(message.get("TYPE", "")).upper()
        if message_type not in _ERROR_RETURN_TYPES:
            continue
        code = "".join(
            part for part in (str(message.get("ID", "")), str(message.get("NUMBER", ""))) if part
        )
        text = str(message.get("MESSAGE", "SAP reported an error."))[:500]
        label = f" {code}" if code else ""
        raise AdapterError(f"SAP function '{function_name}' returned {message_type}{label}: {text}")


class SapRfcAdapter(BaseAdapter):
    adapter_type = "sap_rfc"

    def __init__(
        self,
        adapter_id: str,
        settings: SapAdapterSettings,
        connection_factory: ConnectionFactory | None = None,
    ):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._connection_factory = connection_factory or build_connection
        self._tools: dict[str, tuple[SapFunctionSettings, list[dict[str, Any]]]] = {}

    def discover_tools(self) -> list[ToolDefinition]:
        self._tools.clear()
        readable = [function for function in self.settings.functions if not function.write]
        for function in self.settings.functions:
            if function.write:
                logger.warning(
                    "SAP function '%s' is configured as a write and will not be exposed: "
                    "SAP writes are not supported until they can be validated on a live system.",
                    function.name,
                )
        if not readable:
            return []

        connection: SapConnection | None = None
        try:
            connection = self._connection_factory(self.settings)
            tools = []
            for function in readable:
                description = connection.get_function_description(function.name)
                parameters = list(description.parameters)
                input_schema, output_schema = _function_schemas(parameters)
                tool_name = f"{self.adapter_id}_{sap_tool_suffix(function.name)}"
                self._tools[tool_name] = (function, parameters)
                tools.append(
                    ToolDefinition(
                        name=tool_name,
                        description=function.description
                        or f"Call read-only SAP function module {function.name}.",
                        input_schema=input_schema,
                        output_schema=output_schema,
                        metadata={
                            "adapter_type": self.adapter_type,
                            "sap_function": function.name,
                            "side_effect": "read",
                            "write": False,
                            "live_tested": False,
                        },
                    )
                )
            return tools
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(
                f"Could not inspect the allowlisted SAP functions ({type(exc).__name__})."
            ) from exc
        finally:
            self._close_connection(connection)

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        registered = self._tools.get(tool_name)
        if registered is None:
            raise AdapterError(f"Unknown tool '{tool_name}'.")
        function, parameters = registered
        metadata_by_name = {
            parameter["name"]: parameter
            for parameter in parameters
            if parameter.get("direction") in _INPUT_DIRECTIONS
        }
        connection: SapConnection | None = None
        try:
            converted = {
                name: _convert_input(value, metadata_by_name[name])
                for name, value in arguments.items()
            }
            connection = self._connection_factory(self.settings)
            result = connection.call(
                function.name,
                options={"timeout": self.settings.timeout_seconds},
                **converted,
            )
            _raise_for_return(function.name, result)
            return _json_value(result)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(
                f"SAP RFC call '{function.name}' failed ({type(exc).__name__})."
            ) from exc
        finally:
            self._close_connection(connection)

    @staticmethod
    def _close_connection(connection: SapConnection | None) -> None:
        if connection is None:
            return
        try:
            connection.close()
        except Exception as exc:  # pragma: no cover - cleanup must not mask the call result
            logger.warning("Could not close an SAP RFC connection (%s).", type(exc).__name__)
