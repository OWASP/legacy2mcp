"""Read-only spreadsheet adapter: Excel workbooks (.xlsx/.xlsm) and CSV/TSV files.

Tools:
  * `<id>_describe` -- the exposed sheets, their columns, inferred column
    types and row counts.
  * `<id>_<sheet>_rows` (one per sheet) -- rows as objects, with optional
    column filters (`eq`, `ne`, `contains`, `gt`, `gte`, `lt`, `lte`), a
    column selection and limit/offset paging.

Safety model:
  * Read-only: there is no write tool. Formula cells are read as their last
    cached value and never evaluated; macros in .xlsm files are never run.
  * Exactly one configured file; for Excel, an optional sheet allowlist.
  * Bounded: file size, rows loaded per sheet and rows returned per call are
    all capped, and a cut result says so.
  * The file is re-read when its size or modification time changes, so the
    tools follow edits without a restart.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import SpreadsheetAdapterSettings

logger = logging.getLogger("legacy2mcp.adapters.spreadsheet")

FILTER_OPS = ("eq", "ne", "contains", "gt", "gte", "lt", "lte")
_MAX_TOOL_NAME = 64
_BOOL_WORDS = {"true": True, "false": False, "yes": True, "no": False}
_INT_RE = re.compile(r"^[+-]?\d+$")
_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?)?$")


@dataclass
class Sheet:
    name: str
    tool_suffix: str
    columns: list[str]
    types: dict[str, str]
    rows: list[dict[str, Any]]
    truncated: bool = False
    notes: list[str] = field(default_factory=list)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "sheet"


def _header_names(raw: list[Any]) -> list[str]:
    """Header cells as unique, non-empty column names: blanks become `column_N`,
    a repeated name gets `_2`, `_3`, ..."""
    names: list[str] = []
    used: set[str] = set()
    for i, cell in enumerate(raw, start=1):
        name = str(cell).strip() if cell is not None else ""
        name = name or f"column_{i}"
        candidate, n = name, 2
        while candidate in used:
            candidate, n = f"{name}_{n}", n + 1
        used.add(candidate)
        names.append(candidate)
    return names


def _cell_value(value: Any) -> Any:
    """An Excel cell as a JSON value: dates as ISO strings, whole floats as ints."""
    if isinstance(value, datetime):
        return value.isoformat(sep="T") if (value.hour or value.minute or value.second) else value.date().isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return int(value)
    if isinstance(value, str):
        value = value.strip()
        return value if value else None
    return value


def _text_type(text: str) -> str:
    low = text.lower()
    if low in _BOOL_WORDS:
        return "boolean"
    if _INT_RE.match(text):
        return "integer"
    if _NUM_RE.match(text):
        return "number"
    if _DATE_RE.match(text):
        return "date"
    return "string"


def _value_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "date" if _DATE_RE.match(value) else "string"
    return "string"


def _column_type(kinds: set[str]) -> str:
    if not kinds:
        return "string"
    if len(kinds) == 1:
        return next(iter(kinds))
    if kinds <= {"integer", "number"}:
        return "number"
    return "string"


def _convert_text(text: str, kind: str) -> Any:
    """A CSV cell typed by its column's inferred type."""
    if kind == "boolean":
        return _BOOL_WORDS[text.lower()]
    if kind == "integer":
        return int(text)
    if kind == "number":
        number = float(text)
        return int(number) if number.is_integer() and _INT_RE.match(text) else number
    return text


def _finish_sheet(name: str, header: list[Any], body: list[list[Any]], from_text: bool, truncated: bool) -> Sheet:
    columns = _header_names(header)
    width = len(columns)
    kinds: dict[str, set[str]] = {c: set() for c in columns}
    cleaned: list[list[Any]] = []
    notes: list[str] = []
    extra_cells = 0
    for raw in body:
        values = [_cell_value(v) if not from_text else ((v.strip() or None) if isinstance(v, str) else v) for v in raw]
        if all(v is None for v in values):
            continue
        if len(values) > width:
            if any(v is not None for v in values[width:]):
                extra_cells += 1
            values = values[:width]
        values += [None] * (width - len(values))
        for col, v in zip(columns, values):
            if v is not None:
                kinds[col].add(_text_type(v) if from_text else _value_type(v))
        cleaned.append(values)
    types = {c: _column_type(kinds[c]) for c in columns}
    rows: list[dict[str, Any]] = []
    for values in cleaned:
        row = {}
        for col, v in zip(columns, values):
            if from_text and v is not None:
                v = _convert_text(v, types[col])
            row[col] = v
        rows.append(row)
    if extra_cells:
        notes.append(f"{extra_cells} row(s) had cells past the last header column; those cells were left out.")
    if truncated:
        notes.append("The sheet has more rows than max_rows_loaded; only the first rows are served.")
    return Sheet(name=name, tool_suffix=_slug(name), columns=columns, types=types, rows=rows,
                 truncated=truncated, notes=notes)


def _first_nonempty(rows: list[list[Any]]) -> int | None:
    for i, row in enumerate(rows):
        if any(v is not None and str(v).strip() != "" for v in row):
            return i
    return None


def read_csv(path: Path, settings: SpreadsheetAdapterSettings) -> list[Sheet]:
    try:
        text = path.read_text(encoding=settings.encoding)
    except UnicodeDecodeError as exc:
        raise AdapterError(
            f"'{path.name}' is not valid {settings.encoding} text; set `encoding:` in the config "
            f"(e.g. cp1252 or latin-1)."
        ) from exc
    delimiter = settings.delimiter
    if delimiter is None:
        if path.suffix.lower() == ".tsv":
            delimiter = "\t"
        else:
            try:
                delimiter = csv.Sniffer().sniff(text[:20_000], delimiters=",;\t|").delimiter
            except csv.Error:
                delimiter = ","
    rows: list[list[Any]] = []
    truncated = False
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        for row in reader:
            rows.append(row)
            if len(rows) > settings.max_rows_loaded + 1:
                truncated = True
                rows.pop()
                break
    except csv.Error as exc:
        raise AdapterError(f"'{path.name}' could not be read as CSV: {exc}") from exc
    start = _first_nonempty(rows)
    if start is None:
        return [Sheet(name=path.stem, tool_suffix=_slug(path.stem), columns=[], types={}, rows=[],
                      notes=["The file is empty."])]
    return [_finish_sheet(path.stem, rows[start], rows[start + 1:], from_text=True, truncated=truncated)]


def read_xlsx(path: Path, settings: SpreadsheetAdapterSettings) -> list[Sheet]:
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise AdapterError(
            "Reading Excel files needs openpyxl: pip install 'legacy2mcp[spreadsheet]'."
        ) from exc
    try:
        # read_only streams rows; data_only gives a formula's cached value, never evaluates it.
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # zipfile.BadZipFile, InvalidFileException, KeyError, ...
        raise AdapterError(
            f"'{path.name}' could not be opened as an Excel workbook ({type(exc).__name__}). "
            f"Password-protected and damaged workbooks aren't supported."
        ) from exc
    try:
        available = list(workbook.sheetnames)
        wanted = settings.sheets or available
        missing = [s for s in wanted if s not in available]
        if missing:
            raise AdapterError(
                f"Sheet(s) {', '.join(repr(s) for s in missing)} not found in '{path.name}'. "
                f"It has: {', '.join(repr(s) for s in available)}."
            )
        sheets: list[Sheet] = []
        for name in wanted:
            ws = workbook[name]
            rows: list[list[Any]] = []
            truncated = False
            for row in ws.iter_rows(values_only=True):
                rows.append(list(row))
                if len(rows) > settings.max_rows_loaded + 1:
                    truncated = True
                    rows.pop()
                    break
            start = _first_nonempty(rows)
            if start is None:
                sheets.append(Sheet(name=name, tool_suffix=_slug(name), columns=[], types={}, rows=[],
                                    notes=["The sheet is empty."]))
                continue
            sheets.append(_finish_sheet(name, rows[start], rows[start + 1:], from_text=False, truncated=truncated))
        return sheets
    finally:
        workbook.close()


def _matches(value: Any, op: str, wanted: Any) -> bool:
    if op == "contains":
        return value is not None and str(wanted).casefold() in str(value).casefold()
    if value is None:  # an empty cell equals only null / ""; it is never greater or smaller
        empty = wanted is None or wanted == ""
        return empty if op == "eq" else (not empty if op == "ne" else False)
    if isinstance(value, str) and isinstance(wanted, str):
        a, b = value.casefold(), wanted.casefold()
    elif isinstance(value, bool) or isinstance(wanted, bool):
        a = value
        b = _BOOL_WORDS.get(wanted.lower(), wanted) if isinstance(wanted, str) else wanted
    elif isinstance(value, (int, float)):
        try:
            a, b = value, float(wanted)
        except (TypeError, ValueError):
            a, b = str(value), str(wanted)
    else:
        a, b = str(value), str(wanted)
    try:
        if op == "eq":
            return a == b
        if op == "ne":
            return a != b
        if op == "gt":
            return a > b
        if op == "gte":
            return a >= b
        if op == "lt":
            return a < b
        if op == "lte":
            return a <= b
    except TypeError:
        return False
    return False


class SpreadsheetAdapter(BaseAdapter):
    """Read-only access to one Excel workbook or CSV/TSV file."""

    adapter_type = "spreadsheet"

    def __init__(self, adapter_id: str, settings: SpreadsheetAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._path = Path(settings.path).expanduser()
        self._lock = threading.Lock()
        self._cache_key: tuple[int, int] | None = None
        self._sheets: list[Sheet] = []

    # --- loading -------------------------------------------------------------

    def _load(self) -> list[Sheet]:
        try:
            st = self._path.stat()
        except OSError as exc:
            raise AdapterError(f"Spreadsheet file '{self._path.name}' could not be found or read.") from exc
        if not self._path.is_file():
            raise AdapterError(f"'{self._path.name}' is not a file.")
        if st.st_size > self.settings.max_file_bytes:
            raise AdapterError(
                f"'{self._path.name}' is {st.st_size} bytes, over max_file_bytes ({self.settings.max_file_bytes})."
            )
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            if key != self._cache_key:
                if self._path.suffix.lower() in (".csv", ".tsv"):
                    sheets = read_csv(self._path, self.settings)
                else:
                    sheets = read_xlsx(self._path, self.settings)
                used: set[str] = set()
                for sheet in sheets:
                    base, n = sheet.tool_suffix, 1
                    while sheet.tool_suffix in used:
                        n += 1
                        sheet.tool_suffix = f"{base}_{n}"
                    used.add(sheet.tool_suffix)
                self._sheets, self._cache_key = sheets, key
            return self._sheets

    def _tool_name(self, sheet: Sheet) -> str:
        name = f"{self.adapter_id}_{sheet.tool_suffix}_rows"
        if len(name) > _MAX_TOOL_NAME:
            keep = _MAX_TOOL_NAME - len(self.adapter_id) - len("__rows")
            name = f"{self.adapter_id}_{sheet.tool_suffix[:max(keep, 1)]}_rows"
        return name

    # --- tools ---------------------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        sheets = self._load()
        source = self._path.name
        tools = [
            ToolDefinition(
                name=f"{self.adapter_id}_describe",
                description=(
                    f"List the sheets of the spreadsheet '{source}' with their columns, inferred column "
                    f"types and row counts. Call this first to see what can be filtered."
                ),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                metadata={"adapter_type": self.adapter_type, "side_effect": "read", "confidence": "high",
                          "file": source},
            )
        ]
        for sheet in sheets:
            if not sheet.columns:
                continue
            column_list = ", ".join(f"{c} ({sheet.types[c]})" for c in sheet.columns[:40])
            if len(sheet.columns) > 40:
                column_list += f", ... ({len(sheet.columns)} columns in all)"
            tools.append(
                ToolDefinition(
                    name=self._tool_name(sheet),
                    description=(
                        f"Read rows of sheet '{sheet.name}' in '{source}' ({len(sheet.rows)} rows). "
                        f"Columns: {column_list}. Filter with column/op/value; text comparisons ignore case."
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "filters": {
                                "type": "array",
                                "description": "All filters must match (AND).",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "column": {"type": "string", "enum": sheet.columns},
                                        "op": {"type": "string", "enum": list(FILTER_OPS)},
                                        "value": {"type": ["string", "number", "boolean", "null"]},
                                    },
                                    "required": ["column", "op", "value"],
                                    "additionalProperties": False,
                                },
                            },
                            "columns": {
                                "type": "array",
                                "description": "Only return these columns (default: all).",
                                "items": {"type": "string", "enum": sheet.columns},
                                "uniqueItems": True,
                            },
                            "limit": {"type": "integer", "minimum": 1, "maximum": self.settings.max_rows_per_call},
                            "offset": {"type": "integer", "minimum": 0},
                        },
                        "additionalProperties": False,
                    },
                    metadata={"adapter_type": self.adapter_type, "side_effect": "read", "confidence": "high",
                              "file": source, "sheet": sheet.name},
                )
            )
        return tools

    def _describe(self) -> dict[str, Any]:
        sheets = self._load()
        return {
            "file": self._path.name,
            "sheets": [
                {
                    "name": s.name,
                    "tool": self._tool_name(s) if s.columns else None,
                    "row_count": len(s.rows),
                    "columns": [{"name": c, "type": s.types[c]} for c in s.columns],
                    **({"notes": s.notes} if s.notes else {}),
                }
                for s in sheets
            ],
        }

    def _rows(self, sheet: Sheet, arguments: dict[str, Any]) -> dict[str, Any]:
        filters = arguments.get("filters") or []
        for f in filters:
            if f["column"] not in sheet.columns:  # schema enum already checks; keep a guard
                raise AdapterError(f"Unknown column '{f['column']}' in sheet '{sheet.name}'.")
        selected = arguments.get("columns") or sheet.columns
        limit = min(arguments.get("limit") or self.settings.max_rows_per_call, self.settings.max_rows_per_call)
        offset = arguments.get("offset") or 0
        matching = [r for r in sheet.rows if all(_matches(r.get(f["column"]), f["op"], f["value"]) for f in filters)]
        page = matching[offset:offset + limit]
        result: dict[str, Any] = {
            "sheet": sheet.name,
            "columns": list(selected),
            "rows": [{c: r.get(c) for c in selected} for r in page],
            "total_matching": len(matching),
            "offset": offset,
            "returned": len(page),
        }
        if offset + len(page) < len(matching):
            result["next_offset"] = offset + len(page)
        if sheet.truncated:
            result["note"] = "The sheet was cut at max_rows_loaded; rows past that point are not searched."
        return result

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == f"{self.adapter_id}_describe":
            return await asyncio.to_thread(self._describe)
        sheets = await asyncio.to_thread(self._load)
        for sheet in sheets:
            if sheet.columns and self._tool_name(sheet) == tool_name:
                return await asyncio.to_thread(self._rows, sheet, arguments)
        raise AdapterError(f"Unknown tool '{tool_name}' (has the spreadsheet changed since the server started?).")
