"""Tests for the Apple Health adapter: streaming, units and filtering."""

from __future__ import annotations

import tracemalloc
import zipfile

import pytest

from legacy2mcp.adapters.apple_health.adapter import AppleHealthAdapter
from legacy2mcp.adapters.apple_health.settings import AppleHealthAdapterSettings
from legacy2mcp.adapters.base import AdapterError

EXPORT = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count" startDate="2024-01-15 07:00:00 +0700" endDate="2024-01-15 08:00:00 +0700" value="1200"/>
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count" startDate="2024-02-01 07:00:00 +0700" endDate="2024-02-01 08:00:00 +0700" value="800"/>
 <Record type="HKQuantityTypeIdentifierRestingHeartRate" sourceName="Watch" unit="count/min" startDate="2024-01-15 07:00:00 +0700" endDate="2024-01-15 07:00:00 +0700" value="60"/>
 <Record type="HKQuantityTypeIdentifierRestingHeartRate" sourceName="Watch" unit="count/min" startDate="2024-01-16 07:00:00 +0700" endDate="2024-01-16 07:00:00 +0700" value="70"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Watch" startDate="2024-01-15 23:00:00 +0700" endDate="2024-01-16 07:00:00 +0700" value="HKCategoryValueSleepAnalysisAsleep"/>
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count" startDate="not a date" value="oops"/>
 <Record sourceName="iPhone" unit="count" value="10"/>
</HealthData>
"""


def _export(tmp_path, body: str = EXPORT, name: str = "export.xml"):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _zipped(tmp_path, body: str = EXPORT):
    path = tmp_path / "export.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("apple_health_export/export.xml", body)
    return path


def _adapter(path, **settings):
    return AppleHealthAdapter("health", AppleHealthAdapterSettings(path=str(path), **settings))


async def test_describe_counts_types_units_and_dates(tmp_path):
    result = await _adapter(_export(tmp_path)).invoke("health_describe", {})
    by_type = {entry["type"]: entry for entry in result["types"]}

    assert result["record_count"] == 6  # the typeless record is not a record
    assert by_type["HKQuantityTypeIdentifierStepCount"]["count"] == 3
    assert by_type["HKQuantityTypeIdentifierStepCount"]["units"] == ["count"]
    assert by_type["HKQuantityTypeIdentifierRestingHeartRate"]["units"] == ["count/min"]
    assert by_type["HKCategoryTypeIdentifierSleepAnalysis"]["units"] == []
    assert by_type["HKQuantityTypeIdentifierStepCount"]["first"].startswith("2024-01-15")


async def test_records_filter_by_type_and_date_range(tmp_path):
    adapter = _adapter(_export(tmp_path))
    everything = await adapter.invoke(
        "health_records", {"type": "HKQuantityTypeIdentifierStepCount"}
    )
    assert everything["matched"] == 3  # the undated one still counts

    january = await adapter.invoke(
        "health_records",
        {"type": "HKQuantityTypeIdentifierStepCount", "start": "2024-01-01", "end": "2024-01-31"},
    )
    assert january["matched"] == 1
    assert january["records"][0]["value"] == "1200"
    assert january["records"][0]["unit"] == "count"


async def test_records_respect_the_limit_and_say_they_truncated(tmp_path):
    adapter = _adapter(_export(tmp_path), max_records_per_call=1)
    result = await adapter.invoke("health_records", {"type": "HKQuantityTypeIdentifierStepCount"})
    assert result["returned"] == 1
    assert result["matched"] == 3
    assert result["truncated"] is True


async def test_type_allowlist_hides_every_other_type(tmp_path):
    adapter = _adapter(_export(tmp_path), types=["HKQuantityTypeIdentifierRestingHeartRate"])
    described = await adapter.invoke("health_describe", {})
    assert [entry["type"] for entry in described["types"]] == [
        "HKQuantityTypeIdentifierRestingHeartRate"
    ]
    steps = await adapter.invoke("health_records", {"type": "HKQuantityTypeIdentifierStepCount"})
    assert steps["matched"] == 0


async def test_average_never_mixes_units(tmp_path):
    adapter = _adapter(_export(tmp_path))
    result = await adapter.invoke("health_average", {"type": "HKQuantityTypeIdentifierStepCount"})
    assert result["skipped_non_numeric"] == 1
    assert result["groups"] == [{"unit": "count", "count": 2, "average": 1000.0}]

    mixed_export = EXPORT.replace(
        'unit="count" startDate="2024-02-01', 'unit="steps" startDate="2024-02-01'
    )
    mixed = await _adapter(_export(tmp_path, mixed_export, "mixed.xml")).invoke(
        "health_average", {"type": "HKQuantityTypeIdentifierStepCount"}
    )
    units = {group["unit"] for group in mixed["groups"]}
    assert units == {"count", "steps"}


async def test_malformed_and_typeless_records_are_skipped(tmp_path):
    adapter = _adapter(_export(tmp_path))
    result = await adapter.invoke("health_records", {"type": "HKQuantityTypeIdentifierStepCount"})
    assert [record["value"] for record in result["records"]].count("oops") == 1
    assert all(record["type"] for record in result["records"])


async def test_reads_a_zip_export(tmp_path):
    adapter = _adapter(_zipped(tmp_path))
    described = await adapter.invoke("health_describe", {})
    assert described["record_count"] == 6


async def test_a_zip_without_an_export_is_an_error(tmp_path):
    path = tmp_path / "empty.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("readme.txt", "nothing here")
    with pytest.raises(AdapterError):
        await _adapter(path).invoke("health_describe", {})


async def test_memory_stays_flat_on_a_large_generated_export(tmp_path):
    """A synthetic export far larger than the small fixture must not grow memory
    with the number of records."""
    records = 40000
    path = tmp_path / "big.xml"
    with path.open("w", encoding="utf-8") as handle:
        handle.write('<?xml version="1.0" encoding="UTF-8"?>\n<HealthData locale="en_US">\n')
        for index in range(records):
            handle.write(
                ' <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" '
                'unit="count" startDate="2024-01-15 07:00:00 +0700" '
                f'endDate="2024-01-15 08:00:00 +0700" value="{index}"/>\n'
            )
        handle.write("</HealthData>\n")

    adapter = _adapter(path)
    tracemalloc.start()
    try:
        described = await adapter.invoke("health_describe", {})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert described["record_count"] == records
    # The file is ~12 MB; a tree would hold every element. Streaming holds the
    # current record and the cleared root only, so the peak stays far below it.
    assert peak < 4 * 1024 * 1024, f"peak memory {peak} bytes"


def test_init_detects_a_zip_export(tmp_path):
    from legacy2mcp.detect import detect

    detection = detect(str(_zipped(tmp_path)))
    assert detection.kind == "apple_health"


def test_init_detects_an_unzipped_export(tmp_path):
    from legacy2mcp.detect import detect

    detection = detect(str(_export(tmp_path)))
    assert detection.kind == "apple_health"


def test_init_does_not_take_an_unrelated_zip(tmp_path):
    import zipfile

    from legacy2mcp.detect import DetectError, detect

    path = tmp_path / "notes.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("readme.txt", "not an export")
    with pytest.raises(DetectError):
        detect(str(path))


def test_init_builds_a_runnable_config(tmp_path):
    from legacy2mcp.cli import _apple_health_config

    config, todos = _apple_health_config(str(_zipped(tmp_path)))
    adapter = config["adapters"][0]
    assert adapter["type"] == "apple_health"
    assert adapter["config"]["path"].endswith("export.zip")
    assert any("types" in todo for todo in todos)


WORKOUTS = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning" sourceName="Watch" duration="31.5" durationUnit="min" totalDistance="5.2" totalDistanceUnit="km" totalEnergyBurned="310" totalEnergyBurnedUnit="kcal" startDate="2024-01-15 06:00:00 +0700" endDate="2024-01-15 06:32:00 +0700"/>
 <Workout workoutActivityType="HKWorkoutActivityTypeYoga" sourceName="Watch" duration="45" durationUnit="min" startDate="2024-02-02 18:00:00 +0700" endDate="2024-02-02 18:45:00 +0700"/>
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="iPhone" unit="count" startDate="2024-01-15 07:00:00 +0700" endDate="2024-01-15 08:00:00 +0700" value="1200"/>
</HealthData>
"""


async def test_workouts_keep_the_unit_of_every_figure(tmp_path):
    adapter = _adapter(_export(tmp_path, WORKOUTS))
    result = await adapter.invoke("health_workouts", {})

    assert result["matched"] == 2  # the Record is not a workout
    running = result["workouts"][0]
    assert running["activity"] == "HKWorkoutActivityTypeRunning"
    assert running["duration"] == "31.5"
    assert running["duration_unit"] == "min"
    assert running["distance"] == "5.2"
    assert running["distance_unit"] == "km"
    assert running["energy"] == "310"
    assert running["energy_unit"] == "kcal"


async def test_workouts_filter_by_activity_name_or_identifier(tmp_path):
    adapter = _adapter(_export(tmp_path, WORKOUTS))
    short = await adapter.invoke("health_workouts", {"activity": "running"})
    assert [w["activity"] for w in short["workouts"]] == ["HKWorkoutActivityTypeRunning"]

    full = await adapter.invoke("health_workouts", {"activity": "HKWorkoutActivityTypeYoga"})
    assert [w["activity"] for w in full["workouts"]] == ["HKWorkoutActivityTypeYoga"]


async def test_workouts_filter_by_date_and_respect_the_limit(tmp_path):
    adapter = _adapter(_export(tmp_path, WORKOUTS))
    january = await adapter.invoke(
        "health_workouts", {"start": "2024-01-01", "end": "2024-01-31"}
    )
    assert january["matched"] == 1
    assert january["workouts"][0]["start"].startswith("2024-01-15")

    capped = await _adapter(_export(tmp_path, WORKOUTS), max_records_per_call=1).invoke(
        "health_workouts", {}
    )
    assert capped["returned"] == 1
    assert capped["matched"] == 2
    assert capped["truncated"] is True


async def test_workouts_read_a_zipped_export(tmp_path):
    adapter = _adapter(_zipped(tmp_path, WORKOUTS))
    result = await adapter.invoke("health_workouts", {"activity": "Yoga"})
    assert result["matched"] == 1
    assert result["workouts"][0]["duration_unit"] == "min"
