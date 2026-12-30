# Java RMI (`type: rmi`)

Everything about the `rmi` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/rmi/`](../../src/legacy2mcp/adapters/rmi/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Security](#security)

## Setup

### Java RMI

Use `type: rmi` for standard Java RMI with a registry and dynamic stubs.
This adapter was tested offline with a loopback registry. Vendor EJB and JNDI
providers need separate client support.

You need a JDK 21 installation, a local Gson JAR (CI uses 2.11.0), and the
reviewed client classes for your service. The wheel ships `RmiBridge.java`.
The Java source launcher compiles it in memory for discovery and each call.
You can check the classpath and signatures locally with
`legacy2mcp inspect --config config.yaml`. The first invocation performs the
registry lookup. See the [example config](../../examples/rmi/config.template.yaml)
and [RMI trust requirements](#java-rmi).

```yaml
adapters:
  - id: stock
    type: rmi
    config:
      host: inventory.example.org
      registry_port: 1099
      service_port: 1200
      classpath: [/opt/inventory/gson-2.11.0.jar, /opt/inventory/client.jar]
      methods:
        - tool: find
          binding: Inventory
          interface: com.example.Inventory
          method: find
          parameter_types: [java.lang.String]
          write: false
```

| Setting | Meaning |
| --- | --- |
| `host` | Registry host. The exported object must advertise this same host. |
| `registry_port`, `service_port` | Registry port (default 1099) and required fixed object port. |
| `java` | JDK launcher path or command (default `java`). |
| `classpath` | Explicit absolute paths to Gson and trusted client JARs or class directories. |
| `dto_classes` | Approved data classes by binary name, empty by default. |
| `timeout_seconds` | Deadline per helper process including compilation, lookup and call (default 15). |
| `allow_write_operations` | Defaults to false. Enables explicitly listed writes. |
| `methods` | Required allowlist. Each entry needs all six fields shown above. |

The example exposes `stock_find`. Each `tool` must be unique. The registry
`binding`, remote `interface`, `method` and ordered `parameter_types` identify
one overload. Use binary names such as `com.example.Outer$Item`, `int[]`,
and `java.util.List` for a typed list. Use `[]` for a method with no arguments.
Parameter names come from Java reflection (`arg0`, `arg1` unless compiled
with `javac -parameters`). The output schema comes from the return type.

The bridge accepts primitives, boxed values, strings, enums, arrays and
`List<T>` with a concrete element class (wire implementation `ArrayList`).
Use plain decimal strings for `BigDecimal` and integer strings for `BigInteger`.
DTOs must be final serializable classes extending Object with a public
zero argument constructor and public mutable fields. Nested DTOs need their
own entries. All fields are required. Use `void` for an empty result.
Discovery rejects recursive or unsupported types and nesting beyond eight
levels. Each array or list accepts up to 10,000 items. The helper limits
request and response JSON to 1 MiB each.

## Security

### Java RMI

Use standard RMI only with trusted registries and services on an isolated
network. Plain JRMP provides neither authentication nor encryption. Restrict
outbound access to the configured registry and service. The helper checks
the advertised host and ports and accepts only dynamic stubs for the selected
remote interface. Treat the Java executable and every classpath entry as
trusted code. Review DTO constructors and serialization behavior before use.

The helper installs a JEP 290 filter before registry lookup. Lookup permits
the expected interface and JDK proxy infrastructure. Calls permit the types
derived from the selected signature and their serialization dependencies.
Limits are 24 levels, 20,000 references, 10,000 array elements and 1 MiB at
filter checkpoints. Strings and primitives can pass between checkpoints.
The helper uses a separate JVM with a bounded heap, local classes and a
deadline. A timeout can leave the outcome of a write unknown. Check the
backend before retrying.

Every method needs an explicit `write` declaration. A config author who
marks a mutating method as a read exposes it by default. Review each overload
and give the service account the minimum permissions it needs. The adapter
redacts all argument values from audit events and suppresses bridge diagnostics.
Keep credentials out of tool inputs, client JARs, JVM arguments and YAML.
