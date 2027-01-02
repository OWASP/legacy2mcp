"""Read-only adapter for COBOL data files: a copybook plus the file it describes.

Tools:
  * `<id>_describe` -- the copybook's fields (PIC, JSON type, offset, length), the
    record count, and how many records hold a value that isn't valid.
  * `<id>_rows` -- records as objects, with optional filters (`eq`, `ne`, `contains`,
    `gt`, `gte`, `lt`, `lte`), a field selection and limit/offset paging.

Safety model:
  * Read-only: there is no write tool, and no COBOL is ever run.
  * Exactly the two configured files. Each must really be in the folder its path
    names, so a symlink can't lead to a file somewhere else.
  * Bounded: file size (checked before reading) and rows returned per call.
  * A file that doesn't fit its copybook is an error, never misaligned rows. A
    single invalid value is null, with a note on its row.
  * Values with decimals are exact strings, and filters compare them as `Decimal`.
"""

from __future__ import annotations

import asyncio
import stat
import threading
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.cobol_file.settings import CobolFileAdapterSettings
from legacy2mcp.copybook import Copybook, CopybookError, CopybookField, decode_field, parse_copybook
from legacy2mcp.tabular import FILTER_OPS, matches

MAX_COPYBOOK_BYTES = 1024 * 1024
RDW_LENGTH = 4
NOTES_KEY = "_notes"  # can't clash: a COBOL name never starts with an underscore
_USAGE_NAMES = {"text": "DISPLAY", "zoned": "DISPLAY", "packed": "COMP-3", "binary": "COMP"}


@dataclass
class _Loaded:
    copybook: Copybook
    data: bytes
    header: int  # bytes before each record's data: 0, or the RDW
    invalid_rows: int | None = None  # counted by the first `describe`

    @property
    def count(self) -> int:
        return len(self.data) // (self.copybook.length + self.header)

    def record(self, index: int) -> bytes:
        size = self.copybook.length + self.header
        start = index * size + self.header
        return self.data[start:start + self.copybook.length]


def _confined(configured: str, what: str) -> Path:
    """The real path of a configured file, which must be inside the folder the config names."""
    path = Path(configured).expanduser()
    try:
        folder = path.parent.resolve(strict=True)
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop, before Python 3.13
        raise AdapterError(f"{what} '{path.name}' could not be found or read.") from exc
    if not resolved.is_relative_to(folder):
        raise AdapterError(f"{what} '{path.name}' is a link to a file outside its folder, which isn't allowed.")
    return resolved


def _stat(path: Path, what: str, limit: int, limit_name: str) -> tuple[int, int]:
    """Check the file before it is opened; returns what tells one version of it from the next."""
    try:
        st = path.stat()
    except OSError as exc:
        raise AdapterError(f"{what} '{path.name}' could not be found or read.") from exc
    if not stat.S_ISREG(st.st_mode):
        raise AdapterError(f"{what} '{path.name}' is not a file.")
    if st.st_size > limit:
        raise AdapterError(f"{what} '{path.name}' is {st.st_size} bytes, over {limit_name} ({limit}).")
    return st.st_mtime_ns, st.st_size


def _read(path: Path, what: str, limit: int, limit_name: str) -> bytes:
    try:
        with path.open("rb") as fh:
            raw = fh.read(limit + 1)
    except OSError as exc:
        raise AdapterError(f"{what} '{path.name}' could not be found or read.") from exc
    if len(raw) > limit:  # it grew after its size was checked
        raise AdapterError(f"{what} '{path.name}' is over {limit_name} ({limit}).")
    return raw


def _check_records(data: bytes, length: int, record_format: str, name: str) -> None:
    """Every record must be exactly as long as the copybook says."""
    if record_format == "fixed":
        if len(data) % length:
            raise AdapterError(
                f"'{name}' doesn't match its copybook: {len(data)} bytes isn't a whole number of {length}-byte "
                f"records. Check the copybook and record_format, and that the file was transferred in binary mode."
            )
        return
    position = number = 0
    while position < len(data):
        number += 1
        rdw = data[position:position + RDW_LENGTH]
        size = int.from_bytes(rdw[:2], "big")
        if len(rdw) < RDW_LENGTH or rdw[2:] != b"\0\0" or size < RDW_LENGTH or position + size > len(data):
            raise AdapterError(
                f"Record {number} of '{name}' (byte {position}) doesn't start with a valid record descriptor word. "
                f"Check record_format; block descriptors and spanned records aren't supported."
            )
        if size - RDW_LENGTH != length:
            raise AdapterError(
                f"'{name}' doesn't match its copybook: record {number} has {size - RDW_LENGTH} bytes of data, "
                f"but the copybook describes {length}."
            )
        position += size


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")  # str() switches to an exponent for small values
    if isinstance(value, list):
        return [_json_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _json_value(v) for k, v in value.items()}
    return value


def _json_type(f: CopybookField) -> str:
    if f.kind == "group":
        return "object"
    return "string" if f.kind == "text" or f.scale else "integer"


def _summary_type(f: CopybookField) -> str:
    kind = "decimal string" if f.scale else _json_type(f)
    return f"array of {kind}" if f.occurs else kind


def _describe_field(f: CopybookField) -> dict[str, Any]:
    out: dict[str, Any] = {"name": f.name, "type": "array" if f.occurs else _json_type(f)}
    if f.occurs:
        out["item_type"] = _json_type(f)
        out["occurs"] = f.occurs
    if f.kind != "group":
        out["pic"] = f.picture
        out["usage"] = _USAGE_NAMES[f.kind]
    if f.scale:
        out["format"] = "decimal"
    out["offset"] = f.offset
    out["length"] = f.length * (f.occurs or 1)
    if f.fields:
        out["item_length"] = f.length
        out["fields"] = [_describe_field(inner) for inner in f.fields]  # offsets within one item
    return out


def _filter_value(f: CopybookField, op: str, value: Any) -> Any:
    """A filter's value, as an exact Decimal when it is compared with a number."""
    if f.kind == "text" or op == "contains" or value is None:
        return value
    try:
        # A JSON number arrives as a float; its shortest text is the number that was sent.
        number = Decimal(str(value).strip())
    except InvalidOperation:
        number = None
    if isinstance(value, bool) or number is None or not number.is_finite():
        raise AdapterError(f"The filter on '{f.name}' needs a number.")
    return number


def _matches(value: Any, op: str, wanted: Any) -> bool:
    if value is None or wanted is None:  # null equals only null, and is never greater or smaller
        same = value is None and wanted is None
        return same if op == "eq" else (not same if op == "ne" else False)
    if isinstance(wanted, Decimal):
        # int and Decimal compare exactly with a Decimal, whatever their size.
        return {"eq": value == wanted, "ne": value != wanted, "gt": value > wanted, "gte": value >= wanted,
                "lt": value < wanted, "lte": value <= wanted}[op]
    return matches(_json_value(value) if op == "contains" else value, op, wanted)


class CobolFileAdapter(BaseAdapter):
    """Read-only access to one COBOL data file through its copybook."""

    adapter_type = "cobol_file"

    def __init__(self, adapter_id: str, settings: CobolFileAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._source = Path(settings.data).name
        self._lock = threading.Lock()
        self._cache_key: tuple[Any, ...] | None = None
        self._loaded: _Loaded | None = None

    # --- loading -------------------------------------------------------------

    def _load(self) -> _Loaded:
        """Both files, read again when either one's size or modification time changes."""
        limit = self.settings.max_file_bytes
        copybook_limit = (MAX_COPYBOOK_BYTES, "the limit for a copybook")
        copybook_path = _confined(self.settings.copybook, "Copybook")
        data_path = _confined(self.settings.data, "Data file")
        key = (
            copybook_path, _stat(copybook_path, "Copybook", *copybook_limit),
            data_path, _stat(data_path, "Data file", limit, "max_file_bytes"),
        )
        with self._lock:
            if self._loaded is None or key != self._cache_key:
                raw = _read(copybook_path, "Copybook", *copybook_limit)
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = raw.decode("latin-1")  # accents in comments; names and clauses are plain ASCII
                try:
                    copybook = parse_copybook(text)
                except CopybookError as exc:
                    raise AdapterError(f"'{copybook_path.name}': {exc}") from exc
                data = _read(data_path, "Data file", limit, "max_file_bytes")
                _check_records(data, copybook.length, self.settings.record_format, data_path.name)
                header = RDW_LENGTH if self.settings.record_format == "variable" else 0
                self._loaded, self._cache_key = _Loaded(copybook, data, header), key
            return self._loaded

    # --- tools ---------------------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        loaded = self._load()
        fields = loaded.copybook.fields
        names = [f.name for f in fields]
        metadata = {"adapter_type": self.adapter_type, "side_effect": "read", "confidence": "high",
                    "file": self._source}
        listed = ", ".join(f"{f.name} ({_summary_type(f)})" for f in fields[:40])
        if len(fields) > 40:
            listed += f", ... ({len(fields)} fields in all)"
        properties: dict[str, Any] = {
            "fields": {
                "type": "array",
                "description": "Only return these fields (default: all).",
                "items": {"type": "string", "enum": names},
                "uniqueItems": True,
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": self.settings.max_rows_per_call},
            "offset": {"type": "integer", "minimum": 0},
        }
        filterable = [f.name for f in fields if not f.occurs]
        if filterable:
            properties["filters"] = {
                "type": "array",
                "description": "All filters must match (AND).",
                "items": {
                    "type": "object",
                    "properties": {
                        "column": {"type": "string", "enum": filterable},
                        "op": {"type": "string", "enum": list(FILTER_OPS)},
                        "value": {"type": ["string", "number", "null"]},
                    },
                    "required": ["column", "op", "value"],
                    "additionalProperties": False,
                },
            }
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_describe",
                description=(
                    f"List the fields of the COBOL data file '{self._source}' with their PIC, type, offset and "
                    f"length, the record count, and how many records have an invalid value."
                ),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                metadata=dict(metadata),
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_rows",
                description=(
                    f"Read records of '{self._source}' as rows ({loaded.count} records). Fields: {listed}. "
                    f"Filter with column/op/value; numbers compare exactly and text ignores case. An invalid value "
                    f"is null, and the row's {NOTES_KEY} says why."
                ),
                input_schema={"type": "object", "properties": properties, "additionalProperties": False},
                metadata=metadata,
            ),
        ]

    def _count_invalid(self, loaded: _Loaded) -> int:
        if loaded.invalid_rows is None:
            count = 0
            for index in range(loaded.count):
                record, errors = loaded.record(index), []
                for f in loaded.copybook.fields:
                    decode_field(f, record, self.settings.encoding, errors)
                count += bool(errors)
            loaded.invalid_rows = count
        return loaded.invalid_rows

    def _describe(self) -> dict[str, Any]:
        loaded = self._load()
        return {
            "file": self._source,
            "copybook": Path(self.settings.copybook).name,
            "encoding": self.settings.encoding,
            "record_format": self.settings.record_format,
            "record_length": loaded.copybook.length,
            "record_count": loaded.count,
            "invalid_record_count": self._count_invalid(loaded),
            "fields": [_describe_field(f) for f in loaded.copybook.fields],
        }

    def _rows(self, arguments: dict[str, Any]) -> dict[str, Any]:
        loaded = self._load()
        encoding = self.settings.encoding
        by_name = {f.name: f for f in loaded.copybook.fields}

        def known(name: str) -> CopybookField:
            if name not in by_name:  # the schema already checks; the copybook may have changed since
                raise AdapterError(f"Unknown field '{name}' (has the copybook changed since the server started?).")
            return by_name[name]

        filters = []
        for item in arguments.get("filters") or []:
            f = known(item["column"])
            if f.occurs:
                raise AdapterError(f"'{f.name}' is an array and can't be filtered.")
            filters.append((f, item["op"], _filter_value(f, item["op"], item["value"])))
        selected = [known(name) for name in arguments.get("fields") or by_name]
        limit = min(arguments.get("limit") or self.settings.max_rows_per_call, self.settings.max_rows_per_call)
        offset = arguments.get("offset") or 0

        # Only the fields being filtered are decoded for the whole file, and only the page's rows in full.
        matching: range | list[int] = range(loaded.count)
        if filters:
            matching = [
                i for i in matching
                if all(_matches(decode_field(f, loaded.record(i), encoding, []), op, wanted) for f, op, wanted in filters)
            ]
        rows = []
        for index in matching[offset:offset + limit]:
            errors: list[str] = []
            record = loaded.record(index)
            row = {f.name: _json_value(decode_field(f, record, encoding, errors)) for f in selected}
            if errors:
                row[NOTES_KEY] = errors
            rows.append(row)
        result: dict[str, Any] = {
            "file": self._source,
            "fields": [f.name for f in selected],
            "rows": rows,
            "total_matching": len(matching),
            "offset": offset,
            "returned": len(rows),
        }
        if offset + len(rows) < len(matching):
            result["next_offset"] = offset + len(rows)
        return result

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == f"{self.adapter_id}_describe":
            return await asyncio.to_thread(self._describe)
        if tool_name == f"{self.adapter_id}_rows":
            return await asyncio.to_thread(self._rows, arguments)
        raise AdapterError(f"Unknown tool '{tool_name}'.")
