"""Read-only Jupyter notebook adapter. Never executes any code."""

from __future__ import annotations

import asyncio
import glob
import json
import re
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.notebook.settings import NotebookAdapterSettings
from legacy2mcp.analysis.ai.redact import redact

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class NotebookAdapter(BaseAdapter):
    adapter_type = "notebook"

    def __init__(self, adapter_id: str, settings: NotebookAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        if settings.root is not None:
            self.root = Path(settings.root).expanduser().resolve()
            self.patterns = settings.include
        else:
            file = Path(settings.path).expanduser().absolute()
            self.root = file.parent.resolve()
            self.patterns = [glob.escape(file.name)]

    def _notebooks(self) -> dict[str, Path]:
        """Allowed notebooks only: matched by a pattern and inside root."""
        found: dict[str, Path] = {}
        for pattern in self.patterns:
            for p in self.root.glob(pattern):
                try:
                    real = p.resolve()
                    if self.root not in real.parents or not real.is_file():
                        continue
                    # Skip hidden files and .ipynb_checkpoints copies in folder mode.
                    if self.settings.root and any(x.startswith(".") for x in p.relative_to(self.root).parts):
                        continue
                except OSError:
                    continue
                found[real.relative_to(self.root).as_posix()] = real
        return dict(sorted(found.items()))

    def _resolve(self, name: str) -> Path:
        path = self._notebooks().get(name)
        if path is None:
            raise AdapterError("Notebook must be a name from the list tool.")
        return path

    def _load(self, path: Path) -> dict[str, Any]:
        try:
            if path.stat().st_size > self.settings.max_file_bytes:
                raise AdapterError("File over max_file_bytes.")
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise AdapterError("Damaged or unreadable notebook.") from exc
        if not isinstance(data, dict) or data.get("nbformat") != 4:
            raise AdapterError("Only nbformat 4 notebooks are supported.")
        cells = data.get("cells")
        if not isinstance(cells, list) or not all(isinstance(c, dict) for c in cells):
            raise AdapterError("Damaged notebook: bad cells.")
        return data

    @staticmethod
    def _text(value: Any) -> str:
        """Notebook text can be a string or a list of strings."""
        if isinstance(value, list):
            return "".join(str(v) for v in value)
        return value if isinstance(value, str) else ""

    def _title(self, cells: list[dict[str, Any]]) -> str | None:
        """First markdown heading."""
        for cell in cells:
            if cell.get("cell_type") != "markdown":
                continue
            for line in self._text(cell.get("source")).splitlines():
                if line.startswith("#"):
                    return self._clean(line.lstrip("#").strip())[:200]
        return None

    @staticmethod
    def _language_info(meta: dict[str, Any]) -> str | None:
        """Some notebooks name the language only under language_info."""
        info = meta.get("language_info")
        return info.get("name") if isinstance(info, dict) else None

    def list_notebooks(self, path_prefix: str = "") -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        used = 0
        cut = False
        for name, path in self._notebooks().items():
            if not name.startswith(path_prefix):
                continue
            try:
                data = self._load(path)
                cells = data["cells"]
                meta = data.get("metadata")
                meta = meta if isinstance(meta, dict) else {}
                kernel = meta.get("kernelspec")
                kernel = kernel if isinstance(kernel, dict) else {}
                language = kernel.get("language") or self._language_info(meta)
                entry = {
                    "notebook": name,
                    "title": self._title(cells),
                    "cells": len(cells),
                    "language": self._clean(language) if isinstance(language, str) else None,
                }
            except AdapterError as exc:
                # One bad file must not break the list.
                entry = {"notebook": name, "note": str(exc)}
            used += len(json.dumps(entry).encode())
            if used > self.settings.max_bytes_per_call:
                cut = True
                break
            entries.append(entry)
        return {"notebooks": entries, "cut": cut}

    @staticmethod
    def _clean(text: str) -> str:
        """Remove colour codes, then hide secrets."""
        return redact(_ANSI.sub("", text))[0]

    def _outputs(self, cell: dict[str, Any]) -> list[str]:
        outputs = cell.get("outputs")
        if not isinstance(outputs, list):
            return []
        result: list[str] = []
        for out in outputs:
            if not isinstance(out, dict):
                continue
            kind = out.get("output_type")
            if kind == "stream":
                result.append(self._clean(self._text(out.get("text"))))
            elif kind == "error":
                trace = out.get("traceback")
                if isinstance(trace, list):
                    result.append(self._clean("\n".join(map(str, trace))))
            else:
                data = out.get("data")
                if not isinstance(data, dict):
                    continue
                for mime, value in data.items():
                    if mime in ("text/plain", "text/markdown"):
                        result.append(self._clean(self._text(value)))
                    else:
                        result.append(f"[{mime} output omitted]")
        return result

    @staticmethod
    def _cut(text: str, room: int) -> tuple[str, bool]:
        raw = text.encode(errors="replace")
        if len(raw) <= room:
            return text, False
        return raw[: max(room, 0)].decode(errors="ignore"), True

    @staticmethod
    def _shrink(entry: dict[str, Any], room: int) -> dict[str, Any]:
        """Trim one cell until its JSON fits."""
        while len(json.dumps(entry).encode()) > room:
            outs = entry["outputs"]
            if len(outs) > 1:
                del outs[len(outs) // 2 :]
            elif outs and outs[0]:
                outs[0] = outs[0][: len(outs[0]) // 2]
            elif outs:
                outs.clear()
            elif entry["source"]:
                entry["source"] = entry["source"][: len(entry["source"]) // 2]
            else:
                break
        return entry

    def read_cells(self, path: str, from_cell: int = 1, to_cell: int | None = None) -> dict[str, Any]:
        cells = self._load(self._resolve(path))["cells"]
        if not cells and from_cell == 1:
            return {"notebook": path, "cells": [], "cut": False}
        end = len(cells) if to_cell is None else min(to_cell, len(cells))
        if from_cell < 1 or from_cell > end:
            raise AdapterError("Cell range is out of bounds.")
        wrapper = {"notebook": path, "cells": [], "cut": False}
        room = self.settings.max_bytes_per_call - len(json.dumps(wrapper).encode())
        result: list[dict[str, Any]] = []
        cut = False
        for number in range(from_cell, end + 1):
            cell = cells[number - 1]
            outputs: list[str] = []
            if self.settings.include_outputs:
                outputs = [t for t in self._outputs(cell) if t]
            entry = {
                "cell": number,
                "type": cell.get("cell_type"),
                "source": self._clean(self._text(cell.get("source"))),
                "outputs": outputs,
            }
            size = len(json.dumps(entry).encode()) + 2  # comma and space
            if size > room:
                cut = True
                if not result:  # first cell alone is too big
                    result.append(self._shrink(entry, room))
                break
            room -= size
            result.append(entry)
        return {"notebook": path, "cells": result, "cut": cut}

    def search(self, query: str) -> dict[str, Any]:
        if not query or not query.strip():
            raise AdapterError("Search query must not be blank.")
        pattern = re.compile(r"\s+".join(map(re.escape, query.split())), re.IGNORECASE)
        results: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        cut = False
        empty = {"results": [], "cut": False, "skipped": []}
        room = self.settings.max_bytes_per_call - len(json.dumps(empty).encode())
        for name, path in self._notebooks().items():
            try:
                cells = self._load(path)["cells"]
            except AdapterError as exc:
                bad = {"notebook": name, "reason": str(exc)}
                size = len(json.dumps(bad).encode()) + 2
                if size > room:
                    cut = True
                    break
                room -= size
                skipped.append(bad)
                continue
            for number, cell in enumerate(cells, 1):
                texts = [self._clean(self._text(cell.get("source")))]
                if self.settings.include_outputs:
                    texts += self._outputs(cell)
                for text in texts:
                    match = pattern.search(text)
                    if match is None:
                        continue
                    start = max(0, match.start() - 40)
                    found = {"notebook": name, "cell": number, "snippet": text[start : match.start() + 80]}
                    size = len(json.dumps(found).encode()) + 2
                    if len(results) >= self.settings.max_search_results or size > room:
                        cut = True
                        break
                    room -= size
                    results.append(found)
                    break  # one result per cell
                if cut:
                    break
            if cut:
                break
        return {"results": results, "cut": cut, "skipped": skipped}

    def discover_tools(self) -> list[ToolDefinition]:
        prefix = self.adapter_id
        return [
            ToolDefinition(
                name=f"{prefix}_list",
                description="List notebooks with title, cell count and kernel language.",
                input_schema={
                    "type": "object",
                    "properties": {"path_prefix": {"type": "string"}},
                    "additionalProperties": False,
                },
                metadata={"adapter_type": self.adapter_type, "side_effect": "read"},
            ),
            ToolDefinition(
                name=f"{prefix}_read",
                description=(
                    f"Read notebook cells in order, 1-based. path must be a name from {prefix}_list. "
                    "Long results are cut and say so. Code is never executed."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "from_cell": {"type": "integer", "minimum": 1},
                        "to_cell": {"type": "integer", "minimum": 1},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                metadata={"adapter_type": self.adapter_type, "side_effect": "read"},
            ),
            ToolDefinition(
                name=f"{prefix}_search",
                description="Search notebook cells for a phrase. Returns notebook, cell and snippet.",
                input_schema={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
                metadata={"adapter_type": self.adapter_type, "side_effect": "read"},
            ),
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == f"{self.adapter_id}_list":
            return await asyncio.to_thread(self.list_notebooks, arguments.get("path_prefix", ""))
        if tool_name == f"{self.adapter_id}_read":
            return await asyncio.to_thread(
                self.read_cells,
                arguments["path"],
                arguments.get("from_cell", 1),
                arguments.get("to_cell"),
            )
        if tool_name == f"{self.adapter_id}_search":
            return await asyncio.to_thread(self.search, arguments["query"])
        raise AdapterError(f"Unknown tool '{tool_name}'.")
