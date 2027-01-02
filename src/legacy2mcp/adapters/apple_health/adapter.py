"""Read-only Apple Health adapter: an iPhone's `export.zip` as health tools.

The export is read as a stream. Exports are often several gigabytes, so the
adapter never builds the tree: `defusedxml`'s `iterparse` walks it, each
`Record` is turned into a dict and cleared, and the processed children are
dropped from the root as the walk goes on, which keeps memory flat.
"""

from __future__ import annotations

import contextlib
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from defusedxml import ElementTree as DefusedET

from legacy2mcp.adapters.apple_health.settings import AppleHealthAdapterSettings
from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition

# The Health app writes "2024-01-15 08:00:00 +0700"; an unzipped file edited
# elsewhere may carry no offset.
_DATE_FORMATS = ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d")
# How many processed children to keep on the root before dropping them.
_CLEAR_EVERY = 1000
_EXPORT_MEMBER = "apple_health_export/export.xml"
_ACTIVITY_PREFIX = "HKWorkoutActivityType"


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


class AppleHealthAdapter(BaseAdapter):
    adapter_type = "apple_health"

    def __init__(self, adapter_id: str, settings: AppleHealthAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.path = Path(settings.path).expanduser()
        self._wanted = set(settings.types) or None

    # -- source ---------------------------------------------------------

    @contextlib.contextmanager
    def _stream(self) -> Iterator[Any]:
        if not self.path.exists():
            raise AdapterError(f"Apple Health export not found: {self.path}")
        if self.path.suffix.lower() == ".zip":
            with zipfile.ZipFile(self.path) as archive:
                members = [
                    name for name in archive.namelist() if name.lower().endswith("export.xml")
                ]
                if not members:
                    raise AdapterError("The zip contains no export.xml.")
                member = _EXPORT_MEMBER if _EXPORT_MEMBER in members else members[0]
                with archive.open(member) as stream:
                    yield stream
            return
        with self.path.open("rb") as stream:
            yield stream

    def _elements(
        self, tag: str, build: Callable[[Any], dict[str, Any] | None]
    ) -> Iterator[dict[str, Any]]:
        """Every `<tag>` element the export holds, one dict at a time.

        The walk is shared by records and workouts so both stay streaming: the
        element is turned into a dict, cleared, and the processed children are
        dropped from the root, which keeps memory flat on a multi-gigabyte
        export.
        """
        with self._stream() as stream:
            root = None
            try:
                for event, elem in DefusedET.iterparse(stream, events=("start", "end")):
                    if event == "start":
                        if root is None:
                            root = elem
                        continue
                    if elem.tag != tag:
                        continue
                    item = build(elem)
                    elem.clear()
                    if root is not None and len(root) >= _CLEAR_EVERY:
                        root.clear()
                    if item is not None:
                        yield item
            except DefusedET.ParseError as exc:
                raise AdapterError(f"The export is not readable XML: {exc}") from exc

    def _records(self) -> Iterator[dict[str, Any]]:
        """Every Record the type allowlist keeps, streamed from the export."""
        for record in self._elements("Record", _record):
            if self._wanted is not None and record["type"] not in self._wanted:
                continue
            yield record

    def _workout_records(self) -> Iterator[dict[str, Any]]:
        """Every Workout in the export, streamed from the export."""
        yield from self._elements("Workout", _workout)

    # -- tools ----------------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_describe",
                description=(
                    "Record types present in the Apple Health export, with how many "
                    "records each has, its units and its date range."
                ),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_records",
                description=(
                    "Read records of one type, optionally between two dates. Every value "
                    "keeps the unit the export states for it."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "description": "Record type, e.g. HKQuantityTypeIdentifierStepCount.",
                        },
                        "start": {
                            "type": "string",
                            "description": "Earliest start date, YYYY-MM-DD.",
                        },
                        "end": {"type": "string", "description": "Latest start date, YYYY-MM-DD."},
                        "source": {
                            "type": "string",
                            "description": "Only records from this source name.",
                        },
                        "limit": {"type": "integer", "minimum": 1},
                    },
                    "required": ["type"],
                    "additionalProperties": False,
                },
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_average",
                description=(
                    "Average of one numeric record type, grouped by unit. Units are never "
                    "mixed: each unit gets its own average."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "start": {
                            "type": "string",
                            "description": "Earliest start date, YYYY-MM-DD.",
                        },
                        "end": {"type": "string", "description": "Latest start date, YYYY-MM-DD."},
                    },
                    "required": ["type"],
                    "additionalProperties": False,
                },
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_workouts",
                description=(
                    "Workouts in the export: activity, duration, distance and energy, "
                    "each with the unit the export states for it."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "start": {
                            "type": "string",
                            "description": "Earliest workout start date, YYYY-MM-DD.",
                        },
                        "end": {
                            "type": "string",
                            "description": "Latest workout start date, YYYY-MM-DD.",
                        },
                        "activity": {
                            "type": "string",
                            "description": (
                                "Only this activity, e.g. HKWorkoutActivityTypeRunning "
                                "or just Running."
                            ),
                        },
                        "limit": {"type": "integer", "minimum": 1},
                    },
                    "additionalProperties": False,
                },
            ),
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        name = (
            tool_name[len(f"{self.adapter_id}_") :]
            if tool_name.startswith(f"{self.adapter_id}_")
            else tool_name
        )
        if name == "describe":
            return self._describe()
        if name == "records":
            return self._records_tool(arguments)
        if name == "average":
            return self._average(arguments)
        if name == "workouts":
            return self._workouts_tool(arguments)
        raise AdapterError(f"Unknown tool: {tool_name}")

    # -- tool bodies ----------------------------------------------------

    def _describe(self) -> dict[str, Any]:
        summary: dict[str, dict[str, Any]] = {}
        total = 0
        for record in self._records():
            total += 1
            entry = summary.setdefault(
                record["type"], {"count": 0, "units": set(), "first": None, "last": None}
            )
            entry["count"] += 1
            if record["unit"]:
                entry["units"].add(record["unit"])
            started = _parse_date(record["start"])
            if started is not None:
                if entry["first"] is None or started < entry["first"]:
                    entry["first"] = started
                if entry["last"] is None or started > entry["last"]:
                    entry["last"] = started
        return {
            "source": str(self.path),
            "record_count": total,
            "types": [
                {
                    "type": record_type,
                    "count": entry["count"],
                    "units": sorted(entry["units"]),
                    "first": entry["first"].isoformat() if entry["first"] else None,
                    "last": entry["last"].isoformat() if entry["last"] else None,
                }
                for record_type, entry in sorted(summary.items())
            ],
        }

    def _records_tool(self, arguments: dict[str, Any]) -> dict[str, Any]:
        record_type = arguments.get("type")
        if not record_type:
            raise AdapterError("type is required.")
        start = _parse_date(arguments.get("start"))
        end = _parse_date(arguments.get("end"))
        source = arguments.get("source")
        limit = min(
            int(arguments.get("limit") or self.settings.max_records_per_call),
            self.settings.max_records_per_call,
        )
        found: list[dict[str, Any]] = []
        matched = 0
        for record in self._records():
            if record["type"] != record_type:
                continue
            if source and record["source"] != source:
                continue
            started = _parse_date(record["start"])
            if start is not None and (started is None or started.date() < start.date()):
                continue
            if end is not None and (started is None or started.date() > end.date()):
                continue
            matched += 1
            if len(found) < limit:
                found.append(record)
        return {
            "type": record_type,
            "matched": matched,
            "returned": len(found),
            "truncated": matched > len(found),
            "records": found,
        }

    def _workouts_tool(self, arguments: dict[str, Any]) -> dict[str, Any]:
        start = _parse_date(arguments.get("start"))
        end = _parse_date(arguments.get("end"))
        activity = (arguments.get("activity") or "").strip()
        limit = min(
            int(arguments.get("limit") or self.settings.max_records_per_call),
            self.settings.max_records_per_call,
        )
        found: list[dict[str, Any]] = []
        matched = 0
        for workout in self._workout_records():
            if activity and not _activity_matches(workout["activity"], activity):
                continue
            started = _parse_date(workout["start"])
            if start is not None and (started is None or started.date() < start.date()):
                continue
            if end is not None and (started is None or started.date() > end.date()):
                continue
            matched += 1
            if len(found) < limit:
                found.append(workout)
        return {
            "matched": matched,
            "returned": len(found),
            "truncated": matched > len(found),
            "workouts": found,
        }

    def _average(self, arguments: dict[str, Any]) -> dict[str, Any]:
        record_type = arguments.get("type")
        if not record_type:
            raise AdapterError("type is required.")
        start = _parse_date(arguments.get("start"))
        end = _parse_date(arguments.get("end"))
        groups: dict[str | None, dict[str, float]] = {}
        skipped = 0
        for record in self._records():
            if record["type"] != record_type:
                continue
            started = _parse_date(record["start"])
            if start is not None and (started is None or started.date() < start.date()):
                continue
            if end is not None and (started is None or started.date() > end.date()):
                continue
            try:
                value = float(record["value"])
            except (TypeError, ValueError):
                skipped += 1
                continue
            group = groups.setdefault(record["unit"], {"count": 0, "total": 0.0})
            group["count"] += 1
            group["total"] += value
        return {
            "type": record_type,
            "skipped_non_numeric": skipped,
            "groups": [
                {
                    "unit": unit,
                    "count": int(group["count"]),
                    "average": group["total"] / group["count"],
                }
                for unit, group in sorted(groups.items(), key=lambda item: str(item[0]))
            ],
            "note": "Units are never mixed; each unit has its own average.",
        }


def _record(elem: Any) -> dict[str, Any] | None:
    """One `<Record>` element as a dict, or None when it carries no type."""
    record_type = elem.get("type")
    if not record_type:
        return None
    return {
        "type": record_type,
        "source": elem.get("sourceName"),
        "unit": elem.get("unit"),
        "value": elem.get("value"),
        "start": elem.get("startDate"),
        "end": elem.get("endDate"),
    }


def _activity_matches(value: str | None, wanted: str) -> bool:
    """Whether a Workout's activity attribute is the one asked for.

    The export writes the full identifier (`HKWorkoutActivityTypeRunning`); a
    caller may pass either that or the bare name after the prefix.
    """
    if not value:
        return False
    short = value[len(_ACTIVITY_PREFIX) :] if value.startswith(_ACTIVITY_PREFIX) else value
    return wanted.casefold() in (value.casefold(), short.casefold())


def _workout(elem: Any) -> dict[str, Any]:
    """One `<Workout>` element as a dict, keeping the unit of every figure."""
    return {
        "activity": elem.get("workoutActivityType"),
        "source": elem.get("sourceName"),
        "duration": elem.get("duration"),
        "duration_unit": elem.get("durationUnit"),
        "distance": elem.get("totalDistance"),
        "distance_unit": elem.get("totalDistanceUnit"),
        "energy": elem.get("totalEnergyBurned"),
        "energy_unit": elem.get("totalEnergyBurnedUnit"),
        "start": elem.get("startDate"),
        "end": elem.get("endDate"),
    }
