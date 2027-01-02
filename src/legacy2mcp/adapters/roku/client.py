"""Bounded HTTP and safe XML handling for the Roku ECP query API."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

import requests
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.roku.settings import RokuAdapterSettings

ALLOWED_ENDPOINTS = MappingProxyType({
    "device_info": "/query/device-info",
    "active_app": "/query/active-app",
    "apps": "/query/apps",
    "media_player": "/query/media-player",
})
_CHUNK_SIZE = 8192


def _element_value(element: ET.Element) -> Any:
    """Convert an XML element into a JSON-friendly mapping."""
    result: dict[str, Any] = dict(element.attrib)
    children = list(element)
    value = (element.text or "").strip()
    if not children and not result:
        return value
    if children:
        grouped: dict[str, list[Any]] = {}
        for child in children:
            grouped.setdefault(child.tag, []).append(_element_value(child))
        for tag, values in grouped.items():
            result[tag] = values[0] if len(values) == 1 else values
    if value:
        if result:
            result["text"] = value
        else:
            result["value"] = value
    return result


def _parse(xml: bytes, expected_root: str) -> dict[str, Any]:
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, DefusedXmlException) as exc:
        # defusedxml raises parse errors and explicit security exceptions.
        raise AdapterError("The Roku device returned invalid or unsafe XML.") from exc
    if root.tag != expected_root:
        raise AdapterError("The Roku device returned an unexpected XML document.")
    return {root.tag: _element_value(root)}


def parse_device_info(xml: bytes) -> dict[str, Any]:
    return _parse(xml, "device-info")


def parse_active_app(xml: bytes) -> dict[str, Any]:
    return _parse(xml, "active-app")


def parse_apps(xml: bytes) -> dict[str, Any]:
    return _parse(xml, "apps")


def parse_media_player(xml: bytes) -> dict[str, Any]:
    return _parse(xml, "player")


class RokuECPClient:
    """HTTP client whose public surface contains only the four ECP queries."""

    def __init__(self, settings: RokuAdapterSettings, session: Any | None = None):
        self.settings = settings
        self._session = session if session is not None else requests.Session()
        self._closed = False

    def _get_xml(self, endpoint_name: str) -> bytes:
        # endpoint_name is internal and selected only by dedicated methods below.
        if self._closed:
            raise AdapterError("The Roku device client is closed.")
        path = ALLOWED_ENDPOINTS.get(endpoint_name) if isinstance(endpoint_name, str) else None
        if path is None:
            raise AdapterError("Unknown Roku ECP query endpoint.")
        url = f"http://{self._authority()}{path}"
        try:
            response = self._session.get(
                url,
                timeout=self.settings.timeout_seconds,
                allow_redirects=False,
                stream=True,
            )
        except requests.Timeout as exc:
            raise AdapterError("The Roku device request timed out.") from exc
        except requests.RequestException as exc:
            raise AdapterError("Could not connect to the Roku device.") from exc
        try:
            status = response.status_code
            if 300 <= status < 400:
                raise AdapterError("The Roku device returned a redirect; redirects are not followed.")
            if status != 200:
                raise AdapterError(f"The Roku device returned HTTP {status}.")
            length = response.headers.get("Content-Length")
            if length is not None:
                try:
                    if int(length) < 0:
                        raise ValueError
                except ValueError as exc:
                    raise AdapterError("The Roku device returned an invalid response length.") from exc
                if int(length) > self.settings.max_response_bytes:
                    raise AdapterError("The Roku device response exceeded the configured size limit.")
            body = bytearray()
            try:
                for chunk in response.iter_content(chunk_size=min(_CHUNK_SIZE, self.settings.max_response_bytes + 1)):
                    if not chunk:
                        continue
                    if len(body) + len(chunk) > self.settings.max_response_bytes:
                        raise AdapterError("The Roku device response exceeded the configured size limit.")
                    body.extend(chunk)
            except requests.Timeout as exc:
                raise AdapterError("The Roku device request timed out while reading its response.") from exc
            except requests.RequestException as exc:
                raise AdapterError("Could not read the Roku device response.") from exc
            return bytes(body)
        finally:
            response.close()

    def _authority(self) -> str:
        host = self.settings.host
        if ":" in host:
            host = f"[{host}]"
        return f"{host}:{self.settings.port}"

    def get_device_info(self) -> dict[str, Any]:
        return parse_device_info(self._get_xml("device_info"))

    def get_active_app(self) -> dict[str, Any]:
        return parse_active_app(self._get_xml("active_app"))

    def get_apps(self) -> dict[str, Any]:
        return parse_apps(self._get_xml("apps"))

    def get_media_player(self) -> dict[str, Any]:
        return parse_media_player(self._get_xml("media_player"))

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._session.close()
