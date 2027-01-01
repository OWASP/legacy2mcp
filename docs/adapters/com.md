# Windows COM (`type: com`)

## Setup

Run legacy2mcp on the Windows machine where the COM object is registered, and
install the client library there:

```sh
pip install "legacy2mcp[com]"
```

List each object by ProgID, with the members to expose. Every listed member
becomes one tool, `<adapter id>_<object>_<member>`.

```yaml
adapters:
  - id: accounting
    type: com
    config:
      objects:
        - name: ledger
          prog_id: Acme.Ledger
          members:
            - name: OpenPeriod
            - name: FindInvoice
              read_only: true
            - name: PostInvoice
```

`legacy2mcp inspect --config config.yaml` shows the tools. Parameter names and
types come from the object's type library. If the library is registered, this
doesn't start the COM server; otherwise the object is created once to ask it.
An object without a type library needs `kind` and `parameters` for each member,
as in the [template](../../examples/com/config.template.yaml).

**32-bit objects.** A 64-bit Python can't load a 32-bit DLL, and most VB6
components are 32-bit. Install a 32-bit Python with `pywin32` next to the main one
and set `python` to it. Only the helper process uses it. COM servers that are
programs (`.exe`) work from either.

## Config keys

| Key | Meaning |
| --- | --- |
| `objects[].name` | Short name used in the tool names. |
| `objects[].prog_id` | The registered ProgID, such as `Acme.Ledger`. |
| `objects[].members[].name` | A method or property. Nothing else on the object can be called. |
| `objects[].members[].read_only` | `true` marks a call that changes nothing. By default only a property without parameters is a read; methods and properties with parameters are writes. |
| `objects[].members[].description` | Text for the tool, instead of a generated line. |
| `objects[].members[].kind`, `parameters` | `method` or `property`, and its parameters (`name`, `type`, `required`). For objects without a type library. Types: `string`, `integer`, `number`, `boolean`, `date`, `any`. |
| `allow_write_operations` | Default `false`. Exposes the listed writes. |
| `timeout_seconds` | Limit for one call, for starting the helper, and for waiting behind another call. Default 30, at most 300. |
| `python` | The Python that runs the helper. Default: the one running legacy2mcp. |

A result is `{"value": ...}`. Dates are written like `2026-01-31T09:30:00`, without
an offset, because COM dates have no time zone. Fractions of a second are kept to
the millisecond. Currency is a decimal string, and bytes are base64. A call that
returns another COM object has already run, so it gives `"value": null` and a note
instead of an error. Values that a method writes back into its parameters are not
returned. A member that needs an object, an array or an output-only parameter is
skipped with a warning.

## Security

- **What counts as a write.** A type library can't say whether a method changes
  anything, so every method is a write until you mark it `read_only: true`. So is a
  property with parameters: reading a missing `Item` of a `Scripting.Dictionary`
  adds it. Check what a member does before you mark it. Setting a property isn't
  supported.
- **What not to expose.** Some objects run commands or scripts, such as
  `WScript.Shell` with `Run`. Listing one of those gives the model a shell.
- **Hung calls.** An object can open a dialog nobody will answer. Objects live in
  a helper process that is stopped at the timeout, and the next call starts a new
  one with new objects. A stopped call may still have taken effect, so check before
  you repeat a write. A COM server that is its own program can keep running.
- **Shared state.** The helper keeps one object per ProgID between calls, and calls
  run one at a time. All clients of the server share it, including anything a
  method like `Login` set up.
- **Identity.** Calls run as the Windows user that runs legacy2mcp. Use an account
  with only the rights it needs.
- **Secrets.** The audit log records each call without argument values or error
  text. The helper gets the standard Windows variables, not the secrets of other
  adapters. The object's own error text is passed on to the client.

Only servers on the same machine are used, even if the ProgID is registered to run
on another one (DCOM). Tested with `Scripting.Dictionary`,
`Scripting.FileSystemObject`, `WScript.Shell` and `WScript.Network` on Windows 11
with a 64-bit Python. A 32-bit Python and VB6 components haven't been tried.
