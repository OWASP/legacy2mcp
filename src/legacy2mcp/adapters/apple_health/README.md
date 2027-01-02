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

Tools: `health_describe`, `health_records`, `health_average`, `health_workouts`.

The export is streamed with `defusedxml`'s `iterparse` and each record is
cleared as it is read, so memory stays flat on multi-gigabyte exports. Every
value keeps the unit the export states for it, `health_average` groups by unit
instead of mixing them, and `health_workouts` keeps each workout's duration,
distance and energy in the unit the export states.

Tests: `tests/adapters/apple_health/`.

Docs: [docs/adapters/apple_health.md](../../../../docs/adapters/apple_health.md).
