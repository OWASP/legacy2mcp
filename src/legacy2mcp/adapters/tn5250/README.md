# TN5250 (IBM i terminal) adapter (`type: tn5250`)

Runs only the configured screen flows on an IBM i terminal and exposes each
allowlisted flow as one typed MCP tool. It uses the in-repo client and Python's
standard library; its first protocol subset is 24x80 / CCSID 37.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | Flow discovery, write gating, audit-safe invocation and logoff |
| [`settings.py`](settings.py) | Closed flow, input, output, and connection settings |
| [`session.py`](session.py) | Telnet negotiation, GDS records, and the bounded WTD subset |
| [`client.py`](client.py) | The adapter-to-session interface and safe error categories |

## Tests and example

- [`tests/adapters/tn5250/`](../../../../tests/adapters/tn5250/) replays the
  sanitized PUB400 sign-on record against a loopback fake host and exercises a
  complete synthetic flow through the server.
- [`examples/tn5250/`](../../../../examples/tn5250/) contains a config template.
- [Full setup and security guide](../../../../docs/adapters/tn5250.md).
