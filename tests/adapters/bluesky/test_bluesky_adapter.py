"""Offline public XRPC reads."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import parse_qsl, urlsplit

import pytest
import yaml
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.cli import main
from legacy2mcp.config import AdapterConfig, BlueskyAdapterSettings
from legacy2mcp.server import build_adapter

ACTOR = "moss.example"
DID = "did:plc:madeup"
URI = f"at://{DID}/app.bsky.feed.post/abc"
URL = f"https://bsky.app/profile/{ACTOR}/post/abc"


def post(key):
    return {
        "uri": f"at://{DID}/app.bsky.feed.post/{key}",
        "author": {"handle": ACTOR},
        "record": {"text": f"Post {key}"},
        "embed": {"images": [{"alt": "A fern", "fullsize": "unused"}]},
    }


@pytest.fixture(scope="module")
def xrpc():
    calls = []
    responses = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            calls.append((url.path, dict(parse_qsl(url.query)), self.headers.get("Authorization")))
            status, body = responses.pop(0) if responses else (500, {})
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls, responses
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def adapter(xrpc):
    service, calls, responses = xrpc
    calls.clear()
    responses.clear()
    return build_adapter(
        AdapterConfig(id="bsky", type="bluesky", config={"service": service, "max_results": 2})
    )


def test_init(tmp_path, capsys):
    path = tmp_path / "config.yaml"
    main(["init", URL, "--out", str(path), "--no-html-report"])
    config = yaml.safe_load(path.read_text(encoding="utf8"))
    assert config["adapters"][0]["config"]["service"] == BlueskyAdapterSettings().service
    output = capsys.readouterr().err
    for name in ("search_posts", "profile", "author_feed", "thread"):
        assert f"bsky_{name}" in output


async def test_profile(adapter, xrpc):
    _, calls, responses = xrpc
    responses.append((200, {"handle": ACTOR, "did": DID, "avatar": "unused"}))
    assert await adapter.invoke("bsky_profile", {"actor": DID}) == {"handle": ACTOR, "did": DID}
    assert calls == [("/xrpc/app.bsky.actor.getProfile", {"actor": DID}, None)]


@pytest.mark.parametrize("feed", [True, False])
async def test_pages(adapter, xrpc, feed):
    _, calls, responses = xrpc
    if feed:
        name, args, method = "author_feed", {"actor": ACTOR}, "getAuthorFeed"
        pages = [{"feed": [{"post": post(i)}], "cursor": str(i)} for i in (1, 2)]
        params = args
    else:
        name, args, method = "search_posts", {"query": "fern", "since": "2026-01-01"}, "searchPosts"
        pages = [{"posts": [post(i)], "cursor": str(i)} for i in (1, 2)]
        params = {"q": "fern", "since": "2026-01-01"}
    responses.extend((200, page) for page in pages)
    result = await adapter.invoke(f"bsky_{name}", args)
    assert result["truncated"]
    assert [p["text"] for p in result["posts"]] == ["Post 1", "Post 2"]
    assert result["posts"][0]["alt"] == ["A fern"]
    path = f"/xrpc/app.bsky.feed.{method}"
    assert calls == [
        (path, {**params, "limit": "2"}, None),
        (path, {**params, "limit": "1", "cursor": "1"}, None),
    ]


@pytest.mark.parametrize("uri", [URL, URI, URI.replace(DID, ACTOR)])
async def test_thread(adapter, xrpc, uri):
    _, calls, responses = xrpc
    if ACTOR in uri:
        responses.append((200, {"did": DID}))
    root = {"post": post("abc"), "replies": [{"post": post(1)}, {"post": post(2)}]}
    responses.append((200, {"thread": root}))
    result = await adapter.invoke("bsky_thread", {"uri": uri})
    assert result["truncated"]
    assert len(result["posts"]) == 2
    assert result["posts"][1]["replyTo"] == URI
    if ACTOR in uri:
        assert calls[0][:2] == ("/xrpc/com.atproto.identity.resolveHandle", {"handle": ACTOR})
    assert calls[-1][:2] == (
        "/xrpc/app.bsky.feed.getPostThread",
        {"uri": URI, "depth": "4", "parentHeight": "0"},
    )


async def test_depth(xrpc):
    service, _, responses = xrpc
    adapter = build_adapter(AdapterConfig(id="bsky", type="bluesky", config={"service": service}))
    node = {"post": post(4)}
    for i in reversed(range(4)):
        node = {"post": post(i), "replies": [node]}
    responses.append((200, {"thread": node}))
    result = await adapter.invoke("bsky_thread", {"uri": URI})
    assert [p["depth"] for p in result["posts"]] == [0, 1, 2, 3]
    assert result["truncated"]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("thread", {"uri": URL.replace("bsky.app", "bsky.app.invalid")}),
        ("thread", {"uri": "at://bad"}),
        ("search_posts", {"query": " "}),
        ("profile", {"actor": "https://example.org"}),
        ("create_post", {}),
    ],
)
async def test_invalid(adapter, xrpc, tool, args):
    with pytest.raises(AdapterError):
        await adapter.invoke(f"bsky_{tool}", args)
    assert not xrpc[1]


@pytest.mark.parametrize("status", [302, 404, 429, 503])
async def test_http_error(adapter, xrpc, status):
    xrpc[2].append((status, {"message": "private details"}))
    with pytest.raises(AdapterError, match=f"HTTP {status}") as exc:
        await adapter.invoke("bsky_profile", {"actor": ACTOR})
    assert "private details" not in str(exc.value)


def test_settings():
    with pytest.raises(ValidationError):
        BlueskyAdapterSettings(max_results=0)
    with pytest.raises(ValidationError):
        BlueskyAdapterSettings(service="https://user:secret@example.org")


async def test_last_page(adapter, xrpc):
    xrpc[2].append((200, {"posts": [post("only")]}))
    result = await adapter.invoke("bsky_search_posts", {"query": "fern"})
    assert not result["truncated"]
    assert len(xrpc[1]) == 1


async def test_oversized_feed(adapter, xrpc):
    xrpc[2].append((200, {"feed": [{"post": post(i)} for i in range(3)]}))
    result = await adapter.invoke("bsky_author_feed", {"actor": ACTOR})
    assert result["truncated"]
    assert len(result["posts"]) == 2


async def test_unavailable_reply(adapter, xrpc):
    root = {"post": post("abc"), "replies": [{"blocked": True}]}
    xrpc[2].append((200, {"thread": root}))
    result = await adapter.invoke("bsky_thread", {"uri": URI})
    assert result["truncated"]
    assert len(result["posts"]) == 1
