"""Read-only Photoshop (.psd/.psb) adapter: layer tree, text layers, file metadata.

Nothing here decodes pixel data. `psd-tools` parses the header and the layer
records when the file is opened; a channel is only decompressed when a pixel
accessor (`topil`, `numpy`, `composite`) is called, and this adapter never calls
one. That keeps a large canvas cheap to list, and it is why no tool returns an
image.
"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Callable

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.psd.settings import PsdAdapterSettings

_INSTALL_HINT = "The psd adapter needs psd-tools. Install it with: pip install 'legacy2mcp[psd]'."
_SNIPPET_CHARS = 200


def _psd_image_class():
    try:
        from psd_tools import PSDImage
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise AdapterError(_INSTALL_HINT) from exc
    return PSDImage


def _walk(layers, depth: int = 0):
    """Yield `(depth, layer)` for every layer, groups before their children."""
    for layer in layers:
        yield depth, layer
        if layer.is_group():
            yield from _walk(layer, depth + 1)


def _layer_text(layer) -> dict[str, Any] | None:
    """The text of a type layer, or None for any other kind of layer.

    `psd-tools` exposes the engine data as a dict: `Text` holds the string, and
    the first style run carries the font size and an index into `ResourceDict`'s
    font set. A layer missing any of that reports what it does have.
    """
    if layer.kind != "type":
        return None
    engine = getattr(layer, "text", None)
    info: dict[str, Any] = {"text": None, "font": None, "font_size": None}
    if not isinstance(engine, dict):
        return info
    if isinstance(engine.get("Text"), str):
        info["text"] = engine["Text"]
    try:
        style = engine["StyleRun"]["RunArray"][0]["StyleSheet"]["StyleSheetData"]
        size = style.get("FontSize")
        if isinstance(size, (int, float)):
            info["font_size"] = round(float(size), 2)
        index = style.get("Font")
        font_set = engine["ResourceDict"]["FontSet"]
        if isinstance(index, int) and 0 <= index < len(font_set):
            name = font_set[index].get("Name")
            if isinstance(name, str):
                info["font"] = name
    except (KeyError, IndexError, TypeError, AttributeError):
        pass
    return info


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


class PsdAdapter(BaseAdapter):
    adapter_type = "psd"

    def __init__(self, adapter_id: str, settings: PsdAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.root = Path(settings.root).expanduser().resolve()
        self._lock = threading.Lock()

    # -- files ---------------------------------------------------------------

    def _documents(self) -> dict[str, Path]:
        """Every allowlisted file under root, keyed by its path relative to root.

        A path is kept only when it resolves to a regular file inside root, so a
        symlink pointing outside is never listed, and `_resolve` accepts exactly
        these names and no others.
        """
        documents: dict[str, Path] = {}
        if not self.root.is_dir():
            return documents
        for pattern in self.settings.include:
            for candidate in self.root.glob(pattern):
                try:
                    resolved = candidate.resolve()
                except OSError:
                    continue
                if self.root not in resolved.parents or not resolved.is_file():
                    continue
                documents[resolved.relative_to(self.root).as_posix()] = resolved
        return dict(sorted(documents.items()))

    def _resolve(self, document: str) -> Path:
        path = self._documents().get(document)
        if path is None:
            raise AdapterError(
                f"'{document}' is not a file listed under {self.root}. "
                f"Use a path returned by {self.adapter_id}_list."
            )
        return path

    def _read(self, path: Path, work: Callable[[Any], Any]) -> Any:
        """Open one file and run `work` on the parsed document.

        The size cap is checked before the file is opened, and the parse runs in
        a worker thread so a damaged or very large file cannot hold the call
        past `timeout_seconds`.
        """
        size = path.stat().st_size
        if size > self.settings.max_file_bytes:
            raise AdapterError(
                f"'{path.name}' is {size} bytes, over the {self.settings.max_file_bytes} byte cap. "
                "Raise max_file_bytes in the adapter config to read it."
            )
        psd_image = _psd_image_class()

        def run() -> Any:
            # psd-tools keeps no file handle to close: PSDImage.open reads the
            # file and the layer records, and channel data stays undecoded.
            return work(psd_image.open(path))

        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="psd-read")
        try:
            future = pool.submit(run)
            try:
                return future.result(timeout=self.settings.timeout_seconds)
            except FutureTimeout as exc:
                raise AdapterError(
                    f"Reading '{path.name}' took longer than {self.settings.timeout_seconds} s."
                ) from exc
            except AdapterError:
                raise
            except Exception as exc:
                raise AdapterError(
                    f"Could not read '{path.name}' as a Photoshop file: {exc}"
                ) from exc
        finally:
            # A parse that hit the timeout keeps running in its worker; do not
            # block the call waiting for it.
            pool.shutdown(wait=False)

    # -- tools ---------------------------------------------------------------

    def list_files(self, path_prefix: str | None = None) -> dict[str, Any]:
        documents = self._documents()
        if path_prefix:
            documents = {k: v for k, v in documents.items() if k.startswith(path_prefix)}
        names = list(documents)[: self.settings.max_documents_per_call]
        entries = []
        for name in names:
            try:
                summary = self._read(documents[name], self._file_summary)
            except AdapterError as exc:
                entries.append({"path": name, "note": str(exc)})
                continue
            entries.append({"path": name, **summary})
        result: dict[str, Any] = {"root": str(self.root), "count": len(entries), "files": entries}
        if len(documents) > len(names):
            result["truncated"] = True
            result["note"] = (
                f"Only the first {self.settings.max_documents_per_call} files are listed. "
                "Narrow path_prefix to see the rest."
            )
        return result

    def _file_summary(self, psd) -> dict[str, Any]:
        color_mode = getattr(psd.color_mode, "name", None) or str(psd.color_mode)
        return {
            "width": psd.width,
            "height": psd.height,
            "color_mode": str(color_mode).lower(),
            "depth": psd.depth,
            "layer_count": sum(1 for _ in _walk(psd)),
        }

    def list_layers(self, document: str) -> dict[str, Any]:
        path = self._resolve(document)
        return self._read(path, lambda psd: self._layer_tree(document, psd))

    def _layer_tree(self, document: str, psd) -> dict[str, Any]:
        cap = self.settings.max_layers_per_call
        layers = []
        truncated = False
        for depth, layer in _walk(psd):
            if len(layers) >= cap:
                truncated = True
                break
            layers.append(
                {
                    "name": layer.name,
                    "kind": layer.kind,
                    "depth": depth,
                    "visible": bool(layer.visible),
                    "bounds": list(layer.bbox),
                    "opacity": layer.opacity,
                }
            )
        result: dict[str, Any] = {
            "path": document,
            "canvas": [psd.width, psd.height],
            "layer_count": len(layers),
            "layers": layers,
        }
        if truncated:
            result["truncated"] = True
            result["note"] = f"Stopped at {cap} layers. Raise max_layers_per_call to see the rest."
        return result

    def text_layers(self, document: str) -> dict[str, Any]:
        path = self._resolve(document)
        return self._read(path, lambda psd: self._text_of(document, psd))

    def _text_of(self, document: str, psd) -> dict[str, Any]:
        budget = self.settings.max_bytes_per_call
        entries = []
        truncated = False
        for depth, layer in _walk(psd):
            info = _layer_text(layer)
            if info is None:
                continue
            entry = {"layer": layer.name, "depth": depth, **info}
            size = _json_size(entry)
            if size > budget:
                truncated = True
                break
            budget -= size
            entries.append(entry)
        result: dict[str, Any] = {"path": document, "text_layers": entries}
        if truncated:
            result["truncated"] = True
            result["note"] = (
                f"Stopped at the {self.settings.max_bytes_per_call} byte cap for one call. "
                "Raise max_bytes_per_call to see the rest."
            )
        elif not entries:
            result["note"] = "No text layers in this file."
        return result

    def search_text(self, query: str, path_prefix: str | None = None) -> dict[str, Any]:
        needle = query.strip().lower()
        if not needle:
            raise AdapterError("query must not be blank.")
        documents = self._documents()
        if path_prefix:
            documents = {k: v for k, v in documents.items() if k.startswith(path_prefix)}
        names = list(documents)[: self.settings.max_documents_per_call]
        budget = self.settings.max_bytes_per_call
        matches: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        cut = False
        for name in names:
            try:
                found = self._read(
                    documents[name], lambda psd, name=name: self._matches(name, psd, needle)
                )
            except AdapterError as exc:
                skipped.append({"path": name, "reason": str(exc)})
                continue
            for match in found:
                size = _json_size(match)
                if len(matches) >= self.settings.max_search_results or size > budget:
                    cut = True
                    break
                budget -= size
                matches.append(match)
            if cut:
                break
        result: dict[str, Any] = {"query": query, "searched": len(names), "matches": matches}
        if skipped:
            result["skipped"] = skipped
        if len(documents) > len(names):
            cut = True
            result["note"] = (
                f"Only the first {self.settings.max_documents_per_call} files were searched. "
                "Narrow path_prefix to search the rest."
            )
        if cut and "note" not in result:
            result["note"] = (
                f"Stopped at {self.settings.max_search_results} matches or "
                f"{self.settings.max_bytes_per_call} bytes for one call."
            )
        if cut:
            result["truncated"] = True
        return result

    def _matches(self, document: str, psd, needle: str) -> list[dict[str, Any]]:
        hits = []
        for _depth, layer in _walk(psd):
            info = _layer_text(layer)
            if info is None or not info.get("text"):
                continue
            text = info["text"]
            position = text.lower().find(needle)
            if position < 0:
                continue
            start = max(0, position - _SNIPPET_CHARS // 2)
            snippet = text[start : start + _SNIPPET_CHARS]
            hits.append(
                {
                    "path": document,
                    "layer": layer.name,
                    "font": info.get("font"),
                    "snippet": snippet,
                }
            )
        return hits

    # -- adapter contract ----------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        s = self.settings
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_list",
                description=(
                    "List the Photoshop files matching the configured include globs, with canvas "
                    "size, colour mode and layer count. Call this first: the path argument of "
                    f"{self.adapter_id}_layers, {self.adapter_id}_text and "
                    f"{self.adapter_id}_search_text must be a path returned here. At most "
                    f"{s.max_documents_per_call} files are listed per call, and a cut list says so."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path_prefix": {
                            "type": "string",
                            "description": "Optional: only files whose path starts with this.",
                        }
                    },
                    "additionalProperties": False,
                },
                metadata={"side_effect": "read", "audit_log_arguments": ["path_prefix"]},
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_layers",
                description=(
                    "The layer tree of one file: name, kind (pixel, type, shape, group, ...), "
                    "depth, visibility, bounds and opacity, groups before their children. No "
                    "pixel data is read and nothing is rendered. At most "
                    f"{s.max_layers_per_call} layers are returned per call, and a cut tree says so."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": f"A path from {self.adapter_id}_list.",
                        }
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                metadata={"side_effect": "read", "audit_log_arguments": ["path"]},
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_text",
                description=(
                    "Every text layer in one file with its content, font name and font size, "
                    "where the file records them. At most "
                    f"{s.max_bytes_per_call} bytes are returned per call, and a cut result says so."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": f"A path from {self.adapter_id}_list.",
                        }
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                metadata={"side_effect": "read", "audit_log_arguments": ["path"]},
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_search_text",
                description=(
                    "Search the text layers of the folder for a case-insensitive phrase, "
                    "returning file, layer and a snippet per match. At most "
                    f"{s.max_documents_per_call} files and {s.max_search_results} matches are "
                    "searched and returned per call, and a cut result says so."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Substring to find; must not be blank.",
                        },
                        "path_prefix": {
                            "type": "string",
                            "description": "Optional: only search files whose path starts with this.",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                metadata={"side_effect": "read", "audit_log_arguments": ["query", "path_prefix"]},
            ),
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == f"{self.adapter_id}_list":
            return await asyncio.to_thread(self.list_files, arguments.get("path_prefix"))
        if tool_name == f"{self.adapter_id}_layers":
            return await asyncio.to_thread(self.list_layers, arguments["path"])
        if tool_name == f"{self.adapter_id}_text":
            return await asyncio.to_thread(self.text_layers, arguments["path"])
        if tool_name == f"{self.adapter_id}_search_text":
            return await asyncio.to_thread(
                self.search_text, arguments["query"], arguments.get("path_prefix")
            )
        raise AdapterError(f"Unknown tool '{tool_name}'.")
