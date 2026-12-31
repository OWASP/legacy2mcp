"""Read-only PDF adapter."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.pdf.settings import PdfAdapterSettings

_NO_TEXT_NOTE = "No text layer (scanned?); OCR is not supported."
# Metadata is tiny (page count, capped title, a flag) and is cached apart
# from the extracted text, so listing a folder with more documents than the
# text cache holds still makes progress instead of re-parsing evicted files.
_MAX_METADATA_ENTRIES = 1000


def _has_text_layer(pages: list[str]) -> bool:
    return any(page.strip() for page in pages)


@dataclass
class _ParsedPdf:
    """One parse of one file, cached as a unit so listing (page count,
    title), reading and searching never parse the same file twice."""

    pages: list[str]
    title: str | None

    @property
    def size(self) -> int:
        return sum(len(page.encode()) for page in self.pages) + len(
            (self.title or "").encode()
        )

    @property
    def metadata(self) -> "_Metadata":
        return _Metadata(
            page_count=len(self.pages),
            title=self.title,
            has_text_layer=_has_text_layer(self.pages),
        )


@dataclass
class _Metadata:
    page_count: int | None
    title: str | None
    has_text_layer: bool | None
    note: str = ""


class PdfAdapter(BaseAdapter):
    adapter_type = "pdf"

    def __init__(self, adapter_id: str, settings: PdfAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.root = Path(settings.root).expanduser().resolve()
        self._cache = {}
        self._metadata_cache: dict[tuple, _Metadata] = {}
        self._timed_out = set()
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(2)
        self._cache_bytes = 0

    def _documents(self) -> dict[str, Path]:
        """The one rule for "is this document allowed": the names
        `list_documents` returns, mapped to their resolved paths.

        A name is listed only if it matches an `include` glob, resolves to a
        file inside root (so a symlink escaping root is never listed), and
        `_resolve` accepts exactly these names and no others.
        """
        docs: dict[str, Path] = {}
        if not self.root.is_dir():
            return docs
        for pat in self.settings.include:
            for p in self.root.glob(pat):
                try:
                    rp = p.resolve()
                    if self.root not in rp.parents or not rp.is_file():
                        continue
                except OSError:
                    continue
                docs[rp.relative_to(self.root).as_posix()] = rp
        return dict(sorted(docs.items()))

    def _resolve(self, document: str) -> Path:
        if not document or Path(document).is_absolute() or ".." in Path(document).parts:
            raise AdapterError("Document must be a name from list_documents, inside root.")
        path = self._documents().get(document)
        if path is None:
            raise AdapterError("Document must be a name from list_documents, inside root.")
        if path.stat().st_size > self.settings.max_file_bytes:
            raise AdapterError("File over max_file_bytes.")
        return path

    def list_documents(self):
        entries = []
        parses = 0
        # One shared deadline for waiting on a parse slot, so stuck slots
        # cannot make the call wait once per document.
        slot_deadline = time.monotonic() + self.settings.timeout_seconds
        for name, path in self._documents().items():
            entry: dict[str, Any] = {
                "document": name,
                "page_count": None,
                "title": None,
                "has_text_layer": None,
                "note": "",
            }
            try:
                metadata = self._cached_metadata(path)
                if metadata is None:
                    if parses >= self.settings.max_documents_per_call:
                        entry["note"] = (
                            "Not checked in this call: list_documents parses at most "
                            f"{self.settings.max_documents_per_call} uncached documents per call; "
                            "call again to check more."
                        )
                    else:
                        parses += 1
                        metadata = self._document(name, path, slot_deadline=slot_deadline).metadata
                if metadata is not None:
                    entry["page_count"] = metadata.page_count
                    entry["title"] = metadata.title
                    entry["has_text_layer"] = metadata.has_text_layer
                    entry["note"] = metadata.note or (
                        "" if metadata.has_text_layer else _NO_TEXT_NOTE
                    )
            except AdapterError as exc:
                # One bad file must not break the list.
                entry["note"] = str(exc)
            entries.append(entry)
        return entries

    def _parse(self, path: Path):
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise AdapterError("Install legacy2mcp[pdf]") from exc
        try:
            reader = PdfReader(str(path))
            if reader.is_encrypted:
                raise AdapterError("Encrypted PDF not supported.")
            title = reader.metadata.title if reader.metadata else None
            title = title.strip()[:200] if title and title.strip() else None
            # Real pages, empty strings included: an image-only PDF keeps its
            # page count and has no marker text for search to match.
            pages = [(page.extract_text() or "") for page in reader.pages]
            return _ParsedPdf(pages=pages, title=title)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(f"Corrupt PDF: {exc}") from exc

    def _cache_key(self, path: Path):
        try:
            st = path.stat()
        except OSError as exc:
            raise AdapterError("Document not found.") from exc
        if st.st_size > self.settings.max_file_bytes:
            raise AdapterError("File over max_file_bytes.")
        return (str(path), st.st_size, st.st_mtime_ns)

    def _remember_metadata(self, key, metadata: _Metadata) -> None:
        """Cache metadata; caller holds the lock."""
        self._metadata_cache.pop(key, None)
        self._metadata_cache[key] = metadata
        while len(self._metadata_cache) > _MAX_METADATA_ENTRIES:
            self._metadata_cache.pop(next(iter(self._metadata_cache)))

    def _cached_metadata(self, path: Path):
        key = self._cache_key(path)
        with self._lock:
            if key in self._metadata_cache:
                metadata = self._metadata_cache.pop(key)
                self._metadata_cache[key] = metadata  # most recently used last
                return metadata
            if key in self._cache:
                parsed = self._cache.pop(key)
                self._cache[key] = parsed
                self._remember_metadata(key, parsed.metadata)
                return parsed.metadata
            if key in self._timed_out:
                raise AdapterError("PDF parse timed out previously; file unchanged.")
        return None

    def _document(self, document: str, path: Path | None = None, slot_deadline=None):
        path = path if path is not None else self._resolve(document)
        key = self._cache_key(path)
        with self._lock:
            if key in self._cache:
                parsed = self._cache.pop(key)
                self._cache[key] = parsed
                self._remember_metadata(key, parsed.metadata)
                return parsed
            if key in self._timed_out:
                raise AdapterError("PDF parse timed out previously; file unchanged.")
            failed = self._metadata_cache.get(key)
            if failed is not None and failed.page_count is None and failed.note:
                # The unchanged file already failed to parse; say so again
                # without parsing it again.
                raise AdapterError(failed.note)
        # Wait for a free parse slot instead of failing at once. Callers
        # that scan a folder pass one shared slot_deadline, so stuck slots
        # cost one wait per call, not one per file. invoke() runs this in
        # a worker thread (asyncio.to_thread), so waiting here never
        # blocks an event loop. A slot-wait failure is not a parse
        # timeout: the file is not marked timed out and can be retried.
        wait = self.settings.timeout_seconds
        if slot_deadline is not None:
            wait = max(0.0, slot_deadline - time.monotonic())
        if not self._slots.acquire(timeout=wait):
            raise AdapterError("Too many PDF parses in progress.")
        result = {}

        def run():
            try:
                result["parsed"] = self._parse(path)
            except Exception as exc:
                result["error"] = exc
            finally:
                self._slots.release()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(self.settings.timeout_seconds)
        if thread.is_alive():
            with self._lock:
                self._timed_out.add(key)
            raise AdapterError("PDF parse timed out.")
        if "error" in result:
            with self._lock:
                self._remember_metadata(
                    key,
                    _Metadata(None, None, None, note=str(result["error"])),
                )
            raise result["error"]
        parsed = result["parsed"]
        size = parsed.size
        with self._lock:
            self._remember_metadata(key, parsed.metadata)
            if size <= 5_000_000:
                while self._cache and (len(self._cache) >= 20 or self._cache_bytes + size > 5_000_000):
                    old = next(iter(self._cache))
                    self._cache_bytes -= self._cache.pop(old).size
                self._cache[key] = parsed
                self._cache_bytes += size
        return parsed

    def read_pages(self, document: str, from_page: int = 1, to_page: int | None = None):
        if from_page < 1:
            raise AdapterError("from_page must be at least 1.")
        if to_page is not None and to_page < 1:
            raise AdapterError("to_page must be at least 1.")
        if to_page is not None and to_page < from_page:
            raise AdapterError("to_page must not be before from_page.")
        pages = self._document(document).pages
        if from_page > len(pages):
            raise AdapterError("Page out of range.")
        end = to_page if to_page is not None else from_page
        cut = False
        if end - from_page + 1 > self.settings.max_pages_per_call:
            end = from_page + self.settings.max_pages_per_call - 1
            cut = True
        end = min(end, len(pages))
        has_text = _has_text_layer(pages)
        text = "\n".join(pages[from_page - 1 : end]) if has_text else ""
        if len(text.encode()) > self.settings.max_bytes_per_call:
            text = text.encode()[: self.settings.max_bytes_per_call].decode(errors="ignore")
            cut = True
        notes = []
        if not has_text:
            notes.append(_NO_TEXT_NOTE)
        if cut:
            notes.append("Result cut.")
        return {
            "document": document,
            "from_page": from_page,
            "to_page": end,
            "text": text,
            "has_text_layer": has_text,
            "cut": cut,
            "note": " ".join(notes),
        }

    def search(self, query: str, document: str | None = None):
        if not query or not query.strip():
            raise AdapterError("Search query must not be blank.")
        # Any whitespace in the query matches any whitespace on the page,
        # so a phrase that wraps to a new line still matches. The match
        # position is in the page text itself; a casefold() position can
        # shift (ß casefolds to ss) and put the snippet in the wrong place.
        pattern = re.compile(r"\s+".join(map(re.escape, query.split())), re.IGNORECASE)
        if document is not None:
            items = [(document, self._resolve(document))]
        else:
            items = list(self._documents().items())
        scanned = items[: self.settings.max_documents_per_call]
        slot_deadline = time.monotonic() + self.settings.timeout_seconds

        results = []
        skipped = []
        image_only = []
        has_text = False
        result_cut = False
        for name, path in scanned:
            try:
                pages = self._document(name, path, slot_deadline=slot_deadline).pages
            except AdapterError as exc:
                if document is not None:
                    raise
                skipped.append({"document": name, "reason": str(exc)})
                continue
            if _has_text_layer(pages):
                has_text = True
            else:
                image_only.append(name)
            for i, page in enumerate(pages, 1):
                match = pattern.search(page)
                if match is None:
                    continue
                idx = match.start()
                if len(results) >= self.settings.max_search_results:
                    result_cut = True
                    break
                results.append(
                    {
                        "document": name,
                        "page": i,
                        "snippet": page[max(0, idx - 40) : idx + 80],
                    }
                )
            if result_cut:
                break

        notes = []
        if len(items) > len(scanned):
            notes.append(
                f"Search cut: only the first {len(scanned)} of {len(items)} documents were "
                f"scanned (max_documents_per_call={self.settings.max_documents_per_call}); "
                "pass document=<name from list_documents> to search one of the others."
            )
        if result_cut:
            notes.append(f"Search cut at max_search_results ({self.settings.max_search_results}).")
        if image_only:
            notes.append(f"No text layer (scanned?) in {', '.join(image_only)}; OCR is not supported.")
        if skipped:
            notes.append(f"Skipped {len(skipped)} document(s); see skipped.")
        if not items:
            notes.append("No documents match include.")
        return {
            "results": results,
            "cut": result_cut or len(items) > len(scanned),
            "note": " ".join(notes),
            "skipped": skipped,
            "has_text_layer": has_text,
        }

    def discover_tools(self) -> list[ToolDefinition]:
        s = self.settings
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_list_documents",
                description=(
                    "List the PDF documents matching the configured include globs, with page "
                    "count, title and whether each has a text layer. Call this first: the "
                    f"document argument of {self.adapter_id}_read_pages and "
                    f"{self.adapter_id}_search must be a name returned here. At most "
                    f"{s.max_documents_per_call} uncached documents are parsed per call; "
                    "entries not checked yet, and bad files, say so in their note instead of "
                    "failing the list; call again to check more, as metadata is cached."
                ),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                metadata={"side_effect": "read"},
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_read_pages",
                description=(
                    "Read pages of one PDF as extracted text, 1-based. The document must be a "
                    f"name from {self.adapter_id}_list_documents. At most "
                    f"{s.max_pages_per_call} pages and {s.max_bytes_per_call} bytes are "
                    "returned per call, and a cut result says so. Image-only PDFs have no text "
                    "layer (no OCR): they return empty text with has_text_layer false and a note."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "document": {
                            "type": "string",
                            "description": f"A document name from {self.adapter_id}_list_documents.",
                        },
                        "from_page": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "First page to read, 1-based (default 1).",
                        },
                        "to_page": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Last page to read, 1-based (default: from_page).",
                        },
                    },
                    "required": ["document"],
                    "additionalProperties": False,
                },
                metadata={"side_effect": "read"},
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_search",
                description=(
                    "Search extracted PDF text for a case-insensitive phrase (any whitespace "
                    "in the query matches any whitespace on the page, including line breaks), "
                    "returning "
                    "document, page and snippet per match. Only documents with a text layer "
                    "are searchable: image-only PDFs are named in the note, and encrypted or "
                    "corrupt files are listed in skipped with the reason. Omit document to "
                    "search every listed document, or give a name from "
                    f"{self.adapter_id}_list_documents to search one. At most "
                    f"{s.max_documents_per_call} documents and {s.max_search_results} results "
                    "per call, and a cut result says so; to search a document past that cap, "
                    "pass it as document."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Substring to find; must not be blank.",
                        },
                        "document": {
                            "type": "string",
                            "description": (
                                f"Optional: one document name from "
                                f"{self.adapter_id}_list_documents."
                            ),
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                metadata={"side_effect": "read"},
            ),
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == f"{self.adapter_id}_list_documents":
            return await asyncio.to_thread(self.list_documents)
        if tool_name == f"{self.adapter_id}_read_pages":
            return await asyncio.to_thread(
                self.read_pages,
                arguments["document"],
                arguments.get("from_page", 1),
                arguments.get("to_page"),
            )
        if tool_name == f"{self.adapter_id}_search":
            return await asyncio.to_thread(
                self.search, arguments["query"], arguments.get("document")
            )
        raise AdapterError(f"Unknown tool '{tool_name}'")
