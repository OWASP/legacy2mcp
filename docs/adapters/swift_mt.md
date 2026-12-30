# SWIFT MT (`type: swift_mt`)

Everything about the `swift_mt` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/swift_mt/`](../../src/legacy2mcp/adapters/swift_mt/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Read SWIFT MT files

```yaml
# config.yaml
adapters:
  - id: payments
    type: swift_mt
    config:
      folders:
        - name: statements
          path: ./swift/statements
          description: MT940 account statements from the bank.
```

Two read-only tools serve every configured folder:

```text
payments_list_messages {"folder": "statements"}
-> {"folder": "statements", "count": 1, "truncated": false, "messages": [
     {"file": "0129.sta", "message": 1, "type": "MT940", "type_inferred": true,
      "reference": "TEST26012901", "date": "2026-01-29", "account": "****0001",
      "balance_ok": false}]}

payments_get_message {"folder": "statements", "file": "0129.sta", "message": 1}
-> {"type": "MT940", "statement": {...}, "entry_count": 3, "entries": [...],
    "balance_check": {"ok": false, "difference": "0.01", "currency": "EUR",
                      "computed_closing": "2415.75", "stated_closing": "2415.74",
                      "would_balance_if": []}, ...}
```

`get_message` reads MT103 and MT940; `list_messages` also lists other types. Files can hold
several messages, in full FIN format (`{1:...}{2:...}{4:...}`) or as the bare `:20:...` statements
banks export. A bare file doesn't name its type, so `type_inferred` is true there.

A message that can't be read for certain is an error, not a partial result, and doesn't affect the
others in its file. `balance_check` adds the entries to the opening balance: `difference` is the
computed minus the stated closing balance, and `would_balance_if` lists up to five single entries
whose removal or opposite sign would explain it. Entries give no year for their booking date, so it is
taken from the statement's period; entries booked outside that period are listed in
`entries_with_unproven_year`. Amounts are exact decimals, returned as text.

Account numbers and IBANs are masked to their last four characters unless `mask_accounts: false`.
A template lives at
[`examples/swift_mt/config.template.yaml`](../../examples/swift_mt/config.template.yaml); see
[security.md](#swift-mt-adapter) for what is and isn't masked. The adapter was tested
with made-up messages, not with a real SWIFT system.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.folders[].name` | — | folder name shown in the tool schema `enum` |
| `adapters[].config.folders[].path` | — | allowlisted directory on disk; its subfolders are not read |
| `adapters[].config.folders[].description` | — | shown to the model next to the folder name |
| `adapters[].config.folders[].extensions` | `[".fin", ".mt", ".sta", ".txt"]` | other files in the folder are never opened |
| `adapters[].config.folders[].encoding` | `utf-8`, then `latin-1` | text encoding of the files |
| `adapters[].config.mask_accounts` | `true` | mask account numbers and IBANs to their last four characters |
| `adapters[].config.max_file_bytes` | `1048576` | larger files are an error |
| `adapters[].config.max_list_results` | `100` | maximum messages returned by `list_messages` |
| `adapters[].config.max_scan_files` | `500` | maximum files read per `list_messages` call, newest first |
| `adapters[].config.max_entries` | `500` | maximum statement entries returned at once; when `more_entries` is true, `first_entry` gets the next ones |
| `adapters[].config.allow_write_operations` | `false` | only `false` is accepted; the adapter is read-only |

## Security

### SWIFT MT adapter

The `swift_mt` adapter reads MT103 payments and MT940 statements from files in
allowlisted folders. It has no network code: it can't reach SWIFT, a bank or
anything else.

1. **Files are only read.** There is no tool that writes, moves or sends, and
   `allow_write_operations: true` is a config error.
2. **No path from the model.** Tools take a configured folder name and a file
   name. The file name is only compared with the folder's own listing, so `..`,
   absolute paths and Windows stream names match nothing. Subfolders are not
   read, and a link is skipped when it leads out of the folder or to a file
   without an allowed extension.
3. **Refuse, don't guess.** An unknown block layout, a missing, repeated or
   misplaced field, or a value that isn't in the standard's format is an error
   for that message. `list_messages` shows such a message with its error, so it
   is not overlooked. A statement that reads fine but doesn't add up is returned
   with `balance_check.ok: false`.
4. **Account numbers are masked** to their last four characters by default, in
   both tools. That covers the account fields, IBANs anywhere in text, IBANs and
   numbers of eight digits or more in file names (dates stay), and every repeat of a message's own accounts in references and
   free text, also when it is spaced, wrapped, or only the account part of the
   IBAN. Passport numbers, birth dates and similar identifiers in `:50F:` and
   `:59F:` are masked completely.
5. **No message content in errors or the audit log.** Errors name the field and
   the reason. The audit log has the folder, file name and position, and a file
   name holding an unmasked account is refused before it is logged. With
   `mask_accounts: false` file names are not logged.

Not masked: names, addresses, amounts, references, and an account number that is
neither an IBAN nor in one of the message's account fields, because nothing
tells it apart from an invoice number. The text in a message comes from whoever
sent the payment, so treat it as untrusted input to the model.
