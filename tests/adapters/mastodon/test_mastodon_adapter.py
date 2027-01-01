"""The read-only Mastodon adapter (#600).

A small in-process server stands in for a Mastodon server and answers the
client API calls the adapter makes. Every account and post here is made up.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from flask import Flask, jsonify, request
from pydantic import ValidationError

from legacy2mcp import detect
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.mastodon import adapter as module
from legacy2mcp.adapters.mastodon.adapter import MastodonAdapter
from legacy2mcp.cli import main
from legacy2mcp.config import Legacy2McpConfig, MastodonAdapterSettings, load_config
from legacy2mcp.server import Legacy2McpApp
from tests.live_server import serve_app

TOKEN_ENV = "TEST_MASTODON_TOKEN"
INSTANCE = "https://social.example.invalid"


def _account(n: int, acct: str) -> dict:
    return {
        "id": str(n),
        "acct": acct,
        "username": acct.split("@")[0],
        "display_name": f"Test User {n}",
        "url": f"{INSTANCE}/@{acct}",
        "note": "<p>Made-up account for <b>tests</b>.</p>",
        "bot": False,
        "locked": False,
        "created_at": "2026-01-01T00:00:00.000Z",
        "followers_count": n,
        "following_count": 1,
        "statuses_count": 100,
        "email": "never-shaped@example.invalid",
    }


def _status(n: int, account: dict, **extra) -> dict:
    return {
        "id": str(n),
        "uri": f"{INSTANCE}/users/{account['acct']}/statuses/{n}",
        "url": f"{INSTANCE}/@{account['acct']}/{n}",
        "created_at": "2026-12-01T10:00:00.000Z",
        "account": account,
        "content": f"<p>Post number {n}</p><p>with <a href='#'>#tests</a></p>",
        "spoiler_text": "",
        "sensitive": False,
        "language": "en",
        "visibility": "public",
        "in_reply_to_id": None,
        "replies_count": 0,
        "reblogs_count": 0,
        "favourites_count": 0,
        "media_attachments": [],
        "reblog": None,
        **extra,
    }


class FakeMastodon:
    """One Mastodon server: accounts, posts and what was asked of it."""

    def __init__(self):
        self.alice = _account(1, "alice")
        self.bob = _account(2, "bob@other.example.invalid")
        self.posts = [_status(100 + i, self.alice) for i in range(100)]
        self.requests = []
        self.auth_headers = []
        self.public_needs_token = False
        self.search_statuses_need_token = True
        self.status = 200
        self.next_link_origin = None  # set to send a next link to another server
        self.redirect = False
        self.app = Flask("fake-mastodon")
        self.app.get("/api/v2/search")(self._search)
        self.app.get("/api/v1/accounts/lookup")(self._lookup)
        self.app.get("/api/v1/accounts/<account_id>/statuses")(self._account_statuses)
        self.app.get("/api/v1/statuses/<status_id>")(self._get_status)
        self.app.get("/api/v1/statuses/<status_id>/context")(self._context)
        self.app.get("/api/v1/timelines/public")(self._public)
        self.app.get("/api/v1/timelines/tag/<tag>")(self._tag)
        self.app.before_request(self._record)

    def _record(self):
        self.requests.append((request.path, dict(request.args)))
        self.auth_headers.append(request.headers.get("Authorization"))
        if self.redirect:
            return "", 302, {"Location": "https://elsewhere.example.invalid/"}
        if self.status != 200:
            return jsonify(error="detail from the server"), self.status
        return None

    def _signed_in(self) -> bool:
        return request.headers.get("Authorization") == "Bearer good-token"

    def _page(self, items: list) -> tuple:
        """Mastodon-style paging: `limit` (at most 40) and `max_id`, with a Link header."""
        limit = min(int(request.args.get("limit", 20)), 40)
        if "max_id" in request.args:
            items = [p for p in items if int(p["id"]) < int(request.args["max_id"])]
        page = items[:limit]
        headers = {}
        if len(items) > limit:
            origin = self.next_link_origin or request.host_url.rstrip("/")
            headers["Link"] = f'<{origin}{request.path}?limit={limit}&max_id={page[-1]["id"]}>; rel="next"'
        return jsonify(page), 200, headers

    def _search(self):
        q = request.args["q"].lower()
        kind = request.args.get("type")
        statuses = [] if self.search_statuses_need_token and not self._signed_in() else self.posts[:3]
        return jsonify(
            accounts=[self.alice] if kind in (None, "accounts") and "ali" in q else [],
            statuses=statuses if kind in (None, "statuses") else [],
            hashtags=[{"name": "tests", "url": f"{INSTANCE}/tags/tests", "history": []}]
            if kind in (None, "hashtags") else [],
        )

    def _lookup(self):
        acct = request.args["acct"]
        for account in (self.alice, self.bob):
            if account["acct"] == acct:
                return jsonify(account)
        return jsonify(error="Record not found"), 404

    def _account_statuses(self, account_id):
        return self._page(sorted(self.posts, key=lambda p: -int(p["id"])))

    def _get_status(self, status_id):
        for post in self.posts:
            if post["id"] == status_id:
                return jsonify(post)
        return jsonify(error="Record not found"), 404

    def _context(self, status_id):
        return jsonify(ancestors=self.posts[:5], descendants=self.posts[10:70])

    def _public(self):
        if self.public_needs_token and not self._signed_in():
            return jsonify(error="This method requires an authenticated user"), 422
        return self._page(sorted(self.posts, key=lambda p: -int(p["id"])))

    def _tag(self, tag):
        return self._page([p for p in self.posts if tag == "tests"][:10])


@pytest.fixture
def server(monkeypatch):
    fake = FakeMastodon()
    with serve_app(fake.app, 0) as port:
        monkeypatch.setattr(module, "_api_origin", lambda instance: f"http://127.0.0.1:{port}")
        yield fake


@pytest.fixture
def adapter(server):
    made = []

    def make(**cfg) -> MastodonAdapter:
        settings = MastodonAdapterSettings.model_validate({"instance": INSTANCE, **cfg})
        made.append(MastodonAdapter("masto", settings))
        return made[-1]

    yield make
    for a in made:
        a.close()


def _call(a: MastodonAdapter, tool: str, args: dict | None = None):
    return asyncio.run(a.invoke(f"masto_{tool}", args or {}))


# --- tools ----------------------------------------------------------------------


def test_tools_and_schemas():
    a = MastodonAdapter("masto", MastodonAdapterSettings(instance=INSTANCE))
    tools = {t.name: t for t in a.discover_tools()}
    assert sorted(tools) == sorted(
        f"masto_{n}"
        for n in ("search", "account", "account_statuses", "status_context", "public_timeline", "tag_timeline")
    )
    for tool in tools.values():
        assert tool.input_schema["additionalProperties"] is False
        assert tool.metadata["side_effect"] == "read"
    assert tools["masto_search"].input_schema["required"] == ["query"]
    assert tools["masto_search"].input_schema["properties"]["type"]["enum"] == ["accounts", "statuses", "hashtags"]
    assert tools["masto_account_statuses"].input_schema["properties"]["limit"]["maximum"] == 40


def test_the_tools_list_is_an_allowlist():
    a = MastodonAdapter("masto", MastodonAdapterSettings(instance=INSTANCE, tools=["account", "tag_timeline"]))
    assert [t.name for t in a.discover_tools()] == ["masto_account", "masto_tag_timeline"]
    with pytest.raises(AdapterError, match="Unknown tool"):
        asyncio.run(a.invoke("masto_search", {"query": "x"}))


def test_allowing_writes_adds_no_tool():
    plain = MastodonAdapter("masto", MastodonAdapterSettings(instance=INSTANCE))
    allowed = MastodonAdapter("masto", MastodonAdapterSettings(instance=INSTANCE, allow_write_operations=True))
    assert [t.name for t in plain.discover_tools()] == [t.name for t in allowed.discover_tools()]


@pytest.mark.parametrize(
    ("cfg", "message"),
    [
        ({"instance": "http://social.example.invalid"}, "https://"),
        ({"instance": "https://social.example.invalid/api"}, "without a path"),
        ({"instance": "https://social.example.invalid/?x=1"}, "without a path"),
        ({"instance": "https://me:pw@social.example.invalid"}, "user name or password"),
        ({"instance": INSTANCE, "token_env": "abc def"}, "name of an environment variable"),
        ({"instance": INSTANCE, "max_results": 0}, "max_results"),
        ({"instance": INSTANCE, "max_results": 500}, "max_results"),
        ({"instance": INSTANCE, "tools": ["post_status"]}, "tools"),
        ({"instance": INSTANCE, "tools": ["search", "search"]}, "unique"),
        ({"instance": INSTANCE, "allow_write_operation": True}, "allow_write_operation"),
    ],
)
def test_settings_validation(cfg, message):
    with pytest.raises(ValidationError, match=message):
        MastodonAdapterSettings.model_validate(cfg)


def test_a_token_pasted_into_token_env_is_not_repeated():
    with pytest.raises(ValidationError) as caught:
        MastodonAdapterSettings.model_validate({"instance": INSTANCE, "token_env": "abc.def-SECRET"})
    assert "SECRET" not in str(caught.value)


def test_the_instance_is_normalised():
    assert MastodonAdapterSettings(instance="https://Social.Example.Invalid/").instance == INSTANCE


# --- calls ----------------------------------------------------------------------


def test_search_shapes_accounts_posts_and_hashtags(server, adapter, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "good-token")
    out = _call(adapter(token_env=TOKEN_ENV), "search", {"query": "alice"})
    assert out["accounts"][0]["acct"] == "alice"
    assert out["accounts"][0]["note"] == "Made-up account for tests."
    assert "email" not in out["accounts"][0]
    assert out["statuses"][0]["content"] == "Post number 100 with #tests"
    assert out["hashtags"] == [{"name": "tests", "url": f"{INSTANCE}/tags/tests"}]
    assert "note" not in out
    path, args = server.requests[-1]
    assert path == "/api/v2/search" and args["resolve"] == "false" and args["q"] == "alice"
    assert server.auth_headers[-1] == "Bearer good-token"


def test_search_without_a_token_says_why_no_posts_came_back(server, adapter):
    out = _call(adapter(), "search", {"query": "alice", "type": "statuses"})
    assert out["statuses"] == []
    assert "token_env" in out["note"]
    assert server.auth_headers[-1] is None


def test_search_for_accounts_only_needs_no_note(server, adapter):
    out = _call(adapter(), "search", {"query": "alice", "type": "accounts"})
    assert [a["acct"] for a in out["accounts"]] == ["alice"]
    assert "note" not in out
    assert server.requests[-1][1]["type"] == "accounts"


def test_account_lookup_takes_a_leading_at(server, adapter):
    out = _call(adapter(), "account", {"acct": "@bob@other.example.invalid"})
    assert out["acct"] == "bob@other.example.invalid"
    assert server.requests[-1] == ("/api/v1/accounts/lookup", {"acct": "bob@other.example.invalid"})


def test_account_statuses_follow_link_headers_up_to_the_limit(server, adapter):
    out = _call(adapter(max_results=100), "account_statuses", {"acct": "alice", "limit": 90})
    assert out["count"] == 90 and out["account"] == "alice"
    assert [s["id"] for s in out["statuses"][:2]] == ["199", "198"]
    assert out["truncated"] is True  # there were 100
    pages = [r for r in server.requests if r[0].endswith("/statuses")]
    assert len(pages) == 3


def test_all_posts_fit_so_nothing_is_marked_cut(server, adapter):
    out = _call(adapter(max_results=200), "account_statuses", {"acct": "alice", "limit": 150})
    assert out["count"] == 100 and out["truncated"] is False and "note" not in out


def test_a_next_link_to_another_server_is_not_followed(server, adapter):
    server.next_link_origin = "https://elsewhere.example.invalid"
    out = _call(adapter(max_results=100), "account_statuses", {"acct": "alice", "limit": 90})
    assert out["count"] == 40
    assert all(not path.startswith("http") for path, _ in server.requests)


def test_a_content_warning_stays_separate_and_a_boost_is_unwrapped(server, adapter):
    original = _status(7, server.bob, spoiler_text="Spoilers for a made-up film", sensitive=True)
    server.posts[0] = _status(100, server.alice, content="", reblog=original)
    out = _call(adapter(), "status_context", {"id": "100"})
    boost = out["status"]["boost_of"]
    assert boost["content_warning"] == "Spoilers for a made-up film"
    assert boost["sensitive"] is True
    assert boost["account"] == "bob@other.example.invalid"
    assert out["status"]["content_warning"] is None


def test_status_context_caps_the_thread(server, adapter):
    out = _call(adapter(max_results=10), "status_context", {"id": "150"})
    assert out["status"]["id"] == "150"
    assert len(out["ancestors"]) == 5 and len(out["descendants"]) == 10
    assert out["descendants"][0]["id"] == "110"  # the nearest replies are kept
    assert out["truncated"] is True and "note" in out


def test_public_timeline_local(server, adapter):
    out = _call(adapter(), "public_timeline", {"local": True, "limit": 5})
    assert out["count"] == 5
    assert server.requests[-1] == ("/api/v1/timelines/public", {"local": "true", "limit": "5"})


def test_a_server_that_hides_its_timeline_asks_for_a_token(server, adapter):
    server.public_needs_token = True
    with pytest.raises(AdapterError, match="token_env") as caught:
        _call(adapter(), "public_timeline")
    assert "detail from the server" not in str(caught.value)
    assert "authenticated user" not in str(caught.value)


def test_tag_timeline_strips_the_hash(server, adapter):
    out = _call(adapter(), "tag_timeline", {"tag": "#tests"})
    assert out["count"] == 10
    assert server.requests[-1][0] == "/api/v1/timelines/tag/tests"


def test_max_chars_cuts_a_post_and_says_so(server, adapter):
    server.posts[99]["content"] = "<p>" + "word " * 1000 + "</p>"
    out = _call(adapter(max_chars=50), "public_timeline", {"limit": 1})
    post = out["statuses"][0]
    assert len(post["content"]) == 50 and post["content_truncated"] is True


def test_max_output_chars_drops_whole_posts_and_says_so(server, adapter):
    out = _call(adapter(max_output_chars=3000), "public_timeline", {"limit": 40})
    assert 0 < out["count"] < 40
    assert out["truncated"] is True and "max_output_chars" in out["note"]
    assert len(json.dumps(out)) <= 3000


def test_max_response_bytes(server, adapter):
    with pytest.raises(AdapterError, match="max_response_bytes"):
        _call(adapter(max_response_bytes=1000), "public_timeline")


@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "Not found"), (429, "rate limiting"), (500, "HTTP 500"), (401, "token_env")],
)
def test_server_errors_are_clear_and_do_not_repeat_the_server(server, adapter, status, message):
    server.status = status
    with pytest.raises(AdapterError, match=message) as caught:
        _call(adapter(), "account", {"acct": "alice"})
    assert "detail from the server" not in str(caught.value)


def test_a_refused_token_names_only_the_env_var(server, adapter, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "bad-token-value")
    server.status = 401
    with pytest.raises(AdapterError, match=TOKEN_ENV) as caught:
        _call(adapter(token_env=TOKEN_ENV), "account", {"acct": "alice"})
    assert "bad-token-value" not in str(caught.value)


def test_an_unset_token_env_is_named(server, adapter, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    with pytest.raises(AdapterError, match=f"'{TOKEN_ENV}'"):
        _call(adapter(token_env=TOKEN_ENV), "account", {"acct": "alice"})


def test_redirects_are_not_followed(server, adapter):
    server.redirect = True
    with pytest.raises(AdapterError, match="redirect"):
        _call(adapter(), "account", {"acct": "alice"})


def test_an_unreachable_server_is_a_clear_error(adapter, monkeypatch):
    monkeypatch.setattr(module, "_api_origin", lambda instance: "http://127.0.0.1:1")
    with pytest.raises(AdapterError, match="Could not reach the Mastodon server"):
        _call(adapter(), "account", {"acct": "alice"})


def test_served_through_the_mcp_server_and_audited(server, tmp_path, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "good-token")
    audit = tmp_path / "audit.log"
    app = Legacy2McpApp(Legacy2McpConfig.model_validate({
        "security": {"audit": {"path": str(audit)}},
        "adapters": [{"id": "masto", "type": "mastodon", "config": {"instance": INSTANCE, "token_env": TOKEN_ENV}}],
    }))
    try:
        out = asyncio.run(app._dispatch("masto_account", {"acct": "alice"}))
        assert json.loads(out[0].text)["acct"] == "alice"
        with pytest.raises(Exception, match="schema validation"):
            asyncio.run(app._dispatch("masto_account", {"acct": "alice", "url": "https://elsewhere.example.invalid"}))
        with pytest.raises(Exception, match="schema validation"):
            asyncio.run(app._dispatch("masto_status_context", {"id": "../../admin"}))
    finally:
        app.close()
    log = audit.read_text()
    assert [json.loads(line)["event"] for line in log.splitlines()][:2] == ["tool_call_start", "tool_call_success"]
    assert "good-token" not in log


# --- legacy2mcp init <url> ----------------------------------------------------------

V2_INSTANCE = json.dumps({
    "domain": "social.example.invalid", "title": "Test", "version": "4.3.0",
    "configuration": {"statuses": {"max_characters": 500}}, "registrations": {"enabled": False},
}).encode()
V1_INSTANCE = json.dumps({
    "uri": "social.example.invalid", "title": "Test", "version": "3.5.0", "urls": {"streaming_api": "wss://x"},
}).encode()
HOME = b"<!doctype html><html><head><title>Test</title></head><body>Welcome</body></html>"


def _site(pages: dict[str, bytes]):
    asked = []

    def fetch(url: str):
        asked.append(url)
        for suffix, body in pages.items():
            if url.endswith(suffix):
                ctype = "text/html" if body.startswith(b"<") else "application/json"
                return detect.Response(200, ctype, body)
        return detect.Response(404, "text/html", b"<html>not found</html>")

    return fetch, asked


@pytest.mark.parametrize(("path", "body"), [("/api/v2/instance", V2_INSTANCE), ("/api/v1/instance", V1_INSTANCE)])
def test_detect_recognises_a_mastodon_server_by_its_instance_endpoint(path, body):
    fetch, asked = _site({"/@alice": HOME, path: body})
    found = detect.detect("https://Social.Example.Invalid/@alice", fetch=fetch)
    assert (found.kind, found.value) == ("mastodon", INSTANCE)
    assert f"{INSTANCE}{path}" in asked


def test_detect_does_not_claim_a_plain_https_site():
    fetch, _ = _site({"/": HOME, "/api/v2/instance": b'{"version": "1", "name": "something else"}'})
    assert detect.detect("https://www.example.invalid/", fetch=fetch).kind == "webpage"


def test_detect_does_not_probe_plain_http_for_mastodon():
    fetch, asked = _site({"/": HOME, "/api/v2/instance": V2_INSTANCE})
    assert detect.detect("http://www.example.invalid/", fetch=fetch).kind == "webpage"
    assert not any("/api/v" in url for url in asked)


def test_init_writes_a_config_that_loads(tmp_path, capsys, monkeypatch):
    fetch, _ = _site({"/": HOME, "/api/v2/instance": V2_INSTANCE})
    original = detect.detect
    monkeypatch.setattr(detect, "detect", lambda target: original(target, fetch=fetch))
    out = tmp_path / "config.yaml"
    main(["init", "https://social.example.invalid/", "--out", str(out), "--no-chat"])
    err = capsys.readouterr().err
    assert "Detected: Mastodon" in err
    assert "masto_public_timeline" in err
    assert "token_env" in out.read_text().split("# TODO:")[1]
    settings = load_config(str(out)).adapters[0].mastodon_settings()
    assert settings.instance == INSTANCE and settings.token_env is None
