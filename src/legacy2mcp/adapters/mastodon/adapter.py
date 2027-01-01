"""Read-only Mastodon adapter.

Talks to one Mastodon server (or another fediverse server with the Mastodon
client API, such as GoToSocial, Pleroma or Akkoma) over plain REST.

Tools (each can be left out with `tools:` in the config):
  * `<id>_search(query, type?, limit?)` -- accounts, posts and hashtags.
  * `<id>_account(acct)` -- one account's public profile.
  * `<id>_account_statuses(acct, limit?)` -- an account's recent posts.
  * `<id>_status_context(id)` -- a post with the thread around it.
  * `<id>_public_timeline(local?, limit?)` -- the server's public timeline.
  * `<id>_tag_timeline(tag, limit?)` -- recent posts with a hashtag.

Safety model:
  * Read-only: there are no write tools at all. Posting, boosting, following
    and DMs are not implemented; they should wait for a confirmation step.
  * The server is `instance:` in the config. The model never picks a URL:
    every request goes to that origin, and a `Link: rel="next"` that points
    anywhere else is not followed. Redirects are not followed either.
  * The access token, if any, comes from the environment variable named by
    `token_env` and is only ever sent to that origin.
  * Bounded: each HTTP response is capped at `max_response_bytes`, each post
    and bio at `max_chars`, each call at `max_results` items and
    `max_output_chars` characters of JSON. A cut result says so.
  * Post and bio HTML becomes plain text (`legacy2mcp.htmltext`), and a
    content warning stays in its own `content_warning` field.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import MastodonAdapterSettings
from legacy2mcp.htmltext import html_to_text

logger = logging.getLogger("legacy2mcp.mastodon")

# Mastodon returns at most this many items per page.
PAGE_SIZE = 40

_ACCT_PATTERN = r"^@?[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}(@[A-Za-z0-9.-]{1,253})?$"
_ID_PATTERN = r"^[A-Za-z0-9]{1,64}$"
_TAG_PATTERN = r"^#?[^\s#/?&%\\]{1,100}$"

_NEEDS_TOKEN = (
    "This server only answers that with an access token. Create a read-only token on the server and put the "
    "name of an environment variable holding it in token_env."
)


def _api_origin(instance: str) -> str:
    """Where requests go. Only tests change this, to point at a local fake server."""
    return instance


class _ResponseTooLarge(AdapterError):
    pass


class MastodonAdapter(BaseAdapter):
    """Read-only access to one Mastodon server's public data."""

    adapter_type = "mastodon"

    def __init__(self, adapter_id: str, settings: MastodonAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._lock = threading.Lock()
        self._session: requests.Session | None = None
        self._tools: dict[str, str] = {}

    # --- tools -----------------------------------------------------------------

    def _limit_schema(self) -> dict[str, Any]:
        return {
            "type": "integer",
            "minimum": 1,
            "maximum": self.settings.max_results,
            "description": f"How many items to return (default and most: {self.settings.max_results}).",
        }

    def _schemas(self) -> dict[str, tuple[str, dict[str, Any]]]:
        acct = {
            "type": "string",
            "pattern": _ACCT_PATTERN,
            "description": "The account, as user (on this server) or user@other.server.",
        }
        search_limit = {**self._limit_schema(), "maximum": min(PAGE_SIZE, self.settings.max_results)}
        search_limit["description"] = (
            f"How many of each kind to return (default and most: {search_limit['maximum']})."
        )
        return {
            "search": (
                "Search this server for accounts, posts and hashtags. Without an access token many servers "
                "return no posts from search.",
                {
                    "query": {"type": "string", "minLength": 1, "maxLength": 500},
                    "type": {"type": "string", "enum": ["accounts", "statuses", "hashtags"]},
                    "limit": search_limit,
                },
            ),
            "account": ("One account's public profile.", {"acct": acct}),
            "account_statuses": (
                "An account's most recent public posts, newest first.",
                {"acct": acct, "limit": self._limit_schema()},
            ),
            "status_context": (
                "One post with the posts above it in its thread and the replies below it.",
                {"id": {"type": "string", "pattern": _ID_PATTERN, "description": "The post's id."}},
            ),
            "public_timeline": (
                "The server's public timeline, newest first. Some servers refuse this without an access token.",
                {
                    "local": {"type": "boolean", "description": "Only posts from this server's own accounts."},
                    "limit": self._limit_schema(),
                },
            ),
            "tag_timeline": (
                "Recent public posts with a hashtag, newest first.",
                {
                    "tag": {"type": "string", "pattern": _TAG_PATTERN, "description": "The hashtag, with or without #."},
                    "limit": self._limit_schema(),
                },
            ),
        }

    def discover_tools(self) -> list[ToolDefinition]:
        required = {
            "search": ["query"],
            "account": ["acct"],
            "account_statuses": ["acct"],
            "status_context": ["id"],
        }
        schemas = self._schemas()
        tools: list[ToolDefinition] = []
        self._tools = {}
        for operation in self.settings.tools:
            description, properties = schemas[operation]
            name = f"{self.adapter_id}_{operation}"
            self._tools[name] = operation
            tools.append(
                ToolDefinition(
                    name=name,
                    description=f"{description} (Mastodon server {self.settings.instance}, read-only.)",
                    input_schema={
                        "type": "object",
                        "properties": properties,
                        "required": required.get(operation, []),
                        "additionalProperties": False,
                    },
                    metadata={"adapter_type": self.adapter_type, "side_effect": "read", "confidence": "high"},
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
        session.headers["Accept"] = "application/json"
        session.headers["User-Agent"] = "legacy2mcp"
        if token:
            session.headers["Authorization"] = f"Bearer {token}"
        return session

    def _origin(self) -> str:
        return _api_origin(self.settings.instance)

    def _same_origin(self, url: str) -> bool:
        target, home = urlsplit(url), urlsplit(self._origin())
        return (target.scheme, target.netloc.lower()) == (home.scheme, home.netloc.lower())

    def _get(self, path_or_url: str, params: dict[str, Any] | None = None) -> tuple[Any, str | None]:
        """GET one page. Returns the parsed JSON and the next page's URL, if any."""
        with self._lock:
            if self._session is None:
                self._session = self._open_session()
            session = self._session
        url = path_or_url if path_or_url.startswith(("http://", "https://")) else self._origin() + path_or_url
        if not self._same_origin(url):  # pragma: no cover - callers check first
            raise AdapterError("Refusing to request a URL on another server.")
        body = bytearray()
        try:
            with session.get(
                url, params=params, timeout=self.settings.timeout_seconds, stream=True, allow_redirects=False
            ) as response:
                if response.status_code != 200:
                    raise self._http_error(response.status_code)
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    body.extend(chunk)
                    if len(body) > self.settings.max_response_bytes:
                        raise _ResponseTooLarge(
                            f"The server's answer is over max_response_bytes ({self.settings.max_response_bytes})."
                        )
                next_url = response.links.get("next", {}).get("url")
        except requests.RequestException as exc:
            # The type only: a message could repeat the URL with its query.
            raise AdapterError(
                f"Could not reach the Mastodon server {self.settings.instance} ({type(exc).__name__})."
            ) from None
        try:
            data = json.loads(body)
        except ValueError:
            raise AdapterError("The Mastodon server answered with something that isn't JSON.") from None
        if next_url and not self._same_origin(next_url):
            logger.warning("Not following a next-page link to another server on adapter '%s'.", self.adapter_id)
            next_url = None
        return data, next_url

    def _http_error(self, status: int) -> AdapterError:
        # The server's own message is not repeated: it is outside text.
        if status in (401, 403):
            if self.settings.token_env is None:
                return AdapterError(f"The Mastodon server refused this (HTTP {status}). {_NEEDS_TOKEN}")
            return AdapterError(
                f"The Mastodon server refused this (HTTP {status}). Check that the token in environment variable "
                f"'{self.settings.token_env}' is valid and has the read scope."
            )
        if status == 404:
            return AdapterError("Not found on this Mastodon server.")
        if status == 422 and self.settings.token_env is None:
            return AdapterError(f"The Mastodon server refused this (HTTP 422). {_NEEDS_TOKEN}")
        if status == 429:
            return AdapterError("The Mastodon server is rate limiting requests. Try again later.")
        if 300 <= status < 400:
            return AdapterError(f"The Mastodon server answered with a redirect (HTTP {status}), which is not followed.")
        return AdapterError(f"The Mastodon server answered HTTP {status}.")

    def _pages(self, path: str, params: dict[str, Any], limit: int) -> tuple[list[Any], bool]:
        """Items from `path` and the pages after it, up to `limit`. Also whether more were left."""
        items: list[Any] = []
        url: str | None = path
        query: dict[str, Any] | None = {**params, "limit": min(PAGE_SIZE, limit)}
        while url is not None:
            data, url = self._get(url, query)
            query = None  # a next link carries its own query
            if not isinstance(data, list):
                raise AdapterError("The Mastodon server answered with something that isn't a list of posts.")
            items.extend(data)
            if len(items) >= limit or not data:
                break
        more = len(items) > limit or (url is not None and len(items) >= limit)
        return items[:limit], more

    # --- shaping what comes back ------------------------------------------------

    def _text(self, html: Any) -> tuple[str, bool]:
        text = html_to_text(html) if isinstance(html, str) and html else ""
        if len(text) > self.settings.max_chars:
            return text[: self.settings.max_chars], True
        return text, False

    def _account(self, account: Any) -> dict[str, Any]:
        if not isinstance(account, dict):
            return {}
        note, cut = self._text(account.get("note"))
        shaped = {
            "id": account.get("id"),
            "acct": account.get("acct"),
            "display_name": account.get("display_name"),
            "url": account.get("url"),
            "note": note,
            "bot": account.get("bot"),
            "locked": account.get("locked"),
            "created_at": account.get("created_at"),
            "followers_count": account.get("followers_count"),
            "following_count": account.get("following_count"),
            "statuses_count": account.get("statuses_count"),
        }
        if cut:
            shaped["note_truncated"] = True
        return shaped

    def _status(self, status: Any, *, nested: bool = False) -> dict[str, Any]:
        if not isinstance(status, dict):
            return {}
        account = status.get("account") if isinstance(status.get("account"), dict) else {}
        content, cut = self._text(status.get("content"))
        shaped: dict[str, Any] = {
            "id": status.get("id"),
            "url": status.get("url") or status.get("uri"),
            "created_at": status.get("created_at"),
            "account": account.get("acct"),
            # Never folded into `content`, so a reader always sees it before the post.
            "content_warning": status.get("spoiler_text") or None,
            "content": content,
            "sensitive": bool(status.get("sensitive")),
            "language": status.get("language"),
            "in_reply_to_id": status.get("in_reply_to_id"),
            "replies_count": status.get("replies_count"),
            "reblogs_count": status.get("reblogs_count"),
            "favourites_count": status.get("favourites_count"),
            "media": [
                {"type": m.get("type"), "url": m.get("url"), "description": m.get("description")}
                for m in status.get("media_attachments") or []
                if isinstance(m, dict)
            ],
        }
        if cut:
            shaped["content_truncated"] = True
        if not nested and isinstance(status.get("reblog"), dict):
            shaped["boost_of"] = self._status(status["reblog"], nested=True)
        return shaped

    def _hashtag(self, tag: Any) -> dict[str, Any]:
        return {"name": tag.get("name"), "url": tag.get("url")} if isinstance(tag, dict) else {}

    def _fit(self, result: dict[str, Any], key: str) -> dict[str, Any]:
        """Drop whole items from the end of `result[key]` until the JSON fits max_output_chars."""
        items = result[key]
        while items and len(json.dumps(result, ensure_ascii=False)) > self.settings.max_output_chars:
            items.pop()
            result["truncated"] = True
        result["count"] = len(items)
        if result.get("truncated"):
            result["note"] = (
                "There were more results than this call returns (max_results / max_output_chars). Ask for fewer, "
                "or narrow the query."
            )
        return result

    # --- operations ------------------------------------------------------------

    def _limit(self, arguments: dict[str, Any], most: int | None = None) -> int:
        most = most or self.settings.max_results
        return min(int(arguments.get("limit", most)), most)

    def _lookup(self, acct: str) -> dict[str, Any]:
        data, _ = self._get("/api/v1/accounts/lookup", {"acct": acct.lstrip("@")})
        if not isinstance(data, dict) or not data.get("id"):
            raise AdapterError("The Mastodon server answered the account lookup with something unexpected.")
        return data

    def _search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = self._limit(arguments, min(PAGE_SIZE, self.settings.max_results))
        params: dict[str, Any] = {"q": arguments["query"], "limit": limit, "resolve": "false"}
        if arguments.get("type"):
            params["type"] = arguments["type"]
        data, _ = self._get("/api/v2/search", params)
        if not isinstance(data, dict):
            raise AdapterError("The Mastodon server answered the search with something unexpected.")
        result: dict[str, Any] = {
            "accounts": [self._account(a) for a in (data.get("accounts") or [])[:limit]],
            "statuses": [self._status(s) for s in (data.get("statuses") or [])[:limit]],
            "hashtags": [self._hashtag(t) for t in (data.get("hashtags") or [])[:limit]],
            "truncated": False,
        }
        wanted_posts = arguments.get("type") in (None, "statuses")
        if wanted_posts and not result["statuses"] and self.settings.token_env is None:
            result["note"] = (
                "No posts came back. Many servers only search posts for a signed-in user: "
                "set token_env to search posts."
            )
        # The biggest lists go first when something has to give.
        for key in ("statuses", "accounts", "hashtags"):
            while result[key] and len(json.dumps(result, ensure_ascii=False)) > self.settings.max_output_chars:
                result[key].pop()
                result["truncated"] = True
        if result["truncated"]:
            result["note"] = "There were more results than fit in max_output_chars. Ask for fewer."
        return result

    def _account_statuses(self, arguments: dict[str, Any]) -> dict[str, Any]:
        account = self._lookup(arguments["acct"])
        posts, more = self._pages(
            f"/api/v1/accounts/{quote(str(account['id']), safe='')}/statuses", {}, self._limit(arguments)
        )
        return self._fit(
            {"account": account.get("acct"), "statuses": [self._status(s) for s in posts], "truncated": more},
            "statuses",
        )

    def _status_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        status_id = quote(arguments["id"], safe="")
        status, _ = self._get(f"/api/v1/statuses/{status_id}")
        context, _ = self._get(f"/api/v1/statuses/{status_id}/context")
        if not isinstance(status, dict) or not isinstance(context, dict):
            raise AdapterError("The Mastodon server answered with something that isn't a post and its thread.")
        cap = self.settings.max_results
        ancestors = [self._status(s) for s in context.get("ancestors") or []]
        descendants = [self._status(s) for s in context.get("descendants") or []]
        truncated = len(ancestors) > cap or len(descendants) > cap
        result = {
            "status": self._status(status),
            # The posts nearest the one asked about are kept.
            "ancestors": ancestors[-cap:],
            "descendants": descendants[:cap],
            "truncated": truncated,
        }
        while len(json.dumps(result, ensure_ascii=False)) > self.settings.max_output_chars and (
            result["ancestors"] or result["descendants"]
        ):
            if len(result["descendants"]) >= len(result["ancestors"]):
                result["descendants"].pop()
            else:
                result["ancestors"].pop(0)
            result["truncated"] = True
        if result["truncated"]:
            result["note"] = "The thread is longer than this call returns (max_results / max_output_chars)."
        return result

    def _timeline(self, path: str, params: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
        posts, more = self._pages(path, params, self._limit(arguments))
        return self._fit({"statuses": [self._status(s) for s in posts], "truncated": more}, "statuses")

    def _run(self, operation: str, arguments: dict[str, Any]) -> Any:
        if operation == "search":
            return self._search(arguments)
        if operation == "account":
            return self._account(self._lookup(arguments["acct"]))
        if operation == "account_statuses":
            return self._account_statuses(arguments)
        if operation == "status_context":
            return self._status_context(arguments)
        if operation == "public_timeline":
            params = {"local": "true"} if arguments.get("local") else {}
            return self._timeline("/api/v1/timelines/public", params, arguments)
        if operation == "tag_timeline":
            tag = quote(arguments["tag"].lstrip("#"), safe="")
            return self._timeline(f"/api/v1/timelines/tag/{tag}", {}, arguments)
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
