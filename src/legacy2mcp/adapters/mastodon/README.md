# Mastodon adapter (`type: mastodon`)

Reads one Mastodon server, or another fediverse server with the Mastodon client API: search, accounts, an account's posts, threads, and the public and hashtag timelines.

Read-only: there is no write tool, every request goes to the server named in the config, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |
| [`htmltext.py`](../../htmltext.py) | turns post and bio HTML into plain text |

## Tests

In [`tests/adapters/mastodon/`](../../../../tests/adapters/mastodon/):

- [`test_mastodon_adapter.py`](../../../../tests/adapters/mastodon/test_mastodon_adapter.py)

## Example configs

- [`examples/mastodon/`](../../../../examples/mastodon/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/mastodon.md](../../../../docs/adapters/mastodon.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)
