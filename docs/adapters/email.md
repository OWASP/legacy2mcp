# Email: IMAP (`type: email`)

The email adapter connects to an IMAP mailbox and exposes two read-only tools: searching messages and reading messages by UID.

## Setup

Configure credentials using environment variables:

```bash
export SUPPORT_MAIL_IMAP_URL="imaps://mail.example.com:993"
export SUPPORT_MAIL_USERNAME="your-username"
export SUPPORT_MAIL_PASSWORD="your-password"
```

See the [example configuration](../../examples/email/config.template.yaml).

## Tools

| Tool | Description |
|---|---|
| `<id>_support_search` | Search messages by sender, subject, date or text. |
| `<id>_support_read` | Read a message by UID, including body and attachment metadata. |

### Search arguments

- `folder`: Allowlisted folder; defaults to INBOX.
- `from`: Sender filter.
- `subject`: Subject filter.
- `since`: Date in DD-Mon-YYYY format.
- `text`: Message text filter.
- `limit`: Maximum number of messages returned.

Search uses fixed IMAP keywords, safely handles caller-provided values, uses UIDs and returns newest messages first.

Mailbox names are safely quoted and encoded using IMAP modified UTF-7, including folder names containing spaces or non-ASCII characters.

In v1, search filter values must contain ASCII characters only. Non-ASCII search values are rejected with a clear `AdapterError`.

### Read arguments

- `folder`: Allowlisted folder; defaults to INBOX.
- `uid`: Required message UID.

Reading does not download attachments or mark messages as read.

## Configuration

| Key | Default | Description |
|---|---|---|
| `imap_url_env` | Required | Environment variable containing the IMAP URL. |
| `username_env` | Required | Environment variable containing the username. |
| `password_env` | Required | Environment variable containing the password. |
| `folders` | `[INBOX]` | Allowlisted mailbox folders. |
| `max_messages_per_call` | `25` | Maximum search results; maximum 100. |
| `max_body_bytes` | `102400` | Maximum body size; maximum 100 KB. |
| `timeout_seconds` | `15` | Network timeout in seconds; maximum 120. |
| `allow_insecure` | `false` | Explicitly permits unencrypted IMAP. |
| `allow_write_operations` | `false` | Must remain false; adapter is read-only. |

## Security

- TLS is used by default with `imaps://` (port 993 by default).
- Plain `imap://` requires explicit `allow_insecure: true` and logs a warning.
- Credentials are resolved from environment variables, not embedded in URLs.
- Only configured folders can be accessed.
- Search input is validated and safely quoted or passed as IMAP literals; non-ASCII search values are rejected in v1.
- Mailbox names are safely quoted and encoded using IMAP modified UTF-7.
- Message operations use UIDs rather than sequence numbers.
- Search results and message body sizes are bounded; oversized bodies are marked truncated.
- No send, delete, move or flag operations are exposed.
- Network operations use configured timeouts.

## Tests

Run the adapter tests:

```bash
python -m pytest tests/adapters/email/ -v
```

Run the full suite:

```bash
python -m pytest tests/ -q
```
