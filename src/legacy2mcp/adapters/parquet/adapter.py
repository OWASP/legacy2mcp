"""Read-only Parquet, Arrow, and Feather adapter backed by `pyarrow.dataset`.

Tools:
  * `<id>_describe` -- dataset schema (column names and Arrow types), row count
    from fragment metadata, relative file list, and notes about binary or nested
    columns.
  * `<id>_rows` -- rows as objects with filter and column pushdown via
    `pyarrow.dataset`, reusing `FILTER_OPS` from `legacy2mcp.tabular`
    (`eq`, `ne`, `contains`, `gt`, `gte`, `lt`, `lte`).

Safety model:
  * Read-only: there is no write tool.
  * Confined paths: symlinks escaping the configured directory (or parent
    directory for a single file) are never followed or exposed; directories are
    capped at `max_files`.
  * Bounded scan cost: batches are streamed with `max_rows_scanned`,
    `timeout_seconds`, `max_rows_per_call`, and `max_bytes_per_call` limits,
    returning a clear message whenever a limit is hit.
  * Safe types: decimals are strings (never floats), timestamps are ISO 8601
    keeping timezone info, binary columns become a short omission note, and
    nested (`list`/`struct`/`map`) columns are returned as JSON values and
    cannot be filtered on.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.parquet.settings import (
    IPC_SUFFIXES,
    PARQUET_SUFFIXES,
    ParquetAdapterSettings,
)
from legacy2mcp.tabular import FILTER_OPS


def _import_pyarrow() -> tuple[Any, Any, Any, Any]:
    try:
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.dataset as ds
        import pyarrow.types as pa_types
    except ImportError as exc:
        raise AdapterError(
            "Reading Parquet/Arrow/Feather files requires pyarrow: "
            'pip install "legacy2mcp[parquet]".'
        ) from exc
    return pa, ds, pc, pa_types


def _is_nested(arrow_type: Any, pa_types: Any) -> bool:
    for check in (
        "is_list",
        "is_large_list",
        "is_fixed_size_list",
        "is_list_view",
        "is_large_list_view",
        "is_struct",
        "is_map",
        "is_union",
    ):
        fn = getattr(pa_types, check, None)
        if fn is not None and fn(arrow_type):
            return True
    return False


def _is_binary(arrow_type: Any, pa_types: Any) -> bool:
    for check in ("is_binary", "is_large_binary", "is_fixed_size_binary", "is_binary_view"):
        fn = getattr(pa_types, check, None)
        if fn is not None and fn(arrow_type):
            return True
    return False


def _is_string(arrow_type: Any, pa_types: Any) -> bool:
    for check in ("is_string", "is_large_string", "is_string_view"):
        fn = getattr(pa_types, check, None)
        if fn is not None and fn(arrow_type):
            return True
    return False


def _is_decimal(arrow_type: Any, pa_types: Any) -> bool:
    for check in ("is_decimal128", "is_decimal256"):
        fn = getattr(pa_types, check, None)
        if fn is not None and fn(arrow_type):
            return True
    return False


def _is_filterable(arrow_type: Any, pa_types: Any) -> bool:
    return not _is_nested(arrow_type, pa_types) and not _is_binary(arrow_type, pa_types)


def _convert_value(value: Any, arrow_type: Any, pa_types: Any) -> Any:
    """Convert an Arrow Python scalar into a safe JSON-serializable value."""
    if value is None:
        return None
    if _is_binary(arrow_type, pa_types) or isinstance(value, (bytes, bytearray, memoryview)):
        return f"<binary: {len(value)} bytes omitted>"
    if _is_decimal(arrow_type, pa_types) or isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (date, dt_time)):
        return value.isoformat()
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if pa_types.is_struct(arrow_type) and isinstance(value, dict):
        field_types = {f.name: f.type for f in arrow_type}
        return {k: _convert_value(v, field_types.get(k, arrow_type), pa_types) for k, v in value.items()}
    if pa_types.is_map(arrow_type) and isinstance(value, list):
        return [
            [
                _convert_value(k, arrow_type.key_type, pa_types),
                _convert_value(v, arrow_type.item_type, pa_types),
            ]
            for k, v in value
        ]
    if _is_nested(arrow_type, pa_types) and isinstance(value, list):
        item_type = getattr(arrow_type, "value_type", None)
        if item_type is not None:
            return [_convert_value(item, item_type, pa_types) for item in value]
    if isinstance(value, dict):
        return {str(k): _convert_nested_fallback(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_convert_nested_fallback(v) for v in value]
    return value


def _convert_nested_fallback(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<binary: {len(value)} bytes omitted>"
    if isinstance(value, dict):
        return {str(k): _convert_nested_fallback(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_convert_nested_fallback(v) for v in value]
    return str(value)


def _parse_iso_datetime(text: str) -> datetime:
    # Python 3.10's datetime.fromisoformat() does not accept a trailing 'Z'.
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    return datetime.fromisoformat(normalized)


def _coerce_scalar(wanted: Any, field_name: str, arrow_type: Any, pa: Any, pa_types: Any) -> Any:
    if _is_decimal(arrow_type, pa_types):
        try:
            dec = Decimal(str(wanted))
        except InvalidOperation as exc:
            raise AdapterError(f"Invalid decimal value for column '{field_name}': {wanted!r}.") from exc
        try:
            return pa.scalar(dec, type=arrow_type)
        except (pa.ArrowInvalid, pa.ArrowTypeError, ValueError) as exc:
            raise AdapterError(
                f"Value {wanted!r} does not fit decimal column '{field_name}' ({arrow_type})."
            ) from exc
    if pa_types.is_timestamp(arrow_type):
        if not isinstance(wanted, str):
            raise AdapterError(f"Timestamp filter for '{field_name}' must be an ISO 8601 string.")
        try:
            dt = _parse_iso_datetime(wanted)
        except ValueError as exc:
            raise AdapterError(f"Invalid ISO 8601 timestamp for '{field_name}': {wanted!r}.") from exc
        if arrow_type.tz and dt.tzinfo is None:
            raise AdapterError(
                f"Timestamp column '{field_name}' is timezone-aware ({arrow_type.tz}); "
                "include a timezone offset in the filter value."
            )
        return pa.scalar(dt, type=arrow_type)
    if pa_types.is_date(arrow_type):
        if not isinstance(wanted, str):
            raise AdapterError(f"Date filter for '{field_name}' must be an ISO 8601 string.")
        try:
            parsed = date.fromisoformat(wanted)
        except ValueError as exc:
            raise AdapterError(f"Invalid ISO 8601 date for '{field_name}': {wanted!r}.") from exc
        return pa.scalar(parsed, type=arrow_type)
    if pa_types.is_time(arrow_type):
        if not isinstance(wanted, str):
            raise AdapterError(f"Time filter for '{field_name}' must be an ISO 8601 string.")
        try:
            parsed = dt_time.fromisoformat(wanted)
        except ValueError as exc:
            raise AdapterError(f"Invalid ISO 8601 time for '{field_name}': {wanted!r}.") from exc
        return pa.scalar(parsed, type=arrow_type)
    if pa_types.is_boolean(arrow_type):
        if isinstance(wanted, bool):
            return pa.scalar(wanted, type=arrow_type)
        if isinstance(wanted, str) and wanted.lower() in {"true", "false", "yes", "no"}:
            return pa.scalar(wanted.lower() in {"true", "yes"}, type=arrow_type)
        raise AdapterError(f"Invalid boolean value for column '{field_name}': {wanted!r}.")
    if pa_types.is_integer(arrow_type):
        if isinstance(wanted, bool):
            raise AdapterError(f"Invalid integer value for column '{field_name}': {wanted!r}.")
        try:
            if isinstance(wanted, int):
                return pa.scalar(wanted, type=arrow_type)
            if isinstance(wanted, str) and re.fullmatch(r"[+-]?\d+", wanted.strip()):
                return pa.scalar(int(wanted.strip()), type=arrow_type)
            num = float(wanted) if isinstance(wanted, str) else wanted
            if isinstance(num, float) and not num.is_integer():
                raise ValueError("non-integer")
            return pa.scalar(int(num), type=arrow_type)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AdapterError(f"Invalid integer value for column '{field_name}': {wanted!r}.") from exc
    if pa_types.is_floating(arrow_type):
        if isinstance(wanted, bool):
            raise AdapterError(f"Invalid numeric value for column '{field_name}': {wanted!r}.")
        try:
            return pa.scalar(float(wanted), type=arrow_type)
        except (TypeError, ValueError) as exc:
            raise AdapterError(f"Invalid numeric value for column '{field_name}': {wanted!r}.") from exc
    return pa.scalar(str(wanted))


def _allowed_suffixes(explicit_format: str | None) -> tuple[str, ...]:
    if explicit_format == "parquet":
        return (".parquet",)
    if explicit_format in ("ipc", "feather"):
        return IPC_SUFFIXES
    return PARQUET_SUFFIXES


class ParquetAdapter(BaseAdapter):
    """Read-only access to one Parquet/Arrow/Feather file or directory dataset."""

    adapter_type = "parquet"

    def __init__(self, adapter_id: str, settings: ParquetAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._raw_path = Path(settings.path).expanduser()

    def _resolve_files(self) -> tuple[Path, list[Path], list[str], list[str]]:
        """Return (root, resolved_files, relative_names, notes) with symlink confinement."""
        notes: list[str] = []
        allowed = _allowed_suffixes(self.settings.format)
        if not self._raw_path.exists():
            raise AdapterError(f"Dataset path '{self._raw_path.name}' could not be found.")

        if self._raw_path.is_file():
            parent_root = self._raw_path.parent.resolve()
            resolved = self._raw_path.resolve()
            if self._raw_path.is_symlink() and parent_root not in resolved.parents:
                raise AdapterError(
                    f"Refusing symlink '{self._raw_path.name}' pointing outside its directory."
                )
            if resolved.suffix.lower() not in allowed:
                raise AdapterError(
                    f"'{resolved.name}' does not have a supported extension "
                    f"({', '.join(allowed)})."
                )
            return parent_root, [resolved], [resolved.name], notes

        if not self._raw_path.is_dir():
            raise AdapterError(f"'{self._raw_path.name}' is neither a file nor a directory.")

        root = self._raw_path.resolve()
        files: list[Path] = []
        skipped_symlinks = 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(dirpath)
            safe_dirs: list[str] = []
            for d in sorted(dirnames):
                candidate = current / d
                if candidate.is_symlink():
                    try:
                        rp = candidate.resolve()
                    except OSError:
                        skipped_symlinks += 1
                        continue
                    if root not in rp.parents:
                        skipped_symlinks += 1
                        continue
                    # Do not recurse into directory symlinks to prevent loops/escapes.
                    skipped_symlinks += 1
                    continue
                safe_dirs.append(d)
            dirnames[:] = safe_dirs

            for fname in sorted(filenames):
                full = current / fname
                try:
                    resolved = full.resolve()
                except OSError:
                    continue
                if root not in resolved.parents:
                    skipped_symlinks += 1
                    continue
                if not resolved.is_file():
                    continue
                if resolved.suffix.lower() not in allowed:
                    continue
                files.append(resolved)
                if len(files) > self.settings.max_files:
                    raise AdapterError(
                        f"Directory '{root.name}' has more than max_files "
                        f"({self.settings.max_files}) matching files."
                    )

        if skipped_symlinks:
            notes.append(
                f"Skipped {skipped_symlinks} symlink entry/entries to keep access confined to '{root.name}'."
            )
        if not files:
            raise AdapterError(
                f"No matching files ({', '.join(allowed)}) found in '{root.name}'."
            )
        rel_names = [p.relative_to(root).as_posix() for p in files]
        return root, files, rel_names, notes

    def _dataset_format(self, files: list[Path]) -> str:
        if self.settings.format is not None:
            return self.settings.format
        suffixes = {p.suffix.lower() for p in files}
        if suffixes == {".parquet"}:
            return "parquet"
        if suffixes <= set(IPC_SUFFIXES):
            return "ipc"
        raise AdapterError(
            "Directory mixes Parquet and Arrow/Feather files; point at one format or set `format:`."
        )

    def _open_dataset(self) -> tuple[Any, Any, Any, Any, Any, list[str], str, list[str]]:
        pa, ds, pc, pa_types = _import_pyarrow()
        _, files, rel_names, notes = self._resolve_files()
        fmt = self._dataset_format(files)
        try:
            dataset = ds.dataset([str(p) for p in files], format=fmt)
        except Exception as exc:
            raise AdapterError(
                f"Could not open dataset '{self._raw_path.name}' as {fmt} ({type(exc).__name__}): {exc}"
            ) from exc
        return pa, ds, pc, pa_types, dataset, rel_names, fmt, notes

    def _schema_notes(self, schema: Any, pa_types: Any) -> list[str]:
        notes: list[str] = []
        binary_cols = [f.name for f in schema if _is_binary(f.type, pa_types)]
        nested_cols = [f.name for f in schema if _is_nested(f.type, pa_types)]
        if binary_cols:
            notes.append(
                f"Binary column(s) {', '.join(binary_cols)} are replaced with an omission note instead of raw bytes."
            )
        if nested_cols:
            notes.append(
                f"Nested column(s) {', '.join(nested_cols)} are returned as JSON and cannot be filtered on."
            )
        return notes

    def _build_filter(
        self,
        filters: list[dict[str, Any]],
        schema: Any,
        pa: Any,
        ds: Any,
        pc: Any,
        pa_types: Any,
    ) -> Any:
        if not filters:
            return None
        fields = {f.name: f.type for f in schema}
        expr: Any = None
        for item in filters:
            col = item["column"]
            op = item["op"]
            wanted = item["value"]
            if col not in fields:
                raise AdapterError(f"Unknown column '{col}'.")
            arrow_type = fields[col]
            if _is_nested(arrow_type, pa_types):
                raise AdapterError(
                    f"Filtering on nested column '{col}' ({arrow_type}) is not supported."
                )
            if _is_binary(arrow_type, pa_types):
                raise AdapterError(
                    f"Filtering on binary column '{col}' ({arrow_type}) is not supported."
                )
            if op not in FILTER_OPS:
                raise AdapterError(f"Unsupported filter operator '{op}'.")

            field_expr = pc.field(col)
            if wanted is None:
                if op == "eq":
                    cond = field_expr.is_null()
                elif op == "ne":
                    cond = field_expr.is_valid()
                else:
                    cond = ds.scalar(False)
            elif op == "contains":
                if not _is_string(arrow_type, pa_types):
                    raise AdapterError(
                        f"Operator 'contains' requires a string column; '{col}' is {arrow_type}."
                    )
                cond = pc.match_substring(field_expr, str(wanted), ignore_case=True)
            elif _is_string(arrow_type, pa_types):
                low_field = pc.utf8_lower(field_expr)
                low_val = str(wanted).lower()
                if op == "eq":
                    cond = low_field == low_val
                elif op == "ne":
                    cond = field_expr.is_null() | (low_field != low_val)
                elif op == "gt":
                    cond = low_field > low_val
                elif op == "gte":
                    cond = low_field >= low_val
                elif op == "lt":
                    cond = low_field < low_val
                elif op == "lte":
                    cond = low_field <= low_val
                else:
                    raise AdapterError(f"Unsupported filter operator '{op}'.")
            else:
                scalar = _coerce_scalar(wanted, col, arrow_type, pa, pa_types)
                if op == "eq":
                    cond = field_expr == scalar
                elif op == "ne":
                    cond = field_expr.is_null() | (field_expr != scalar)
                elif op == "gt":
                    cond = field_expr > scalar
                elif op == "gte":
                    cond = field_expr >= scalar
                elif op == "lt":
                    cond = field_expr < scalar
                elif op == "lte":
                    cond = field_expr <= scalar
                else:
                    raise AdapterError(f"Unsupported filter operator '{op}'.")

            expr = cond if expr is None else (expr & cond)
        return expr

    def _describe(self) -> dict[str, Any]:
        _, _, _, pa_types, dataset, rel_names, fmt, notes = self._open_dataset()
        schema = dataset.schema
        row_count: int | None = 0
        try:
            for fragment in dataset.get_fragments():
                count = fragment.count_rows()
                if count is None:
                    row_count = None
                    break
                row_count += count
        except Exception:
            row_count = None
        all_notes = notes + self._schema_notes(schema, pa_types)
        if row_count is None:
            all_notes.append("Row count was not available from file metadata.")
        return {
            "files": rel_names,
            "format": fmt,
            "row_count": row_count,
            "columns": [{"name": f.name, "type": str(f.type)} for f in schema],
            **({"notes": all_notes} if all_notes else {}),
        }

    def _rows_input_schema(self, schema: Any, pa_types: Any) -> dict[str, Any]:
        all_columns = [f.name for f in schema]
        filterable_columns = [f.name for f in schema if _is_filterable(f.type, pa_types)]
        properties: dict[str, Any] = {
            "columns": {
                "type": "array",
                "description": "Only return these columns (default: all).",
                "items": {"type": "string", "enum": all_columns},
                "uniqueItems": True,
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": self.settings.max_rows_per_call},
            "offset": {"type": "integer", "minimum": 0},
        }
        if filterable_columns:
            properties["filters"] = {
                "type": "array",
                "description": "All filters must match (AND). Nested and binary columns cannot be filtered.",
                "items": {
                    "type": "object",
                    "properties": {
                        "column": {"type": "string", "enum": filterable_columns},
                        "op": {"type": "string", "enum": list(FILTER_OPS)},
                        "value": {"type": ["string", "number", "boolean", "null"]},
                    },
                    "required": ["column", "op", "value"],
                    "additionalProperties": False,
                },
            }
        else:
            properties["filters"] = {
                "type": "array",
                "description": "No filterable columns in this dataset.",
                "maxItems": 0,
            }
        return {"type": "object", "properties": properties, "additionalProperties": False}

    def _query_rows(self, arguments: dict[str, Any]) -> dict[str, Any]:
        pa, ds, pc, pa_types, dataset, _, _, _ = self._open_dataset()
        schema = dataset.schema
        field_types = {f.name: f.type for f in schema}
        all_columns = list(field_types)

        filters = arguments.get("filters") or []
        filter_expr = self._build_filter(filters, schema, pa, ds, pc, pa_types)

        selected = list(arguments.get("columns") or all_columns)
        unknown = [c for c in selected if c not in field_types]
        if unknown:
            raise AdapterError(f"Unknown column(s): {', '.join(unknown)}.")

        limit = min(arguments.get("limit") or self.settings.max_rows_per_call, self.settings.max_rows_per_call)
        offset = arguments.get("offset") or 0
        if offset < 0:
            raise AdapterError("offset must be non-negative.")

        batch_size = min(self.settings.max_rows_scanned, max(offset + limit + 1, 1024))
        try:
            scanner = dataset.scanner(columns=selected, filter=filter_expr, batch_size=batch_size)
        except Exception as exc:
            raise AdapterError(f"Could not scan dataset ({type(exc).__name__}): {exc}") from exc

        deadline = time.monotonic() + self.settings.timeout_seconds
        rows_scanned = 0
        matched_seen = 0
        rows: list[dict[str, Any]] = []
        used_bytes = 0
        has_more = False
        truncated = False
        note: str | None = None

        try:
            for batch in scanner.to_batches():
                if time.monotonic() >= deadline:
                    truncated = True
                    note = (
                        f"Scan stopped at timeout_seconds ({self.settings.timeout_seconds}s) "
                        f"after scanning {rows_scanned} row(s). Narrow filters or reduce offset."
                    )
                    break

                batch_rows = batch.num_rows
                if batch_rows == 0:
                    continue

                if rows_scanned + batch_rows > self.settings.max_rows_scanned:
                    allowed_in_batch = self.settings.max_rows_scanned - rows_scanned
                    if allowed_in_batch <= 0:
                        truncated = True
                        note = (
                            f"Scan stopped at max_rows_scanned ({self.settings.max_rows_scanned}). "
                            "Narrow filters or reduce offset."
                        )
                        break
                    batch = batch.slice(0, allowed_in_batch)
                    hit_scan_cap = True
                else:
                    hit_scan_cap = False

                rows_scanned += batch.num_rows
                py_columns = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
                col_types = [field_types[name] for name in selected]

                for row_idx in range(batch.num_rows):
                    if time.monotonic() >= deadline:
                        truncated = True
                        note = (
                            f"Scan stopped at timeout_seconds ({self.settings.timeout_seconds}s) "
                            f"after scanning {rows_scanned} row(s). Narrow filters or reduce offset."
                        )
                        break
                    if matched_seen < offset:
                        matched_seen += 1
                        continue
                    if len(rows) >= limit:
                        has_more = True
                        break
                    row = {
                        name: _convert_value(py_columns[col_idx][row_idx], col_types[col_idx], pa_types)
                        for col_idx, name in enumerate(selected)
                    }
                    encoded_len = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                    if used_bytes + encoded_len > self.settings.max_bytes_per_call:
                        truncated = True
                        note = (
                            f"Result cut at max_bytes_per_call ({self.settings.max_bytes_per_call} bytes). "
                            "Select fewer columns or reduce limit."
                        )
                        break
                    rows.append(row)
                    used_bytes += encoded_len
                    matched_seen += 1

                if has_more or truncated:
                    break
                if hit_scan_cap:
                    truncated = True
                    note = (
                        f"Scan stopped at max_rows_scanned ({self.settings.max_rows_scanned}). "
                        "Narrow filters or reduce offset."
                    )
                    break
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(f"Error while scanning dataset ({type(exc).__name__}): {exc}") from exc

        result: dict[str, Any] = {
            "columns": selected,
            "rows": rows,
            "offset": offset,
            "returned": len(rows),
            "rows_scanned": rows_scanned,
        }
        if has_more:
            result["next_offset"] = offset + len(rows)
        if truncated:
            result["truncated"] = True
            if note:
                result["note"] = note
        return result

    def discover_tools(self) -> list[ToolDefinition]:
        _, _, _, pa_types, dataset, rel_names, _, _ = self._open_dataset()
        schema = dataset.schema
        source = self._raw_path.name
        col_list = ", ".join(f"{f.name} ({f.type})" for f in list(schema)[:40])
        if len(schema) > 40:
            col_list += f", ... ({len(schema)} columns in all)"
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_describe",
                description=(
                    f"Describe the dataset '{source}' ({len(rel_names)} file(s)): "
                    "columns with Arrow types, row count from metadata, and files."
                ),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "read",
                    "confidence": "high",
                    "path": source,
                },
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_rows",
                description=(
                    f"Read rows from dataset '{source}' with filter and column pushdown. "
                    f"Columns: {col_list}."
                ),
                input_schema=self._rows_input_schema(schema, pa_types),
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "read",
                    "confidence": "high",
                    "path": source,
                },
            ),
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == f"{self.adapter_id}_describe":
            return await asyncio.to_thread(self._describe)
        if tool_name == f"{self.adapter_id}_rows":
            return await asyncio.to_thread(self._query_rows, arguments)
        raise AdapterError(f"Unknown tool '{tool_name}'.")
