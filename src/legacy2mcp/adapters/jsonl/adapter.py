"""Read-only JSON Lines adapter: `.jsonl` / `.ndjson` files, and `.json` files
holding an array of objects.

Tools:
  * `<id>_describe` -- the fields with inferred types, the row count, and how
    many lines were skipped.
  * `<id>_rows` -- the original objects, with the spreadsheet adapter's filters
    (`eq`, `ne`, `contains`, `gt`, `gte`, `lt`, `lte`), a field selection and
    limit/offset paging.

A nested field is named by a dotted path (`customer.country`). A dot that is
part of a key is written `\\.`, so `{"a.b": 1}` is `a\\.b` and never the same
field as `{"a": {"b": 1}}`, which is `a.b`.

Safety model:
  * Read-only: there is no write tool, and exactly one configured file.
  * Bounded: file size, rows loaded, rows and bytes returned, and the time a
    call may take are all capped, and a cut result says so.
  * A line that isn't a JSON object is skipped and counted, never fatal, and
    its text is never echoed.
  * The file is re-read when its size or modification time changes.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import math
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import JsonlAdapterSettings
from legacy2mcp.tabular import (
    Sheet,
    column_summary,
    column_type,
    matches,
    rows_input_schema,
    value_type,
)

# Objects used as maps (`{"user_123": ...}`) can have any number of keys, so the
# fields listed to the model are capped; the rest can still be filtered on.
MAX_LISTED_FIELDS = 200
MAX_FIELD_PATH = 200
# Values looked at per field to infer its type.
TYPE_SAMPLE = 1000
MAX_NESTING = 100
MAX_LEFT_OUT_NAMES = 10
_CHUNK = 64 * 1024
_MISSING = object()


# --- field paths ----------------------------------------------------------------


def escape_key(key: str) -> str:
    return key.replace("\\", "\\\\").replace(".", "\\.")


def split_path(path: str) -> list[str]:
    """`customer.country` -> [customer, country]; `a\\.b` -> [a.b]."""
    parts, current, chars = [], [], iter(path)
    for ch in chars:
        if ch == "\\":
            current.append(next(chars, "\\"))
        elif ch == ".":
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def lookup(row: dict[str, Any], parts: list[str]) -> Any:
    value: Any = row
    for part in parts:
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


# --- reading --------------------------------------------------------------------


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("number out of range")
    return number


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


# Python's parser also takes NaN and Infinity, which are not JSON and would make
# the tool's own answer unreadable to other parsers.
_DECODER = json.JSONDecoder(parse_float=_finite, parse_constant=_no_constant)


def _nested_too_deep(value: Any) -> bool:
    level = [value]
    for _ in range(MAX_NESTING):
        level = [
            child
            for item in level
            for child in (item.values() if isinstance(item, dict) else item)
            if isinstance(child, (dict, list))
        ]
        if not level:
            return False
    return True


@dataclass
class _File:
    rows: list[dict[str, Any]] = field(default_factory=list)
    types: dict[str, str] = field(default_factory=dict)
    skipped: int = 0
    truncated: bool = False
    more_fields: bool = False


def _iter_lines(fh: BinaryIO) -> Iterator[Any]:
    """Each non-blank line as a value, or _MISSING for one that isn't JSON."""
    for number, raw in enumerate(fh):
        if number == 0:
            raw = raw.removeprefix(codecs.BOM_UTF8)
        if not raw.strip():
            continue
        try:
            yield _DECODER.decode(raw.decode("utf-8"))
        except (ValueError, RecursionError):  # JSONDecodeError and UnicodeDecodeError are ValueErrors
            yield _MISSING


def _iter_array(fh: BinaryIO, name: str) -> Iterator[Any]:
    """The elements of a JSON array, parsed one at a time from a growing buffer."""
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    buffer, pos, at_end = "", 0, False

    def read_more() -> None:
        # Doubles with the pending text, so one huge element isn't re-parsed too often.
        nonlocal buffer, pos, at_end
        chunk = fh.read(max(_CHUNK, len(buffer) - pos))
        try:
            buffer = buffer[pos:] + decoder.decode(chunk, final=not chunk)
        except UnicodeDecodeError as exc:
            raise AdapterError(f"'{name}' is not valid UTF-8 text.") from exc
        pos, at_end = 0, not chunk

    def next_char() -> str:
        nonlocal pos
        while True:
            while pos < len(buffer) and buffer[pos] in " \t\r\n":
                pos += 1
            if pos < len(buffer) or at_end:
                return buffer[pos:pos + 1]
            read_more()

    damaged = AdapterError(f"'{name}' is not valid JSON: the array is damaged or cut off.")
    first = next_char()
    if first != "[":
        hint = " If it has one object per line, rename it to .jsonl." if first == "{" else ""
        raise AdapterError(f"'{name}' must hold a JSON array of objects, like [{{...}}, {{...}}].{hint}")
    pos += 1
    if next_char() == "]":
        return
    while True:
        next_char()
        while True:
            try:
                value, end = _DECODER.raw_decode(buffer, pos)
            except RecursionError:
                raise damaged from None
            except ValueError:
                end = None
            # A number that touches the end of the buffer may go on in the next chunk.
            if end is not None and (end < len(buffer) or at_end):
                break
            if at_end:
                raise damaged
            read_more()
        pos = end
        yield value
        separator = next_char()
        pos += 1
        if separator == "]":
            return
        if separator != ",":
            raise damaged


def _collect_fields(row: dict[str, Any], kinds: dict[str, set[str]], seen: dict[str, int]) -> bool:
    """Add a row's fields, top level first. True if some were left off the list."""
    left_off = False
    level: list[tuple[str, dict[str, Any]]] = [("", row)]
    while level:
        deeper: list[tuple[str, dict[str, Any]]] = []
        for prefix, obj in level:
            for key, value in obj.items():
                path = prefix + escape_key(key)
                if path not in kinds:
                    if len(kinds) >= MAX_LISTED_FIELDS or len(path) > MAX_FIELD_PATH:
                        left_off = True
                        continue
                    kinds[path], seen[path] = set(), 0
                if isinstance(value, dict):
                    deeper.append((path + ".", value))
                if value is not None and seen[path] < TYPE_SAMPLE:
                    seen[path] += 1
                    kinds[path].add(_kind(value))
        level = deeper
    return left_off


def _kind(value: Any) -> str:
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return value_type(value)


def _type(kinds: set[str]) -> str:
    if len(kinds) > 1 and kinds & {"object", "array"}:
        return "mixed"
    return column_type(kinds)


class _Deadline:
    def __init__(self, seconds: float, name: str):
        self._end = time.monotonic() + seconds
        self._message = f"Reading '{name}' took longer than timeout_seconds ({seconds:g})."

    def check(self) -> None:
        if time.monotonic() > self._end:
            raise AdapterError(self._message)


def read_file(path: Path, settings: JsonlAdapterSettings, deadline: _Deadline) -> _File:
    out = _File()
    kinds: dict[str, set[str]] = {}
    seen: dict[str, int] = {}
    is_array = path.suffix.lower() == ".json"
    try:
        with path.open("rb") as fh:
            if fh.read(2) in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
                raise AdapterError(f"'{path.name}' is UTF-16 text; save it as UTF-8.")
            fh.seek(0)
            for value in _iter_array(fh, path.name) if is_array else _iter_lines(fh):
                deadline.check()
                if not isinstance(value, dict) or _nested_too_deep(value):
                    out.skipped += 1
                    continue
                if len(out.rows) >= settings.max_rows_loaded:
                    out.truncated = True
                    break
                out.rows.append(value)
                out.more_fields |= _collect_fields(value, kinds, seen)
    except OSError as exc:
        raise AdapterError(f"'{path.name}' could not be read.") from exc
    if is_array and out.skipped and not out.rows:
        raise AdapterError(f"'{path.name}' is a JSON array, but not of objects; expected [{{...}}, {{...}}].")
    out.types = {path_: _type(found) for path_, found in kinds.items()}
    return out


# --- querying -------------------------------------------------------------------


def _matches(value: Any, op: str, wanted: Any) -> bool:
    if value is _MISSING:
        value = None
    if wanted is None:  # null finds a missing or null field, and nothing else
        return {"eq": value is None, "ne": value is not None}.get(op, False)
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return matches(value, op, wanted)


def _size(value: Any) -> int:
    return len(json.dumps(value))  # as the server sends it: ASCII only, so characters are bytes


def _fit(row: dict[str, Any], cap: int) -> tuple[dict[str, Any], dict[str, Any] | None, int]:
    """The row, without its largest fields if it is over `cap` bytes; a note
    naming them; and the size of both."""
    row_bytes = size = _size(row)
    if size <= cap:
        return row, None, size
    note: dict[str, Any] = {}
    sizes = {key: _size(key) + _size(value) + 4 for key, value in row.items()}
    kept, left_out = dict(row), []
    for key in sorted(sizes, key=lambda k: sizes[k], reverse=True):
        del kept[key]
        left_out.append(key)
        size -= sizes[key]
        note = {
            "row_bytes": row_bytes,
            "left_out": [k[:40] for k in left_out[:MAX_LEFT_OUT_NAMES]],
            "left_out_count": len(left_out),
        }
        if size <= cap and _size(kept) + _size(note) <= cap:
            break
    return kept, note, _size(kept) + _size(note)


class JsonlAdapter(BaseAdapter):
    """Read-only access to one JSON Lines file or JSON array file."""

    adapter_type = "jsonl"

    def __init__(self, adapter_id: str, settings: JsonlAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._path = Path(settings.path).expanduser()
        self._lock = threading.Lock()
        self._cache_key: tuple[int, int] | None = None
        self._file = _File()

    def _load(self) -> _File:
        name = self._path.name
        try:
            st = self._path.stat()
        except OSError as exc:
            raise AdapterError(f"JSON file '{name}' could not be found or read.") from exc
        if not self._path.is_file():
            raise AdapterError(f"'{name}' is not a file.")
        if st.st_size > self.settings.max_file_bytes:
            raise AdapterError(f"'{name}' is {st.st_size} bytes, over max_file_bytes ({self.settings.max_file_bytes}).")
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            if key != self._cache_key:
                deadline = _Deadline(self.settings.timeout_seconds, name)
                self._file, self._cache_key = read_file(self._path, self.settings, deadline), key
            return self._file

    # --- tools ---------------------------------------------------------------

    def _input_schema(self, file: _File) -> dict[str, Any]:
        """The spreadsheet rows schema, with `columns` called `fields`."""
        schema = rows_input_schema(self._sheet(file), self.settings.max_rows_per_call)
        properties = schema["properties"]
        properties["fields"] = properties.pop("columns")
        properties["fields"]["description"] = (
            "Only return these fields, keyed by their path (default: the whole original object)."
        )
        column = properties["filters"]["items"]["properties"]["column"]
        column["description"] = "A field. Dots go into nested objects; a dot inside a key is written \\."
        if file.more_fields or not file.types:  # the listed fields aren't all there are
            for name in (column, properties["fields"]["items"]):
                del name["enum"]
        return schema

    def _sheet(self, file: _File) -> Sheet:
        return Sheet(name=self._path.name, tool_suffix="", columns=list(file.types), types=file.types, rows=[])

    def discover_tools(self) -> list[ToolDefinition]:
        file = self._load()
        source = self._path.name
        metadata = {"adapter_type": self.adapter_type, "side_effect": "read", "confidence": "high", "file": source}
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_describe",
                description=(
                    f"List the fields of the JSON file '{source}' with their inferred types, the row count and "
                    f"how many lines were skipped. Call this first to see what can be filtered."
                ),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                metadata=dict(metadata),
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_rows",
                description=(
                    f"Read the objects in '{source}' ({len(file.rows)} rows). "
                    f"Fields: {column_summary(self._sheet(file)) or 'none yet'}. "
                    f"Filter with column/op/value; text comparisons ignore case."
                ),
                input_schema=self._input_schema(file),
                metadata=dict(metadata),
            ),
        ]

    def _notes(self, file: _File) -> list[str]:
        notes = []
        if file.truncated:
            notes.append("The file has more rows than max_rows_loaded; rows past that point are not searched.")
        if file.skipped:
            notes.append(f"{file.skipped} line(s) or item(s) that aren't a JSON object were skipped.")
        return notes

    def _describe(self) -> dict[str, Any]:
        file = self._load()
        notes = self._notes(file)
        if file.more_fields:
            notes.append(f"Only the first {len(file.types)} fields are listed; the others can be used by their path.")
        return {
            "file": self._path.name,
            "row_count": len(file.rows),
            "skipped": file.skipped,
            "fields": [{"name": name, "type": kind} for name, kind in file.types.items()],
            **({"notes": notes} if notes else {}),
        }

    def _rows(self, arguments: dict[str, Any]) -> dict[str, Any]:
        file = self._load()
        deadline = _Deadline(self.settings.timeout_seconds, self._path.name)
        filters = arguments.get("filters") or []
        selected = arguments.get("fields") or []
        paths = {name: split_path(name) for name in [*(f["column"] for f in filters), *selected]}
        for name, parts in paths.items():
            if name not in file.types and not (
                file.more_fields and any(lookup(row, parts) is not _MISSING for row in file.rows)
            ):
                raise AdapterError(
                    f"No field '{name[:MAX_FIELD_PATH]}' in '{self._path.name}'. A dot goes into a nested object; "
                    f"a dot that is part of a key is written \\. (see {self.adapter_id}_describe)."
                )

        matching = []
        for row in file.rows:
            deadline.check()
            if all(_matches(lookup(row, paths[f["column"]]), f["op"], f["value"]) for f in filters):
                matching.append(row)

        limit = min(arguments.get("limit") or self.settings.max_rows_per_call, self.settings.max_rows_per_call)
        offset = arguments.get("offset") or 0
        budget = self.settings.max_bytes_per_call
        row_cap = min(self.settings.max_bytes_per_row, budget)
        rows: list[dict[str, Any]] = []
        cut_rows: list[dict[str, Any]] = []
        notes = self._notes(file)
        for row in matching[offset:offset + limit]:
            deadline.check()
            if selected:
                found = {name: lookup(row, paths[name]) for name in selected}
                row = {name: None if value is _MISSING else value for name, value in found.items()}
            kept, cut, size = _fit(row, row_cap)
            if size > budget:
                notes.append("Fewer rows than asked for: the result reached max_bytes_per_call. Go on from next_offset.")
                break
            budget -= size
            if cut:
                cut_rows.append({"row": len(rows), **cut})
            rows.append(kept)

        result: dict[str, Any] = {
            "file": self._path.name,
            "rows": rows,
            "total_matching": len(matching),
            "offset": offset,
            "returned": len(rows),
        }
        if offset + len(rows) < len(matching):
            result["next_offset"] = offset + len(rows)
        if cut_rows:
            result["cut_rows"] = cut_rows
            notes.append(
                "The rows in cut_rows (by position in rows) were too big, so their largest fields were left out. "
                "Use fields to ask for smaller parts, or raise max_bytes_per_row."
            )
        if notes:
            result["notes"] = notes
        return result

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == f"{self.adapter_id}_describe":
            return await asyncio.to_thread(self._describe)
        if tool_name == f"{self.adapter_id}_rows":
            return await asyncio.to_thread(self._rows, arguments)
        raise AdapterError(f"Unknown tool '{tool_name}'.")
