# Apple Health (`type: apple_health`)

Read an iPhone Health export as read-only tools. The adapter opens the
`export.zip` the Health app writes, or the `export.xml` inside it, and streams
it. Nothing is uploaded and nothing reaches the network.

## Setup

1. In the Health app, tap your picture, then **Export All Health Data**.
2. Copy the resulting `export.zip` to the machine that runs legacy2mcp.
   Unzipping it is optional: `path` takes either the zip or the `export.xml`.

## Config

```yaml
adapters:
  - id: health
    type: apple_health
    config:
      path: ./export.zip
      types:
        - HKQuantityTypeIdentifierStepCount
        - HKQuantityTypeIdentifierRestingHeartRate
      max_records_per_call: 200
```

| Key | Required | Default | Meaning |
| --- | --- | --- | --- |
| `path` | yes | | The `export.zip`, or the `export.xml` inside it. |
| `types` | no | every type in the export | Record types to expose. |
| `max_records_per_call` | no | `200` | Largest page one call returns, 1 to 5000. |

## Tools

| Tool | What it returns |
| --- | --- |
| `<id>_describe` | The record types present, how many records each has, their units and their date range. |
| `<id>_records` | Records of one type, optionally between two dates and from one source, with the unit the export states for each value. |
| `<id>_average` | The average of one numeric type, grouped by unit so units are never mixed. |
| `<id>_workouts` | Workouts between two dates, or of one activity, with duration, distance and energy kept in the unit the export states. |

## Security notes

- Read-only. The adapter exposes no write tool, and a config that asks for
  `allow_write_operations` is refused.
- Every value keeps the unit the export states for it, and `<id>_average` never
  mixes units.
- The export is parsed with `defusedxml`, so a crafted file cannot expand
  entities.
- Records are cleared as they are read, so a multi-gigabyte export is not held
  in memory.
