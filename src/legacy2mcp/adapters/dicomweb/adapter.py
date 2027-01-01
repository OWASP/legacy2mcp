"""Read-only DICOMweb adapter.

Talks to one DICOMweb (PACS / VNA) base URL over HTTP GET only: QIDO-RS to
search studies, series and instances, and WADO-RS metadata to read instance
tags. Tools (prefixed with the adapter id):
  * `<id>_search_studies(patient_id?, modality?, date_from?, date_to?, accession?, limit?)`
  * `<id>_series(study_uid, limit?)`
  * `<id>_instances(study_uid, series_uid, limit?)`
  * `<id>_metadata(study_uid, series_uid?, limit?)`

Safety model:
  * Read-only: only GET is ever sent. STOW-RS uploads and deletes are not
    implemented, so `allow_write_operations` adds nothing.
  * `return_tags` is the PHI allowlist: only those DICOM tags come back. Pixel
    data (7FE00010), InlineBinary and BulkDataURI are always stripped.
  * Requests go only to `base_url`; redirects are not followed.
  * The bearer token, if configured, comes from `token_env` and is never
    printed, logged or repeated in errors.
  * Bounded: response bytes, items per call and JSON characters per call are
    capped, and a cut result says so.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from typing import Any

import requests

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.dicomweb.settings import (
    DICOMWEB_TOOLS,
    DicomWebAdapterSettings,
    resolve_tag,
)

_UID_PATTERN = r"^[0-9]+(?:\.[0-9]+)*$"
_UID_RE = re.compile(_UID_PATTERN)
_DATE_PATTERN = r"^\d{8}$"
_MODALITY_PATTERN = r"^[A-Za-z0-9]{1,16}$"

_STUDY_UID_TAG = "0020000D"
_SERIES_UID_TAG = "0020000E"
_SOP_UID_TAG = "00080018"
_PIXEL_DATA_TAG = "7FE00010"
_BULK_KEYS = ("InlineBinary", "BulkDataURI", "DataFragment")
_RESPONSE_CONTENT_TYPES = ("application/dicom+json", "application/json")

# Arguments whose values may appear in the audit log; everything else on the
# tool (notably patient_id and accession) is redacted.
_AUDIT_LOGGABLE: dict[str, list[str]] = {
    "search_studies": ["modality", "date_from", "date_to", "limit"],
    "series": ["study_uid", "limit"],
    "instances": ["study_uid", "series_uid", "limit"],
    "metadata": ["study_uid", "series_uid", "limit"],
}


class DicomWebAdapter(BaseAdapter):
    """Read-only access to one DICOMweb server."""

    adapter_type = "dicomweb"

    def __init__(self, adapter_id: str, settings: DicomWebAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._lock = threading.Lock()
        self._session: requests.Session | None = None
        self._tools: dict[str, str] = {}
        self._tag_specs: list[tuple[str, str]] = [resolve_tag(name) for name in settings.return_tags]

    # --- tools -----------------------------------------------------------------

    def _limit_schema(self) -> dict[str, Any]:
        return {
            "type": "integer",
            "minimum": 1,
            "maximum": self.settings.max_results,
            "description": f"How many results to return (default and most: {self.settings.max_results}).",
        }

    def _schemas(self) -> dict[str, tuple[str, dict[str, Any]]]:
        uid = {
            "type": "string",
            "pattern": _UID_PATTERN,
            "maxLength": 64,
            "description": "A DICOM UID (digits and dots).",
        }
        return {
            "search_studies": (
                "Search imaging studies on this DICOMweb PACS (QIDO-RS). All filters are optional; "
                "only the tags allowed by return_tags come back, never pixel data.",
                {
                    "patient_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "Patient ID (PatientID) to match.",
                    },
                    "modality": {
                        "type": "string",
                        "pattern": _MODALITY_PATTERN,
                        "description": "Modality code, e.g. MR or CT (ModalitiesInStudy).",
                    },
                    "date_from": {
                        "type": "string",
                        "pattern": _DATE_PATTERN,
                        "description": "Earliest StudyDate, as YYYYMMDD (inclusive).",
                    },
                    "date_to": {
                        "type": "string",
                        "pattern": _DATE_PATTERN,
                        "description": "Latest StudyDate, as YYYYMMDD (inclusive).",
                    },
                    "accession": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 64,
                        "description": "Accession number (AccessionNumber) to match.",
                    },
                    "limit": self._limit_schema(),
                },
            ),
            "series": (
                "List the series in one study (QIDO-RS). Use a study_uid returned by search_studies.",
                {
                    "study_uid": {**uid, "description": "StudyInstanceUID of the study."},
                    "limit": self._limit_schema(),
                },
            ),
            "instances": (
                "List the instances in one series (QIDO-RS). Use UIDs returned by the study and series tools.",
                {
                    "study_uid": {**uid, "description": "StudyInstanceUID of the study."},
                    "series_uid": {**uid, "description": "SeriesInstanceUID of the series."},
                    "limit": self._limit_schema(),
                },
            ),
            "metadata": (
                "Read the DICOM metadata of a study or one of its series (WADO-RS metadata), "
                "filtered to return_tags and with pixel data stripped.",
                {
                    "study_uid": {**uid, "description": "StudyInstanceUID of the study."},
                    "series_uid": {**uid, "description": "Optional SeriesInstanceUID to narrow to one series."},
                    "limit": self._limit_schema(),
                },
            ),
        }

    def discover_tools(self) -> list[ToolDefinition]:
        required = {
            "search_studies": [],
            "series": ["study_uid"],
            "instances": ["study_uid", "series_uid"],
            "metadata": ["study_uid"],
        }
        schemas = self._schemas()
        tools: list[ToolDefinition] = []
        self._tools = {}
        for operation in DICOMWEB_TOOLS:
            description, properties = schemas[operation]
            name = f"{self.adapter_id}_{operation}"
            self._tools[name] = operation
            tools.append(
                ToolDefinition(
                    name=name,
                    description=f"{description} (DICOMweb server {self.settings.base_url}, read-only.)",
                    input_schema={
                        "type": "object",
                        "properties": properties,
                        "required": required[operation],
                        "additionalProperties": False,
                    },
                    metadata={
                        "adapter_type": self.adapter_type,
                        "side_effect": "read",
                        "confidence": "high",
                        "audit_log_arguments": _AUDIT_LOGGABLE[operation],
                    },
                )
            )
        return tools

    # --- talking to the server -------------------------------------------------

    def _open_session(self) -> requests.Session:
        try:
            token = self.settings.resolve_token()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        session = requests.Session()
        session.headers["Accept"] = "application/dicom+json, application/json"
        session.headers["User-Agent"] = "legacy2mcp"
        if token:
            session.headers["Authorization"] = f"Bearer {token}"
        return session

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> list[Any]:
        """GET one DICOMweb resource and return its parsed JSON list."""
        with self._lock:
            if self._session is None:
                self._session = self._open_session()
            session = self._session
        url = self.settings.base_url + path
        body = bytearray()
        try:
            with session.get(
                url,
                params=params,
                timeout=self.settings.timeout_seconds,
                stream=True,
                allow_redirects=False,
            ) as response:
                status = response.status_code
                if status == 204:
                    return []
                if status != 200:
                    raise self._http_error(status)
                content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if content_type not in _RESPONSE_CONTENT_TYPES:
                    raise AdapterError(
                        "The DICOMweb server answered with something that isn't DICOM JSON "
                        f"(Content-Type '{content_type or 'missing'}')."
                    )
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    body.extend(chunk)
                    if len(body) > self.settings.max_response_bytes:
                        raise AdapterError(
                            f"The server's answer is over max_response_bytes ({self.settings.max_response_bytes})."
                        )
        except requests.RequestException as exc:
            # Only the type: a message could repeat the URL and its query.
            raise AdapterError(f"Could not reach the DICOMweb server ({type(exc).__name__}).") from None
        if not body:
            return []
        try:
            data = json.loads(body)
        except ValueError:
            raise AdapterError("The DICOMweb server answered with something that isn't JSON.") from None
        if not isinstance(data, list):
            raise AdapterError("The DICOMweb server answered with something that isn't a DICOM JSON list.")
        return data

    def _http_error(self, status: int) -> AdapterError:
        # The server's own body is not repeated: it is outside text.
        if status in (401, 403):
            if self.settings.token_env is None:
                return AdapterError(
                    f"The DICOMweb server refused this (HTTP {status}). If the PACS needs a bearer token, set "
                    "token_env to the name of an environment variable that holds one."
                )
            return AdapterError(
                f"The DICOMweb server refused this (HTTP {status}). Check that the token in environment "
                f"variable '{self.settings.token_env}' is valid and can read this PACS."
            )
        if status == 404:
            return AdapterError("Not found on this DICOMweb server.")
        if status == 429:
            return AdapterError("The DICOMweb server is rate limiting requests. Try again later.")
        if 300 <= status < 400:
            return AdapterError(
                f"The DICOMweb server answered with a redirect (HTTP {status}), which is not followed."
            )
        return AdapterError(f"The DICOMweb server answered HTTP {status}.")

    # --- shaping what comes back ----------------------------------------------

    @staticmethod
    def _uid(value: Any, name: str) -> str:
        if not isinstance(value, str) or len(value) > 64 or not _UID_RE.fullmatch(value):
            raise AdapterError(f"'{name}' must be a DICOM UID (digits and dots only).")
        return value

    @staticmethod
    def _scrub(value: Any) -> Any:
        if isinstance(value, dict):
            if any(key in value for key in _BULK_KEYS):
                return None
            if value and set(value) <= {"Alphabetic", "Ideographic", "Phonetic"}:
                return value.get("Alphabetic") or next(
                    (component for component in value.values() if isinstance(component, str)), None
                )
            return {key: DicomWebAdapter._scrub(item) for key, item in value.items() if key not in _BULK_KEYS}
        if isinstance(value, list):
            return [DicomWebAdapter._scrub(item) for item in value]
        return value

    @classmethod
    def _flatten_entry(cls, entry: Any) -> Any:
        """One DICOM JSON tag entry -> plain scalar/list, with bulk data removed."""
        if not isinstance(entry, dict) or any(key in entry for key in _BULK_KEYS):
            return None
        values = entry.get("Value")
        if values is None:
            return None
        if not isinstance(values, list):
            return cls._scrub(values)
        if not values:
            return None
        cleaned = [cls._scrub(value) for value in values]
        if len(cleaned) == 1:
            return cleaned[0]
        return cleaned

    def _raw_uid(self, dataset: dict[str, Any], tag: str) -> str | None:
        entry = dataset.get(tag)
        if not isinstance(entry, dict):
            return None
        values = entry.get("Value")
        if isinstance(values, list) and values and isinstance(values[0], str):
            return values[0]
        return None

    def _tags(self, dataset: dict[str, Any]) -> dict[str, Any]:
        tags: dict[str, Any] = {}
        for tag, key in self._tag_specs:
            if tag == _PIXEL_DATA_TAG:
                continue
            entry = dataset.get(tag)
            if entry is None and tag == "00080060" and "00080061" in dataset:
                # QIDO-RS study results carry ModalitiesInStudy where series and
                # instance results carry Modality; let Modality fall back to it.
                entry = dataset["00080061"]
            if entry is not None:
                tags[key] = self._flatten_entry(entry)
        return tags

    def _shape_study(self, dataset: dict[str, Any]) -> dict[str, Any]:
        return {"study_uid": self._raw_uid(dataset, _STUDY_UID_TAG), "tags": self._tags(dataset)}

    def _shape_series(self, dataset: dict[str, Any], fallback_study: str) -> dict[str, Any]:
        return {
            "study_uid": self._raw_uid(dataset, _STUDY_UID_TAG) or fallback_study,
            "series_uid": self._raw_uid(dataset, _SERIES_UID_TAG),
            "tags": self._tags(dataset),
        }

    def _shape_instance(
        self, dataset: dict[str, Any], fallback_study: str, fallback_series: str | None
    ) -> dict[str, Any]:
        return {
            "study_uid": self._raw_uid(dataset, _STUDY_UID_TAG) or fallback_study,
            "series_uid": self._raw_uid(dataset, _SERIES_UID_TAG) or fallback_series,
            "sop_instance_uid": self._raw_uid(dataset, _SOP_UID_TAG),
            "tags": self._tags(dataset),
        }

    def _result(self, results: list[dict[str, Any]], truncated: bool) -> dict[str, Any]:
        """Build the result, dropping whole items from the end until the JSON fits max_output_chars."""
        result: dict[str, Any] = {"results": results, "truncated": truncated}
        limit = self.settings.max_output_chars

        def too_big() -> bool:
            return len(json.dumps(result, ensure_ascii=False)) > limit

        while result["results"] and too_big():
            result["results"].pop()
            result["truncated"] = True
        result["count"] = len(result["results"])
        if result["truncated"]:
            result["note"] = (
                "There were more results than this call returns (limit / max_results / max_output_chars). "
                "Ask for fewer, or narrow the query."
            )
        while result["results"] and too_big():
            result["results"].pop()
            result["count"] = len(result["results"])
        return result

    # --- operations ------------------------------------------------------------

    def _limit(self, arguments: dict[str, Any]) -> int:
        return min(int(arguments.get("limit", self.settings.max_results)), self.settings.max_results)

    def _qido(
        self, path: str, params: dict[str, Any], limit: int, shaper: Any
    ) -> dict[str, Any]:
        query = {**params, "limit": limit + 1}
        data = self._get_json(path, query)
        shaped = [shaper(item) for item in data if isinstance(item, dict)]
        truncated = len(shaped) > limit
        return self._result(shaped[:limit], truncated)

    def _search_studies(self, arguments: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if arguments.get("patient_id"):
            params["PatientID"] = str(arguments["patient_id"])
        if arguments.get("modality"):
            params["ModalitiesInStudy"] = str(arguments["modality"]).upper()
        date_from = arguments.get("date_from")
        date_to = arguments.get("date_to")
        if date_from and date_to:
            params["StudyDate"] = f"{date_from}-{date_to}"
        elif date_from:
            params["StudyDate"] = f"{date_from}-"
        elif date_to:
            params["StudyDate"] = f"-{date_to}"
        if arguments.get("accession"):
            params["AccessionNumber"] = str(arguments["accession"])
        return self._qido("/studies", params, self._limit(arguments), self._shape_study)

    def _series(self, arguments: dict[str, Any]) -> dict[str, Any]:
        study_uid = self._uid(arguments.get("study_uid"), "study_uid")
        return self._qido(
            f"/studies/{study_uid}/series",
            {},
            self._limit(arguments),
            lambda dataset: self._shape_series(dataset, study_uid),
        )

    def _instances(self, arguments: dict[str, Any]) -> dict[str, Any]:
        study_uid = self._uid(arguments.get("study_uid"), "study_uid")
        series_uid = self._uid(arguments.get("series_uid"), "series_uid")
        return self._qido(
            f"/studies/{study_uid}/series/{series_uid}/instances",
            {},
            self._limit(arguments),
            lambda dataset: self._shape_instance(dataset, study_uid, series_uid),
        )

    def _metadata(self, arguments: dict[str, Any]) -> dict[str, Any]:
        study_uid = self._uid(arguments.get("study_uid"), "study_uid")
        series_uid = arguments.get("series_uid")
        if series_uid is not None:
            series_uid = self._uid(series_uid, "series_uid")
            path = f"/studies/{study_uid}/series/{series_uid}/metadata"
        else:
            path = f"/studies/{study_uid}/metadata"
        limit = self._limit(arguments)
        data = self._get_json(path)
        shaped = [
            self._shape_instance(item, study_uid, series_uid) for item in data if isinstance(item, dict)
        ]
        truncated = len(shaped) > limit
        return self._result(shaped[:limit], truncated)

    def _run(self, operation: str, arguments: dict[str, Any]) -> Any:
        if operation == "search_studies":
            return self._search_studies(arguments)
        if operation == "series":
            return self._series(arguments)
        if operation == "instances":
            return self._instances(arguments)
        if operation == "metadata":
            return self._metadata(arguments)
        raise AdapterError(f"Unknown operation '{operation}'.")  # pragma: no cover

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if not self._tools:
            self.discover_tools()
        operation = self._tools.get(tool_name)
        if operation is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        return await asyncio.to_thread(self._run, operation, arguments)

    def close(self) -> None:
        with self._lock:
            if self._session is not None:
                self._session.close()
                self._session = None
