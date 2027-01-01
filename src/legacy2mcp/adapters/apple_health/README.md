# Apple Health adapter

Reads an iPhone Health export (`export.zip`, or the `export.xml` inside it) as
read-only tools. Nothing leaves the machine: no network, no credentials.

```yaml
adapters:
  - id: health
    type: apple_health
    config:
      path: ./export.zip
      types:
        - HKQuantityTypeIdentifierStepCount
        - HKQuantityTypeIdentifierRestingHeartRate
```

Tools: `health_describe`, `health_records`, `health_average`.

The export is streamed with `defusedxml`'s `iterparse` and each record is
cleared as it is read, so memory stays flat on multi-gigabyte exports. Every
value keeps the unit the export states for it, and `health_average` groups by
unit instead of mixing them.

Tests: `tests/adapters/apple_health/`.

Docs: [docs/adapters/apple_health.md](../../../../docs/adapters/apple_health.md).
