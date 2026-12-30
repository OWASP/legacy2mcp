# LDAP / Active Directory (`type: ldap`)

Everything about the `ldap` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/ldap/`](../../src/legacy2mcp/adapters/ldap/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Security](#security)

## Setup

### Look people and groups up in LDAP or Active Directory

```bash
pip install "legacy2mcp[ldap]"   # adds ldap3
```

```yaml
# config.yaml
adapters:
  - id: corp
    type: ldap
    config:
      url_env: CORP_LDAP_URL                # ldaps://dc1.corp.example:636, never in the YAML
      bind_dn_env: CORP_LDAP_BIND_DN        # leave both bind_* keys out for an anonymous bind
      bind_password_env: CORP_LDAP_PASSWORD
      base_dn: dc=corp,dc=example
      operations: [find_user, find_group, user_groups, group_members]
      user_object_class: user               # Active Directory; `person` or `inetOrgPerson` elsewhere
      group_object_class: group             # `groupOfNames` on OpenLDAP
      search_attributes: [sAMAccountName, mail]          # what the model may match on
      return_attributes: [sAMAccountName, mail, displayName, title, manager, cn, description]
      max_results: 50
      max_group_members: 200
      timeout_seconds: 10
```

Each entry in `operations` becomes one read-only tool. The arguments of every tool are the
`search_attributes` (exact string values, combined with AND; give at least one) plus an
optional `limit`. The model never writes a filter: the adapter escapes each value (RFC 4515)
and builds the filter itself, so `*` or `)(` in a value only ever match those characters.

| Tool | What it returns |
|---|---|
| `corp_find_user` | user entries that match, at most `max_results` |
| `corp_find_group` | group entries that match, at most `max_results` |
| `corp_user_groups` | the groups whose `member_attribute` lists the one user that matches |
| `corp_group_members` | the users whose `member_of_attribute` names the one group that matches, read in pages of `page_size`, at most `max_group_members` |

```text
corp_find_user {"sAMAccountName": "alice"}
-> {"entries": [{"dn": "cn=alice,ou=people,dc=corp,dc=example",
                 "sAMAccountName": ["alice"], "mail": ["alice@corp.example"],
                 "displayName": ["Alice Liddell"]}],
    "count": 1, "truncated": false}
```

Each entry carries its `dn` and only the `return_attributes` it has, every value as a list of
strings (binary values such as `objectGUID` as base64). `user_groups` and `group_members` need
the search to match exactly one user or group: none gives `"found": false`, more than one is an
error asking for another attribute. `group_members` searches on `memberOf`, which Active
Directory keeps; OpenLDAP needs the `memberof` overlay.

| Key | Default | Meaning |
|---|---|---|
| `url_env` | — | env var holding the server URL, `ldaps://` or `ldap://` |
| `bind_dn_env` / `bind_password_env` | unset | env vars holding the bind DN and its password; set both, or neither for an anonymous bind |
| `start_tls` | `false` | upgrade an `ldap://` connection with StartTLS before binding |
| `ca_file_env` | system store | env var holding a CA bundle file to verify the server certificate |
| `allow_insecure_credentials` | `false` | allow a password bind over plain `ldap://` without StartTLS (lab or isolated network only) |
| `base_dn` | — | every search runs under this DN |
| `operations` | — | which of `find_user`, `find_group`, `user_groups`, `group_members` become tools |
| `user_object_class` / `group_object_class` | `person` / `group` | the `objectClass` that marks a user and a group |
| `member_attribute` / `member_of_attribute` | `member` / `memberOf` | the group attribute listing member DNs, and the user attribute listing group DNs |
| `search_attributes` | — | attributes the model may match on (equality only) |
| `return_attributes` | — | attributes returned for each entry |
| `max_results` | `50` | most entries one `find_user`, `find_group` or `user_groups` call returns (1-1000) |
| `max_group_members` | `200` | most members one `group_members` call returns (1-5000) |
| `page_size` | `100` | members read per page |
| `timeout_seconds` | `10` | connect and receive timeout, and each search's server-side time limit |
| `allow_write_operations` | `false` | no write tools exist; kept so the safe default is explicit |

Attributes that hold passwords, hashes or keys (`userPassword`, `unicodePwd`, LAPS passwords,
`msDS-KeyCredentialLink` and similar) are dropped from both lists, with a warning, and from
every result. A template lives at
[`examples/ldap/config.template.yaml`](../../examples/ldap/config.template.yaml); see
[security.md](#ldap-adapter) for how searches are bounded.

## Security

### LDAP adapter

1. **The model never writes a filter.** Each operation under `operations:`
   becomes one fixed tool whose arguments are the `search_attributes`
   (plain strings, at most 256 characters) and `limit`, with
   `additionalProperties: false`. The adapter escapes every value per
   RFC 4515 (`*`, `(`, `)`, `\` and NUL) and builds the filter itself, so a
   value like `*` or `*)(|(cn=*` matches only those literal characters.
   Attribute and objectClass names in config must be plain names, and
   unknown config keys are an error.
2. **Separate lists for searching and returning.** `search_attributes`
   decides what may be matched on and `return_attributes` what comes back;
   each entry is filtered against `return_attributes` again before it's
   returned.
3. **Secrets never come back.** Attributes that hold passwords, password
   hashes or keys (`userPassword`, `unicodePwd`, `dBCSPwd`, the password
   history attributes, `supplementalCredentials`,
   `msDS-ManagedPassword`, `msDS-KeyCredentialLink`, LAPS passwords,
   `sambaNTPassword` and similar) are dropped from both lists even when a
   config names them, and from every result.
4. **Every search is bounded.** Each search sends a size limit (`limit`,
   capped at `max_results`) and a server-side time limit from
   `timeout_seconds`, which also bounds connect and receive. Group members
   are read with the simple paged results control and capped at
   `max_group_members`; leftover paging state is released.
5. **Encrypted binds.** A simple bind with a password needs `ldaps://` or
   `start_tls: true`; plain `ldap://` with a password is refused unless
   `allow_insecure_credentials: true`. TLS verifies the server
   certificate, against `ca_file_env` when set.
6. **Read-only.** The connection is opened read-only, and there are no
   write tools: password resets and group changes are out of scope.
7. **Credentials stay in the environment.** The URL, bind DN and password
   are read from the variables named in config on the first call. Errors
   carry the result code's name (`invalidCredentials`, `noSuchObject`) or
   the library's error type, never the server's message, the URL or a DN.

What it does *not* do yet: substring or prefix searches, nested group
expansion, ranged retrieval of very large `member` attributes, Kerberos or
client-certificate binds, and writes.
