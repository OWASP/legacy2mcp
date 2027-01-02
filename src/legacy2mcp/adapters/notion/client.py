"""HTTP client for the Notion REST API (plain `requests`, read-only endpoints)."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.notion.settings import (
    NotionAdapterSettings,
    normalize_notion_id,
)

logger = logging.getLogger("legacy2mcp.notion")

NOTION_API_ORIGIN = "https://api.notion.com"
DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_SECONDS = 0.5
MAX_RETRY_DELAY_SECONDS = 30.0
_RETRYABLE_STATUSES = frozenset({429, 529})


def _api_origin() -> str:
    """Where Notion requests go. Tests monkeypatch this to hit a local Flask server."""
    return NOTION_API_ORIGIN


class _ResponseTooLarge(AdapterError):
    pass


def _safe_id(raw_id: str, label: str) -> str:
    """Normalize a Notion UUID before interpolating it into a URL path."""
    try:
        return normalize_notion_id(raw_id)
    except ValueError:
        raise AdapterError(f"Invalid Notion {label}.") from None


def _parse_retry_after(header: str | None) -> float | None:
    """Parse an HTTP Retry-After header (seconds or HTTP-date) into non-negative seconds."""
    if not header:
        return None
    text = header.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            target = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


class NotionClient:
    """Minimal read-only client for Notion REST endpoints."""

    def __init__(
        self,
        settings: NotionAdapterSettings,
        *,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        max_retry_delay_seconds: float = MAX_RETRY_DELAY_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.settings = settings
        self._max_response_bytes = max_response_bytes
        self._max_retries = max_retries
        self._retry_base_seconds = retry_base_seconds
        self._max_retry_delay_seconds = max_retry_delay_seconds
        self._sleep = sleep
        self._lock = threading.Lock()
        self._session: requests.Session | None = None

    # --- session & URL guard -------------------------------------------------

    def _open_session(self) -> requests.Session:
        try:
            token = self.settings.resolve_token()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        session = requests.Session()
        session.headers["Accept"] = "application/json"
        session.headers["Authorization"] = f"Bearer {token}"
        session.headers["Notion-Version"] = self.settings.notion_version
        session.headers["User-Agent"] = "legacy2mcp"
        return session

    def _get_session(self) -> requests.Session:
        with self._lock:
            if self._session is None:
                self._session = self._open_session()
            return self._session

    def _origin(self) -> str:
        return _api_origin().rstrip("/")

    def _same_origin(self, url: str) -> bool:
        target, home = urlsplit(url), urlsplit(self._origin())
        return (target.scheme, target.netloc.lower()) == (home.scheme, home.netloc.lower())

    # --- error & retry helpers -----------------------------------------------

    def _retry_delay(self, retry_after: str | None, attempt: int) -> float:
        parsed = _parse_retry_after(retry_after)
        if parsed is None:
            parsed = self._retry_base_seconds * (2**attempt)
        return min(parsed, self._max_retry_delay_seconds)

    def _http_error(self, status: int) -> AdapterError:
        # Upstream response bodies are external text and are not repeated here.
        if status in (401, 403):
            return AdapterError(
                f"The Notion API refused this request (HTTP {status}). Check that the token "
                f"in environment variable '{self.settings.token_env}' is valid and has read "
                "access to the allowlisted pages and databases."
            )
        if status == 404:
            return AdapterError(
                "Resource not found or not shared with this Notion integration (HTTP 404)."
            )
        if status == 429:
            return AdapterError(
                "The Notion API is rate limiting requests (HTTP 429). Try again later."
            )
        if status == 529:
            return AdapterError(
                "The Notion API is temporarily unavailable or overloaded (HTTP 529). "
                "Try again later."
            )
        if 300 <= status < 400:
            return AdapterError(
                f"The Notion API answered with a redirect (HTTP {status}), which is not followed."
            )
        return AdapterError(f"The Notion API answered HTTP {status}.")

    # --- core request --------------------------------------------------------

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: Sequence[tuple[str, str]] | dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send one request to the Notion origin and return the parsed JSON object."""
        session = self._get_session()
        url = f"{self._origin()}{path}"
        if not self._same_origin(url):
            raise AdapterError("Refusing to request a URL outside the Notion API origin.")

        body = bytearray()
        for attempt in range(self._max_retries + 1):
            delay: float | None = None
            status = 0
            try:
                with session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=self.settings.timeout_seconds,
                    stream=True,
                    allow_redirects=False,
                ) as response:
                    status = response.status_code
                    if status in _RETRYABLE_STATUSES:
                        if attempt >= self._max_retries:
                            raise self._http_error(status)
                        delay = self._retry_delay(response.headers.get("Retry-After"), attempt)
                    elif status != 200:
                        raise self._http_error(status)
                    else:
                        body.clear()
                        for chunk in response.iter_content(chunk_size=64 * 1024):
                            body.extend(chunk)
                            if len(body) > self._max_response_bytes:
                                raise _ResponseTooLarge(
                                    "The Notion API response exceeded max_response_bytes "
                                    f"({self._max_response_bytes})."
                                )
                        break
            except requests.RequestException as exc:
                # Exception type only: message text could include request details.
                raise AdapterError(
                    f"Could not reach the Notion API ({type(exc).__name__})."
                ) from None

            if delay is not None:
                logger.warning(
                    "Notion API returned HTTP %d on attempt %d/%d; retrying in %.2fs.",
                    status,
                    attempt + 1,
                    self._max_retries + 1,
                    delay,
                )
                self._sleep(delay)

        try:
            data = json.loads(body)
        except ValueError:
            raise AdapterError("The Notion API answered with invalid JSON.") from None
        if not isinstance(data, dict):
            raise AdapterError("The Notion API answered with an unexpected JSON shape.")
        return data

    # --- read-only endpoints -------------------------------------------------

    def search(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Search workspace content visible to the integration (`POST /v1/search`)."""
        return self.request_json("POST", "/v1/search", json_body=payload)

    def get_database(self, database_id: str) -> dict[str, Any]:
        """Fetch database metadata, including its `data_sources` (`GET /v1/databases/{id}`)."""
        db_id = quote(_safe_id(database_id, "database ID"), safe="")
        return self.request_json("GET", f"/v1/databases/{db_id}")

    def get_data_source(self, data_source_id: str) -> dict[str, Any]:
        """Fetch a data source's live schema (`GET /v1/data_sources/{id}`)."""
        ds_id = quote(_safe_id(data_source_id, "data source ID"), safe="")
        return self.request_json("GET", f"/v1/data_sources/{ds_id}")

    def query_data_source(
        self,
        data_source_id: str,
        payload: dict[str, Any],
        *,
        filter_properties: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Query a data source (`POST /v1/data_sources/{id}/query`).

        `filter_properties` is sent as repeated query parameters so non-title
        fields are returned cleanly on Notion API 2026-12-01.
        """
        ds_id = quote(_safe_id(data_source_id, "data source ID"), safe="")
        params: list[tuple[str, str]] | None = None
        if filter_properties:
            params = [("filter_properties", prop_id) for prop_id in filter_properties]
        return self.request_json(
            "POST",
            f"/v1/data_sources/{ds_id}/query",
            params=params,
            json_body=payload,
        )

    def get_page(self, page_id: str) -> dict[str, Any]:
        """Fetch page metadata and parent chain (`GET /v1/pages/{id}`)."""
        pid = quote(_safe_id(page_id, "page ID"), safe="")
        return self.request_json("GET", f"/v1/pages/{pid}")

    def get_page_markdown(self, page_id: str) -> dict[str, Any]:
        """Fetch page content as Markdown (`GET /v1/pages/{id}/markdown`)."""
        pid = quote(_safe_id(page_id, "page ID"), safe="")
        return self.request_json("GET", f"/v1/pages/{pid}/markdown")

    def get_block(self, block_id: str) -> dict[str, Any]:
        """Fetch block metadata for parent-chain resolution (`GET /v1/blocks/{id}`)."""
        bid = quote(_safe_id(block_id, "block ID"), safe="")
        return self.request_json("GET", f"/v1/blocks/{bid}")

    def close(self) -> None:
        with self._lock:
            if self._session is not None:
                self._session.close()
                self._session = None
