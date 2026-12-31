"""OAuth 2.0 client credentials auth for adapters that call HTTP backends."""

from __future__ import annotations

import json
import math
import threading
import time
from typing import Any
from urllib.parse import quote_plus

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.config import OAuth2AuthConfig
from legacy2mcp.security.audit import REDACTED


class OAuth2BearerAuth:
    """Fetches and automatically refreshes OAuth2 bearer tokens via client_credentials."""

    def __init__(self, auth_config: OAuth2AuthConfig):
        self.auth_config = auth_config
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._expires_at: float = 0.0

    def invalidate_token(self) -> None:
        with self._lock:
            self._access_token = None
            self._expires_at = 0.0

    def _fetch_token(self) -> str:
        import requests

        token_url, client_id, client_secret, scope = self.auth_config.resolve_credentials()
        payload = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
        if scope:
            payload["scope"] = scope

        try:
            response = requests.post(
                token_url,
                data=payload,
                timeout=15,
                allow_redirects=False,
            )
        except Exception as exc:
            raise AdapterError(f"OAuth2 token request failed: {exc}") from exc
        if 300 <= response.status_code < 400:
            raise AdapterError(
                f"OAuth2 token endpoint returned an unexpected redirect "
                f"(status {response.status_code})."
            )
        if response.status_code != 200:
            body = response.text or ""
            # Some servers repeat the rejected request in the error.
            for secret in (client_secret, quote_plus(client_secret), json.dumps(client_secret)[1:-1]):
                body = body.replace(secret, REDACTED)
            body_preview = body[:200].strip()
            msg = f"OAuth2 token request failed with status {response.status_code}"
            if body_preview:
                msg += f": {body_preview}"
            raise AdapterError(msg)
        try:
            data = response.json()
        except Exception as exc:
            raise AdapterError(f"OAuth2 token response was not valid JSON: {exc}") from exc

        token = data.get("access_token")
        if not token:
            raise AdapterError("OAuth2 token response missing 'access_token'.")
        if not (str(token).isascii() and str(token).isprintable()):
            # http.client would refuse it with an error that quotes the token.
            raise AdapterError("OAuth2 token response has an 'access_token' that cannot be sent in a header.")

        raw_expires = data.get("expires_in")
        try:
            expires_in = float(raw_expires) if raw_expires is not None else 3600.0
        except (ValueError, TypeError):
            expires_in = 3600.0
        if not math.isfinite(expires_in):
            expires_in = 3600.0
        if expires_in <= 0:
            self._expires_at = 0.0
        else:
            buffer = min(60.0, expires_in / 2.0)
            self._expires_at = time.time() + expires_in - buffer
        self._access_token = str(token)
        return self._access_token

    def get_token(self) -> str:
        with self._lock:
            if self._access_token is None or time.time() >= self._expires_at:
                return self._fetch_token()
            return self._access_token

    def __call__(self, r: Any) -> Any:
        token = self.get_token()
        r.headers["Authorization"] = f"Bearer {token}"
        return r
