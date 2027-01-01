"""Read-only Oura Ring adapter using the official Oura API v2."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any

import requests

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.oura.settings import OuraAdapterSettings

_BASE_URL = "https://api.ouraring.com/v2/usercollection"
_USER_AGENT = "legacy2mcp Oura adapter"


class OuraAdapter(BaseAdapter):
    """Expose read-only Oura API v2 endpoints as MCP tools."""

    adapter_type = "oura"

    _ENDPOINTS = {
        "daily_sleep": "daily_sleep",
        "daily_readiness": "daily_readiness",
        "daily_activity": "daily_activity",
        "heart_rate": "heartrate",
        "workouts": "workout",
        "personal_info": "personal_info",
    }

    def __init__(self, adapter_id: str, settings: OuraAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.session = requests.Session()

    def _tool_name(self, name: str) -> str:
        return f"{self.adapter_id}_{name}"

    def discover_tools(self) -> list[ToolDefinition]:
        """Return the six supported read-only Oura tools."""

        tools: list[ToolDefinition] = []

        date_range_schema = {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "format": "date",
                    "description": "First date to retrieve, in YYYY-MM-DD format.",
                },
                "end_date": {
                    "type": "string",
                    "format": "date",
                    "description": "Last date to retrieve, in YYYY-MM-DD format.",
                },
            },
            "additionalProperties": False,
        }

        for name in (
            "daily_sleep",
            "daily_readiness",
            "daily_activity",
            "workouts",
        ):
            tools.append(
                ToolDefinition(
                    name=self._tool_name(name),
                    description=(
                        f"Read Oura {name.replace('_', ' ')} records from the "
                        "official Oura API v2. This tool is read-only. "
                        "Optional date range uses YYYY-MM-DD."
                    ),
                    input_schema=date_range_schema,
                    metadata={
                        "adapter_type": "oura",
                        "adapter_id": self.adapter_id,
                        "side_effect": "read",
                        "write": False,
                        "confidence": "high",
                    },
                )
            )

        tools.append(
            ToolDefinition(
                name=self._tool_name("heart_rate"),
                description=(
                    "Read Oura heart-rate samples for a required datetime range. "
                    "Use ISO 8601 datetimes with timezone information. "
                    "This tool is read-only."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "start_datetime": {
                            "type": "string",
                            "format": "date-time",
                            "description": "Start datetime, including timezone.",
                        },
                        "end_datetime": {
                            "type": "string",
                            "format": "date-time",
                            "description": "End datetime, including timezone.",
                        },
                    },
                    "required": ["start_datetime", "end_datetime"],
                    "additionalProperties": False,
                },
                metadata={
                    "adapter_type": "oura",
                    "adapter_id": self.adapter_id,
                    "side_effect": "read",
                    "write": False,
                    "confidence": "high",
                },
            )
        )

        tools.append(
            ToolDefinition(
                name=self._tool_name("personal_info"),
                description=(
                    "Read the authenticated user's Oura personal information "
                    "from the official API v2. This tool is read-only."
                ),
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                metadata={
                    "adapter_type": "oura",
                    "adapter_id": self.adapter_id,
                    "side_effect": "read",
                    "write": False,
                    "confidence": "high",
                },
            )
        )

        return tools

    @staticmethod
    def _validate_date(value: str, argument_name: str) -> str:
        if not isinstance(value, str):
            raise AdapterError(f"{argument_name} must be a valid YYYY-MM-DD date.")

        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise AdapterError(f"{argument_name} must be a valid YYYY-MM-DD date.") from None

        if parsed.isoformat() != value:
            raise AdapterError(f"{argument_name} must use YYYY-MM-DD format.")

        return value

    @staticmethod
    def _validate_datetime(value: str, argument_name: str) -> str:
        if not isinstance(value, str):
            raise AdapterError(f"{argument_name} must be a valid ISO 8601 datetime.")

        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise AdapterError(f"{argument_name} must be a valid ISO 8601 datetime.") from None

        if parsed.tzinfo is None:
            raise AdapterError(f"{argument_name} must include timezone information.")

        return value

    def _request_headers(self) -> dict[str, str]:
        try:
            token = self.settings.resolve_token()
        except ValueError as exc:
            raise AdapterError(str(exc)) from None

        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }

    def _get_records(
        self,
        endpoint: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Retrieve paginated records without exposing pagination tokens."""

        headers = self._request_headers()
        records: list[Any] = []
        next_token: str | None = None
        truncated = False

        for page_number in range(self.settings.max_pages):
            page_params = dict(params)

            if next_token:
                page_params["next_token"] = next_token

            try:
                response = self.session.get(
                    f"{_BASE_URL}/{endpoint}",
                    headers=headers,
                    params=page_params,
                    timeout=self.settings.timeout_seconds,
                )
                response.raise_for_status()
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else "unknown"
                raise AdapterError(f"Oura API returned HTTP status {status}.") from None
            except requests.RequestException:
                raise AdapterError("Could not connect to the Oura API.") from None

            try:
                payload = response.json()
            except (ValueError, requests.exceptions.JSONDecodeError):
                raise AdapterError("Oura API returned an invalid JSON response.") from None

            if not isinstance(payload, dict):
                raise AdapterError("Oura API returned an unexpected response format.")

            page_data = payload.get("data")
            if not isinstance(page_data, list):
                raise AdapterError("Oura API response did not contain a valid data list.")

            remaining = self.settings.max_records - len(records)
            records.extend(page_data[:remaining])

            next_token = payload.get("next_token")

            if next_token is None:
                break

            if not isinstance(next_token, str) or not next_token.strip():
                raise AdapterError("Oura API returned an invalid pagination token.")

            if len(records) >= self.settings.max_records:
                truncated = True
                break

            if page_number == self.settings.max_pages - 1:
                truncated = True

        return {
            "data": records,
            "truncated": truncated,
        }

    def _get_personal_info(self) -> dict[str, Any]:
        headers = self._request_headers()

        try:
            response = self.session.get(
                f"{_BASE_URL}/personal_info",
                headers=headers,
                timeout=self.settings.timeout_seconds,
            )
            response.raise_for_status()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            raise AdapterError(f"Oura API returned HTTP status {status}.") from None
        except requests.RequestException:
            raise AdapterError("Could not connect to the Oura API.") from None

        try:
            payload = response.json()
        except (ValueError, requests.exceptions.JSONDecodeError):
            raise AdapterError("Oura API returned an invalid JSON response.") from None

        if not isinstance(payload, dict):
            raise AdapterError("Oura API returned an unexpected response format.")

        return payload

    async def invoke(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> Any:
        """Invoke one of the six read-only Oura tools."""

        tool_mapping = {
            self._tool_name(name): endpoint for name, endpoint in self._ENDPOINTS.items()
        }

        if tool_name not in tool_mapping:
            raise AdapterError(f"Unknown Oura tool: {tool_name}")

        endpoint = tool_mapping[tool_name]

        if endpoint == "personal_info":
            if arguments:
                raise AdapterError("oura_personal_info does not accept arguments.")
            return await asyncio.to_thread(self._get_personal_info)

        allowed_arguments = (
            {"start_datetime", "end_datetime"}
            if endpoint == "heartrate"
            else {"start_date", "end_date"}
        )

        unexpected_arguments = set(arguments) - allowed_arguments
        if unexpected_arguments:
            raise AdapterError(
                f"Unexpected arguments for Oura tool: {', '.join(sorted(unexpected_arguments))}."
            )

        params: dict[str, Any] = {}

        if endpoint == "heartrate":
            start = self._validate_datetime(
                arguments.get("start_datetime"),
                "start_datetime",
            )
            end = self._validate_datetime(
                arguments.get("end_datetime"),
                "end_datetime",
            )

            start_dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
            end_dt = datetime.fromisoformat(end.replace("Z", "+00:00"))

            if end_dt <= start_dt:
                raise AdapterError("end_datetime must be later than start_datetime.")

            params["start_datetime"] = start
            params["end_datetime"] = end

        else:
            start = arguments.get("start_date")
            end = arguments.get("end_date")

            if start is not None:
                params["start_date"] = self._validate_date(start, "start_date")

            if end is not None:
                params["end_date"] = self._validate_date(end, "end_date")

            if start and end and end < start:
                raise AdapterError("end_date must not be earlier than start_date.")

        return await asyncio.to_thread(
            self._get_records,
            endpoint,
            params,
        )

    def close(self) -> None:
        """Close the HTTP session."""
        self.session.close()
