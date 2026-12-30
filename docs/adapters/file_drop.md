# SFTP / FTP file drops (`type: file_drop`)

Everything about the `file_drop` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/file_drop/`](../../src/legacy2mcp/adapters/file_drop/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at SFTP or FTP file drops

```bash
pip install "legacy2mcp[sftp]"   # adds paramiko; FTPS and FTP need no extra
```

```yaml
# config.yaml
adapters:
  - id: partner
    type: file_drop
    config:
      protocol: sftp                              # or ftps, ftp
      url_env: PARTNER_SFTP_URL                   # sftp://user:pass@host:22, never in the YAML
      known_hosts_env: PARTNER_SFTP_KNOWN_HOSTS   # path of a known_hosts file; required for sftp
      drops:
        - name: orders
          folder: /out/orders
          patterns: ["ORD*.csv"]
          format: csv
        - name: stock
          folder: /out/stock
          format: fixed_width
          columns:
            - { name: sku, start: 1, width: 10 }  # start counts from 1
            - { name: quantity, start: 11, width: 7 }
```

Each drop gets two read-only tools. They take a file name, never a folder or path:

```text
partner_list_orders {}
-> {"drop": "orders", "files": [{"filename": "ORD1224.csv", "size_bytes": 32,
     "modified": "2026-12-24T01:10:00+00:00"}], "total_files": 1, "truncated": false}

partner_read_orders {"filename": "ORD1224.csv"}
-> {"drop": "orders", "filename": "ORD1224.csv", "columns": ["id", "item"],
    "rows": [{"id": "1", "item": "bolt"}, {"id": "2", "item": "nut"}],
    "offset": 0, "total_rows": 2, "truncated": false,
    "bad_rows": [{"line": 4, "values": ["TRAILER", "2", ""]}], "total_bad_rows": 1}
```

All values are text, so leading zeros survive. A CSV line with more or fewer values than there are
columns, such as a trailer, goes to `bad_rows`. In fixed-width files, characters outside the configured
columns are ignored. A file that isn't valid in the drop's encoding, has a broken or unclosed quoted
value, or has other headers than the configured `columns` is an error. `offset` and `limit` read
a long file in parts; each part downloads the file again.

To let the model deliver files, set `allow_write_operations: true` on the adapter and `write: true` on
the drop, which adds `partner_put_<drop>`. It builds a new file from rows, uploads it under a hidden
temporary name and then renames it, so a job polling the folder never sees half a file. If the name is
taken, also when it differs only in upper and lower case, nothing is delivered.

SFTP connects only when the server's key matches the one in the known_hosts file, or in the variable
named by `host_key_env`. FTPS uses explicit TLS on port 21 and checks the certificate; implicit FTPS on
port 990 is not supported. When using a private CA (`tls_ca_file_env`), Python 3.13+ (and newer OpenSSL builds)
enforce strict X.509 verification (`VERIFY_X509_STRICT`), so the CA certificate must
include `keyUsage = critical, keyCertSign, cRLSign`. Plain FTP logs a warning when its tools are listed, and refuses a username
or password in the URL unless `allow_insecure_credentials: true`. FTP servers without `MLSD` give no
reliable file times, so `modified` is null there; `size_bytes` is null when a server doesn't give the size.

A template lives at
[`examples/file_drop/config.template.yaml`](../../examples/file_drop/config.template.yaml); see
[security.md](#file-drop-adapter-sftp-and-ftp) for the safety rules. The adapter's
tests use in-process servers, not real FTP server products.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.protocol` | `sftp` | `sftp`, `ftps` (explicit TLS) or `ftp` |
| `adapters[].config.url_env` | — | environment variable holding `<protocol>://[user[:pass]@]host[:port]` |
| `adapters[].config.known_hosts_env` | unset | `sftp`: variable holding the path of a known_hosts file; this or `host_key_env` is required |
| `adapters[].config.host_key_env` | unset | `sftp`: variable holding the server's public key, e.g. `ssh-ed25519 AAAA...` |
| `adapters[].config.private_key_env` | unset | `sftp`: variable holding the path of an Ed25519, ECDSA or RSA key (OpenSSH or traditional PEM format) to log in with instead of a password |
| `adapters[].config.private_key_passphrase_env` | unset | `sftp`: variable holding that key's passphrase |
| `adapters[].config.tls_ca_file_env` | unset | `ftps`: variable holding the path of a CA bundle to trust instead of the system's |
| `adapters[].config.allow_insecure_credentials` | `false` | `ftp`: send a username and password unencrypted |
| `adapters[].config.allow_write_operations` | `false` | allow put tools, for drops that set `write: true` |
| `adapters[].config.timeout_seconds` | `30` | deadline for a whole call; more than 0, at most 300 |
| `adapters[].config.max_list_results` | `100` | maximum files returned by a list tool |
| `adapters[].config.drops[].name` | — | tool name suffix |
| `adapters[].config.drops[].folder` | — | remote folder, absolute or relative to the login folder; its subfolders are not read |
| `adapters[].config.drops[].description` | — | added to the tool descriptions |
| `adapters[].config.drops[].patterns` | `["*"]` | case-sensitive file name patterns; other files can't be listed, read or written |
| `adapters[].config.drops[].format` | — | `csv` or `fixed_width` |
| `adapters[].config.drops[].columns` | the CSV header | column names in order; `fixed_width` also needs `start` (from 1) and `width` in characters |
| `adapters[].config.drops[].delimiter` | `,` | `csv`: one character |
| `adapters[].config.drops[].has_header` | `true` | `csv`: the first line holds the column names |
| `adapters[].config.drops[].encoding` | `utf-8` | text encoding of the files |
| `adapters[].config.drops[].max_file_bytes` | `1048576` | larger files are an error, on read and on put; at most 52428800 (50 MiB) |
| `adapters[].config.drops[].max_rows` | `200` | maximum rows in one read or put; at most 10000 |
| `adapters[].config.drops[].write` | `false` | add a put tool; needs `columns` |
| `adapters[].config.drops[].line_ending` | `lf` | `lf` or `crlf`, used by put |

## Security

### File drop adapter (SFTP and FTP)

The `file_drop` adapter lists and reads CSV and fixed-width files in allowlisted
folders on an SFTP, FTPS or FTP server, and can deliver new ones when that is
switched on.

1. **No path from the model.** Tools take a file name for one configured folder.
   A name with a slash, backslash or control character, a hidden file, and a name
   outside the drop's `patterns` are refused before anything is sent. It must
   then match a regular file in the folder's own listing exactly. What the server
   reports as a link is not listed, read or replaced. Some FTP servers report a
   link as the file it leads to, and a file can be swapped for a link between the
   check and the read, so also limit on the server what the login can reach.
2. **The SFTP server's key is always checked.** `known_hosts_env` or
   `host_key_env` is required. Only the key types listed there are asked for. An
   unknown or changed key ends the call before the login is sent, and there is no
   switch to skip the check. A known_hosts file with `@revoked` or
   `@cert-authority` lines is refused, because paramiko ignores them. The SSH
   agent and keys in `~/.ssh` are never tried.
3. **FTPS checks the certificate and encrypts data too.** If the server doesn't
   offer TLS, the call ends before the login; it never falls back to plain FTP.
4. **Plain FTP is unencrypted.** Listing its tools logs a warning, and a username
   or password in the URL is refused at call time unless
   `allow_insecure_credentials: true`, for a lab or an isolated network only.
5. **Limits.** A read stops at `max_file_bytes` whatever size the server reports,
   and `timeout_seconds` covers the whole call.
6. **Writes need two switches,** `allow_write_operations: true` and `write: true`
   on the drop. A put only creates files: it checks that the name is free,
   ignoring case, uploads under a hidden temporary name and renames. On SFTP the
   rename itself fails if the name was taken meanwhile. FTP has no such rename,
   so the adapter looks again just before it, which leaves a short gap in which
   another client's file could be replaced. If the connection drops during the
   rename, the error says that the file may have been delivered. A connection
   lost or a timeout earlier can leave the temporary `.<random>.part` file
   behind.
7. **Secrets stay in the environment.** The URL, keys and passphrase come from
   variables named in config. Errors name the variable or `host:port`, never the
   URL or password. For a put, the audit log has the file name and not the rows.

What a file says comes from whoever dropped it, so treat it as untrusted input to
the model. Values are not masked, and a put writes them as they are: a CSV value
that starts with `=` is a formula to a spreadsheet.

What it does *not* do yet: delete, move or archive files, read subfolders,
compressed or encrypted files, implicit FTPS, FTPS client certificates, and SFTP
logins with a second factor.
