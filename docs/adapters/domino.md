# HCL Notes / Domino (`type: domino`)

Everything about the `domino` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/domino/`](../../src/legacy2mcp/adapters/domino/), and an example config in [`examples/domino/`](../../examples/domino/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### HCL Domino

> [!WARNING]
> This adapter has not yet been tested against a live Domino server. Its first
> release supports reads only and is tested offline against a fake server that
> follows HCL's published `openapi.basis.json`, version 1.3.7. Validate the
> generated tools against your server before relying on them.

The adapter talks to the HCL Domino REST API (formerly Project KEEP), which has
to be installed on the Domino server, with a scope configured for the database.
It needs no extra package.

```yaml
# config.yaml
adapters:
  - id: crm
    type: domino
    config:
      base_url: https://domino.example.com:8880/api/v1
      auth:
        type: login                 # POST /auth with a password from the environment
        username: "MCP Reader/Example"
        password_env: DOMINO_PASSWORD
        # or: type: bearer, token_env: DOMINO_TOKEN (a JWT from the company IdP)
      expected_user: "CN=MCP Reader/O=Example"   # compared with what /userinfo says
      allow_write_operations: false
      allow_insecure_credentials: false          # true only to allow http:// (tests, labs)
      timeout_seconds: 30
      scopes:
        - name: demo                # the Domino REST API scope
          views:
            - name: Customers
              max_count: 100
          forms:
            - name: Customer
              mode: default
```

```bash
export DOMINO_PASSWORD='...'
legacy2mcp inspect --config config.yaml
```

Each view and each form becomes one read-only tool:

| Tool | Arguments | What it returns |
|---|---|---|
| `crm_demo_list_customers` | `start` (from 0), `count` (1 to `max_count`), `key` (an exact match on the first sorted column), all optional | the view's entries, each with the `@unid` of its document |
| `crm_demo_get_customer` | `unid` (32 hex digits) | that document's fields, as the form mode returns them |

```text
crm_demo_list_customers {"key": "Ada Example"}
-> [{"@unid": "1C62D55D75387684482588DA001F4428", "Name": "Ada Example", "Color": "Red"}]
crm_demo_get_customer {"unid": "1C62D55D75387684482588DA001F4428"}
-> {"@meta": {...}, "Form": "Customer", "Name": "Ada Example", "Color": "Red"}
```

At startup, and for `legacy2mcp inspect`, the adapter signs in, checks who the
token belongs to, and looks up every view, form and mode in the config. One that
doesn't exist, or that the user can't see, stops the startup with an error that
names it. The form mode's readable fields are listed in the tool's description.

A UNID can name any document in the database, so `crm_demo_get_customer` checks
the document's `Form` item and refuses an Invoice. The form mode therefore has
to make `Form` readable. A document saved under one of the form's aliases counts
as that form.

A login is renewed before its token runs out, and once more if the server turns
the token down. A bearer token is never renewed: when it expires, calls fail
with an error that says so, until you restart with a new one.

A template lives at
[`examples/domino/config.template.yaml`](../../examples/domino/config.template.yaml);
see [the security notes](#hcl-domino-adapter) for what is and isn't checked.

## Config keys

Every key under this adapter's `config:` block. An unknown key is an error. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `base_url` | required | the Domino REST API, for example `https://domino.example.com:8880/api/v1`; no user name, query string or fragment |
| `auth.type` | required | `login` (user name and password) or `bearer` (a ready-made JWT) |
| `auth.username` | required for `login` | the Domino user to sign in as |
| `auth.password_env` | required for `login` | env var holding that user's password |
| `auth.token_env` | required for `bearer` | env var holding the JWT |
| `expected_user` | required | who the token must belong to, as `/userinfo` reports it in `sub`, such as `CN=MCP Reader/O=Example`; case is ignored |
| `allow_write_operations` | `false` | no write tools exist, so `true` adds nothing and logs a warning; kept so the safe default is explicit |
| `allow_insecure_credentials` | `false` | allow an `http://` `base_url`, which sends the password and token unencrypted (tests and isolated labs only) |
| `timeout_seconds` | `30` | connect and read timeout of each request |
| `scopes[].name` | required | a Domino REST API scope: letters, digits, `_` and `-` |
| `scopes[].views[].name` | required | a view or folder, by its title or an alias |
| `scopes[].views[].tool_name` | the view's name | the last part of the tool name; required when the view's name has characters other than letters, digits and `_`, such as `($All)` |
| `scopes[].views[].max_count` | `50` | most entries one call returns (1 to 1000), and how many it returns when `count` isn't given |
| `scopes[].forms[].name` | required | a form |
| `scopes[].forms[].tool_name` | the form's name | as for views |
| `scopes[].forms[].mode` | `default` | the form mode to read with; it decides which fields come back |

Tool names are `<id>_<scope>_list_<view>` and `<id>_<scope>_get_<form>`, with
everything after the id in lowercase. A config where two of them are the same is
refused.

## Security

### HCL Domino adapter

1. **One service user for everyone.** This version calls Domino as the one user
   in the config, so everyone who can use the MCP server sees what that user
   sees. Use a dedicated user with Reader access in the database ACL and only
   the roles it needs, never an administrator or a server ID. Signing in as
   each caller (OAuth) is planned for later.
2. **The identity is checked at startup.** The adapter asks `/userinfo` who the
   token belongs to and exposes no tools if that isn't `expected_user`, so an
   administrator's token pasted by mistake fails loudly.
3. **Domino decides who can read what, not the adapter.** The ACL and Readers
   fields are enforced by the Domino server for the service user. A document
   that user can't read and one that doesn't exist get the same "not found"
   answer. Only the audit log records which HTTP status it was.
4. **Only what the config lists.** Scope, view, form and mode come from the
   config. The model supplies `start`, `count`, an exact `key` or a UNID, with
   `additionalProperties: false`. It can't send a formula, a DQL query or a
   full-text query. A document of another form is refused and none of its
   fields are returned.
5. **What counts as a write.** Every agent does, whatever its name says, and so
   do `/run/formula` and `runAsServer`. None of them has a tool, and the only
   `POST` ever sent is the login. Some reads write too: `markRead` and
   `markUnread` change unread marks, and `computeWithForm` runs the form's
   formulas. The adapter sends `markRead=false` on every view and document
   read, sends `computeWithForm=false` on every document read, and never sends
   `markUnread`. None of them is a tool argument.
6. **A form mode's own `onLoad` formula still runs.** It is part of the schema
   the Domino developer set up, it runs on the server when a document is
   loaded, and the adapter can't stop it. Review it before you list the form.
7. **`allow_write_operations: true` changes nothing in this version.** It adds
   no tool and logs a warning.
8. **Credentials stay out of the config, errors and logs.** The password or
   token comes from an environment variable, and the login's token is kept in
   memory only. Both are redacted from error text. `base_url` must be
   `https://`, certificates are verified, requests go only to `base_url`, and a
   redirect is an error.
9. **The audit log leaves out `key`.** It can be a person's name, so it is
   redacted. `unid`, `start` and `count` are logged.

The adapter has not yet been tested against a live Domino server. Its tests run
against a fake server written from HCL's published `openapi.basis.json`, version
1.3.7. Check the tools, and what the service user can see, on your own server
before using this adapter in production.
