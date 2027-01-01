# Bluesky (`type: bluesky`)

## Setup

Run `legacy2mcp init https://bsky.app --out config.yaml` or use this config:

```yaml
# Public reads only. No credentials required.
server:
  name: legacy-mcp
adapters:
  - id: bsky
    type: bluesky
    config:
      service: https://public.api.bsky.app
      max_results: 25  # Includes the root of a thread.
      timeout_seconds: 10
```

The adapter ID supplies the tool prefix.

- `bsky_search_posts(query, since?, until?)` accepts optional date or timestamp filters.
- `bsky_profile(actor)` returns a public bio and counts for a handle or DID.
- `bsky_author_feed(actor)` includes posts and reposts.
- `bsky_thread(uri)` accepts `at://did:plc:madeup/app.bsky.feed.post/abc` or
  `https://bsky.app/profile/moss.example/post/abc`. Handles resolve to DIDs on the same service.

Search and feeds follow cursors. Threads list the root first, then replies breadth-first
through three levels. Use `replyTo` to connect replies. A true `truncated` means more
results may exist or replies were unavailable. Link cards and image descriptions
are text only.

## Config keys

| Key | Default | Meaning |
|---|---|---|
| `service` | `https://public.api.bsky.app` | Trusted XRPC base URL |
| `max_results` | 25 | Maximum posts per call, including the thread root (1–100) |
| `timeout_seconds` | 10 | Positive timeout per HTTP request |

## Security

Only four public reads are available. There is no sign-in, private timeline,
messaging or publishing. The service receives search terms and identifiers.
Treat post text, profiles and links as untrusted content.
