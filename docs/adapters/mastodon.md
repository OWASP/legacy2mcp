# Mastodon (`type: mastodon`)

Everything about the `mastodon` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/mastodon/`](../../src/legacy2mcp/adapters/mastodon/), and an example config in [`examples/mastodon/`](../../examples/mastodon/). It works with Mastodon and with other fediverse servers that offer the Mastodon client API, such as GoToSocial, Pleroma and Akkoma.

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### 1. Make the config

```bash
legacy2mcp init https://mastodon.social --out config.yaml
# Detected: Mastodon (fediverse) -- https://mastodon.social/api/v2/instance describes a Mastodon-API server; ...
legacy2mcp inspect --config config.yaml
```

`init` only picks this adapter when the server's `/api/v2/instance` (or `/api/v1/instance`) answers with a server description, so any other https site is not mistaken for one.

Or write it by hand:

```yaml
# config.yaml
adapters:
  - id: masto
    type: mastodon
    config:
      instance: https://mastodon.social
      # token_env: MASTODON_TOKEN    # optional, see below
      max_results: 40
```

### 2. Add a token if the server needs one

Most public reads need no token. Some servers only search posts, or only show their public timeline, to a signed-in user. Then a call returns a message that names `token_env` instead of an empty list.

To add one, sign in on the server, open **Preferences > Development**, create an application with only the **read** scope, and copy its access token into an environment variable:

```bash
export MASTODON_TOKEN=...   # never in config.yaml
```

Then add `token_env: MASTODON_TOKEN` to the config. Posts the account can see become readable through the tools, so use an account that should be able to see them.

### Tools

| Tool | What it does |
| --- | --- |
| `<id>_search(query, type?, limit?)` | Accounts, posts and hashtags. `type` is `accounts`, `statuses` or `hashtags`. Never resolves remote addresses. |
| `<id>_account(acct)` | One account's public profile. `acct` is `user` or `user@other.server`. |
| `<id>_account_statuses(acct, limit?)` | An account's most recent posts, newest first. |
| `<id>_status_context(id)` | One post, the posts above it in the thread and the replies below it. |
| `<id>_public_timeline(local?, limit?)` | The server's public timeline. `local: true` keeps only its own accounts' posts. |
| `<id>_tag_timeline(tag, limit?)` | Recent posts with a hashtag, with or without the `#`. |

Each post comes back as plain text (HTML is removed), with its author, time, link, counts and media descriptions. A content warning is in its own `content_warning` field and is never dropped. A boost carries the boosted post in `boost_of`.

## Config keys

| Key | Default | |
| --- | --- | --- |
| `instance` | required | The server's https address alone, e.g. `https://mastodon.social`. No path, user name or password. |
| `token_env` | none | The **name** of an environment variable that holds an access token with the read scope. |
| `tools` | all six | The tools to expose, by the names above without the `<id>_` prefix. |
| `max_results` | `40` | Items returned per call (at most 200). Mastodon's page size is 40; above that, `Link: rel="next"` pages are followed until this many. |
| `max_chars` | `2000` | Characters kept from one post or bio. A cut one has `content_truncated` or `note_truncated`. |
| `max_output_chars` | `100000` | Characters of JSON one call returns. Whole posts are dropped from the end to fit, and the result says so. |
| `max_response_bytes` | 5 MB | A bigger answer from the server is refused. |
| `timeout_seconds` | `15` | For connecting, and for each wait for data. |
| `allow_write_operations` | `false` | There are no write tools, so this adds nothing. |

## Security

- **Read-only:** there are no tools that post, boost, favourite, follow or send messages. Publishing as a person should wait for a confirmation step like the one in [#589](https://github.com/OWASP/legacy2mcp/issues/589).
- **One server, set in the config:** every request goes to `instance`. The model never chooses a URL, a next-page link to another server is not followed, and redirects are not followed.
- **The token stays out of the config, logs and errors:** the config has only the name of an environment variable, the token is only sent to `instance`, and errors name the variable, never its value. Give it the read scope only.
- **Server text is outside text:** posts, bios and display names are written by anyone on the fediverse and can contain instructions aimed at the model. Errors never repeat what the server said.
- **Bounded:** response size, characters per post, items per call and characters per call are all capped, and a cut result says so.
- **Audit-logged:** every call goes to the audit log like any other tool.
