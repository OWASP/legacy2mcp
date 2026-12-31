# CORBA (`type: corba`)

## Setup

Use a dedicated Python environment with omniORBpy, omniidl, its Python backend
and a C preprocessor. The configured `python` path must point to this
environment so the helper can import omniORBpy. Only the helper imports the ORB.
For example, with conda installed you can prepare the same runtime as the
integration fixture.

```sh
conda create -p /opt/corba -c conda-forge python=3.12 omniorb omniorbpy
```

Deploy the [example IDL](../../tests/adapters/corba/inventory.idl) or your
own reviewed IDL locally. Set `INVENTORY_IOR` through your secret manager
to the stringified reference from your service. Adapt the
[template](../../examples/corba/config.template.yaml) to your service.

```yaml
adapters:
  - id: inventory
    type: corba
    config:
      python: /opt/corba/bin/python
      idl_file: /opt/warehouse/inventory.idl
      interface_id: IDL:Warehouse/Inventory:1.0
      ior_env: INVENTORY_IOR
      operations:
        - {tool: lookup, operation: find, write: false}
        - {tool: reserve, operation: reserve, write: true}
```

`legacy2mcp inspect --config config.yaml` compiles the IDL, resolves the
configured target and narrows it to the interface. A mismatch fails discovery.
The example exposes `inventory_lookup`. For the sample IDL, pass
`{"serial":"18446744073709551615","count":2}`. The result contains
`return_value`, the updated `count` and the output `label`. Void operations
without output parameters return `{}`.

## Config keys

| Key | Meaning |
| --- | --- |
| `python` | Helper interpreter, defaults to the server interpreter. Use an absolute path for an isolated environment. |
| `idl_file`, `include_dirs` | Absolute local IDL path and optional list of absolute include directories. |
| `interface_id` | Exact IDL repository ID for the target. |
| `ior_env` | Environment variable containing the target IOR. Choose this or the two naming fields. |
| `naming_endpoint`, `name_path` | Fixed `corbaloc:iiop:names.example.org:2809/NameService` and a list of name components with empty kinds, e.g. `[warehouse, inventory]`. |
| `operations` | Explicit list of unique `tool` suffixes and exact `operation` names, each with a required boolean `write`. The interface and operation select the signature from IDL. |
| `allow_write_operations` | Defaults to false. Enables listed writes. |
| `timeout_seconds` | Deadline for each startup (including lookup) and each call, default 15, maximum 300. |
| `max_sequence_items` | Required for unbounded sequences. Omit to skip operations using them. |

Input includes every `in` and `inout` argument. Results contain the nonvoid
return value under `return_value` and each named `out` and `inout` value.
Objects reject extra properties. Structs, typedefs, arrays and bounded
sequences nest up to ten levels. Enums use their IDL names. Octet sequences
use base64. Use decimal strings for unsigned integers, 64 bit integers and
fixed point values. Signed short and long use JSON integers. Other supported
values include booleans, characters, strings, wide characters and strings,
floats and doubles. Unsupported types such as unions, recursive graphs,
`any`, object references and valuetypes cause the tool to be skipped with
a review warning. Each JSON message has a 1 MiB limit.

## Security

The operator declares side effects. Mark any operation that can change
business state as `write: true`. The IDL compiler cannot verify this.
Use a backend account with the minimum necessary permissions.

Use trusted local IDL and include files. The compiler generates executable
Python code. Restrict filesystem access for the helper and network egress to
trusted servers. A Naming Service or IOR can direct connections to another
host. Use an isolated network for plain IIOP. Authenticated naming, vendor
security profiles, TLS, callbacks and bidirectional GIOP are outside this slice.

Only the helper receives the object reference, through its environment.
Audit records redact arguments. Errors expose a category and suppress
exception text, endpoints and native diagnostics. Calls share one ORB and
run serially. A timeout discards the process and its pipes. The next call
rechecks discovery on a fresh ORB. Verify the backend outcome before retrying
a timed out write.

Tested with a local omniORBpy servant and a direct IOR. Naming Service
resolution and live vendor interoperability remain unverified.
