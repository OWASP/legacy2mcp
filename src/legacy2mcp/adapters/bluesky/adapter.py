"""Public Bluesky reads over XRPC."""

from __future__ import annotations

import asyncio
import re
from collections import deque
from typing import Any

import requests

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import BlueskyAdapterSettings

_DEPTH = 3
_ACTOR = r"(?:did:[a-z0-9]+:[A-Za-z0-9._:%-]+|(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*)"
_POST = rf"(?:at://({_ACTOR})/app\.bsky\.feed\.post|https://bsky\.app/profile/({_ACTOR})/post)/([A-Za-z0-9_~.:-]{{1,512}})"
_TOOLS = {
    "search_posts": (
        "Search public Bluesky posts by keyword and optional dates.",
        ["query", "since", "until"],
    ),
    "profile": ("Read a public Bluesky profile by handle or DID.", ["actor"]),
    "author_feed": ("List recent posts and reposts by handle or DID.", ["actor"]),
    "thread": ("Read a post and replies by AT URI or bsky.app post URL.", ["uri"]),
}


def _post(post: dict[str, Any]) -> dict[str, Any]:
    record = post["record"]
    result = {
        "uri": post["uri"],
        "author": post["author"]["handle"],
        "text": record["text"],
        "createdAt": record.get("createdAt"),
    }
    embed = post.get("embed", {})
    media = embed.get("media", embed)
    if "external" in media:
        card = media["external"]
        result["link"] = {"title": card.get("title", ""), "uri": card["uri"]}
    if "images" in media:
        result["alt"] = [image["alt"] for image in media["images"] if image.get("alt")]
    return result


class BlueskyAdapter(BaseAdapter):
    adapter_type = "bluesky"

    def __init__(self, adapter_id: str, settings: BlueskyAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings

    def discover_tools(self) -> list[ToolDefinition]:
        tools = []
        for operation, (description, fields) in _TOOLS.items():
            tools.append(
                ToolDefinition(
                    name=f"{self.adapter_id}_{operation}",
                    description=description,
                    input_schema={
                        "type": "object",
                        "properties": {
                            field: {"type": "string", "minLength": 1} for field in fields
                        },
                        "required": fields[:1],
                        "additionalProperties": False,
                    },
                    metadata={
                        "adapter_id": self.adapter_id,
                        "adapter_type": self.adapter_type,
                        "write": False,
                        "side_effect": "read",
                    },
                )
            )
        return tools

    def _get(self, method: str, **params: Any) -> dict[str, Any]:
        url = f"{self.settings.service}/xrpc/{method}"
        try:
            with requests.Session() as session:
                session.trust_env = False  # Never pick up credentials from .netrc.
                response = session.get(
                    url, params=params, timeout=self.settings.timeout_seconds, allow_redirects=False
                )
                if response.status_code != 200:
                    raise AdapterError(f"Bluesky {method} returned HTTP {response.status_code}.")
                return response.json()
        except requests.exceptions.JSONDecodeError as exc:
            raise AdapterError("Invalid Bluesky JSON response.") from exc
        except requests.RequestException as exc:
            raise AdapterError(f"Could not reach Bluesky for {method}.") from exc

    def _pages(self, method: str, key: str, **params: Any) -> dict[str, Any]:
        posts = []
        seen = set()
        # Bound requests even if a service returns only empty pages with new cursors.
        for _ in range(self.settings.max_results):
            remaining = self.settings.max_results - len(posts)
            page = self._get(method, limit=remaining, **params)
            items = page[key]
            for item in items[:remaining]:
                post = _post(item["post"] if key == "feed" else item)
                if key == "feed" and "by" in item.get("reason", {}):
                    post["repostedBy"] = item["reason"]["by"]["handle"]
                posts.append(post)
            cursor = page.get("cursor")
            if not cursor or len(posts) == self.settings.max_results or cursor in seen:
                return {"posts": posts, "truncated": bool(cursor) or len(items) > remaining}
            seen.add(cursor)
            params["cursor"] = cursor
        return {"posts": posts, "truncated": True}

    def _thread(self, uri: str) -> dict[str, Any]:
        match = re.fullmatch(_POST, uri)
        if not match or match[3] in {".", ".."}:
            raise AdapterError(
                "Expected an at:// post URI or https://bsky.app/profile/<actor>/post/<key>."
            )
        actor = match[1] or match[2]
        if not actor.startswith("did:"):
            actor = self._get("com.atproto.identity.resolveHandle", handle=actor)["did"]
            if not actor.startswith("did:") or not re.fullmatch(_ACTOR, actor):
                raise AdapterError("Invalid DID from Bluesky.")
        canonical = f"at://{actor}/app.bsky.feed.post/{match[3]}"
        # Ask for one extra level to detect replies beyond the displayed depth.
        root = self._get(
            "app.bsky.feed.getPostThread", uri=canonical, depth=_DEPTH + 1, parentHeight=0
        )["thread"]
        pending = deque([(root, 0, None)])
        posts = []
        truncated = False
        while pending and len(posts) < self.settings.max_results:
            node, depth, parent = pending.popleft()
            if "post" not in node:
                if not posts:
                    raise AdapterError("Bluesky thread is unavailable.")
                truncated = True
                continue
            post = _post(node["post"])
            posts.append({**post, "depth": depth, "replyTo": parent})
            replies = node.get("replies") or []
            if len(replies) < node["post"].get("replyCount", 0):
                truncated = True
            if depth == _DEPTH:
                truncated |= bool(replies)
            else:
                pending.extend((reply, depth + 1, post["uri"]) for reply in replies)
        return {"posts": posts, "truncated": truncated or bool(pending)}

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        return await asyncio.to_thread(self._invoke, tool_name, arguments)

    def _invoke(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        operation = tool_name.removeprefix(f"{self.adapter_id}_")
        if operation not in _TOOLS or tool_name != f"{self.adapter_id}_{operation}":
            raise AdapterError("Unknown Bluesky tool.")
        fields = _TOOLS[operation][1]
        if (
            not arguments.get(fields[0])
            or arguments.keys() - set(fields)
            or any(not isinstance(value, str) or not value.strip() for value in arguments.values())
        ):
            raise AdapterError("Invalid Bluesky arguments.")
        actor = arguments.get("actor", "")
        if "actor" in arguments and not re.fullmatch(_ACTOR, actor):
            raise AdapterError("Expected a Bluesky handle or DID.")
        try:
            if operation == "profile":
                profile = self._get("app.bsky.actor.getProfile", actor=actor)
                return {
                    key: profile[key]
                    for key in (
                        "did",
                        "handle",
                        "displayName",
                        "description",
                        "followersCount",
                        "followsCount",
                        "postsCount",
                    )
                    if key in profile
                }
            if operation == "author_feed":
                return self._pages("app.bsky.feed.getAuthorFeed", "feed", actor=actor)
            if operation == "search_posts":
                dates = {key: arguments[key] for key in ("since", "until") if key in arguments}
                return self._pages(
                    "app.bsky.feed.searchPosts", "posts", q=arguments["query"], **dates
                )
            return self._thread(arguments["uri"])
        except (KeyError, TypeError, AttributeError, IndexError) as exc:
            raise AdapterError("Unexpected Bluesky response.") from exc
