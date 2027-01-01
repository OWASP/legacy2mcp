"""Read-only documents adapter: Word, Markdown and text files."""

from __future__ import annotations

import asyncio
import re
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.documents.settings import DocumentsAdapterSettings

_FORMATS = {".docx": "docx", ".md": "markdown", ".txt": "text"}
# Metadata is tiny (format, size, capped headings) and is cached apart from
# the extracted text, so listing a folder with more documents than the text
# cache holds still makes progress instead of re-parsing evicted files.
_MAX_METADATA_ENTRIES = 1000
_MAX_HEADINGS_IN_METADATA = 50
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)")


@dataclass
class _Heading:
    level: int
    title: str
    offset: int  # character offset of the heading line in the text


@dataclass
class _ParsedDocument:
    text: str
    headings: list[_Heading] = field(default_factory=list)

    @property
    def size(self) -> int:
        return len(self.text.encode())

    @property
    def metadata(self) -> "_Metadata":
        return _Metadata(
            headings=[h.title for h in self.headings[:_MAX_HEADINGS_IN_METADATA]],
            note=(
                f"Only the first {_MAX_HEADINGS_IN_METADATA} headings are listed."
                if len(self.headings) > _MAX_HEADINGS_IN_METADATA
                else ""
            ),
        )


@dataclass
class _Metadata:
    headings: list[str] | None
    note: str = ""
    failed: bool = False


def _headings_of(text: str) -> list[_Heading]:
    """Markdown headings in `text`, ignoring `#` lines inside code fences."""
    headings: list[_Heading] = []
    fence: str | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        fence_match = _FENCE_RE.match(stripped)
        if fence_match:
            marker = fence_match.group(1)[:3]
            if fence is None:
                fence = marker
            elif stripped.strip().startswith(fence) and not stripped.strip().strip("`~"):
                fence = None
        elif fence is None:
            match = _HEADING_RE.match(stripped)
            if match and match.group(2).strip():
                headings.append(_Heading(len(match.group(1)), match.group(2).strip(), offset))
        offset += len(line)
    return headings


class DocumentsAdapter(BaseAdapter):
    adapter_type = "documents"

    def __init__(self, adapter_id: str, settings: DocumentsAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.root = Path(settings.root).expanduser().resolve()
        self._cache: dict[tuple, _ParsedDocument] = {}
        self._metadata_cache: dict[tuple, _Metadata] = {}
        self._timed_out: set[tuple] = set()
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(2)
        self._cache_bytes = 0

    # --- which documents exist -------------------------------------------

    def _scan(self) -> tuple[dict[str, Path], list[dict[str, str]]]:
        """The one rule for "is this document allowed": the names `list`
        returns, mapped to their resolved paths, plus the matched files
        that were skipped (hidden, Word lock files, unsupported formats).

        A name is listed only if it matches an `include` glob, resolves to
        a file inside root (so a symlink escaping root is never listed),
        and `_resolve` accepts exactly these names and no others.
        """
        docs: dict[str, Path] = {}
        skipped: dict[str, str] = {}
        if not self.root.is_dir():
            return docs, []
        for pat in self.settings.include:
            for p in self.root.glob(pat):
                try:
                    rp = p.resolve()
                    if self.root not in rp.parents or not rp.is_file():
                        continue
                except OSError:
                    continue
                name = rp.relative_to(self.root).as_posix()
                base = rp.name
                if base.startswith("~$"):
                    skipped[name] = "Word lock file, skipped."
                elif any(part.startswith(".") for part in Path(name).parts):
                    skipped[name] = "Hidden file, skipped."
                elif rp.suffix.lower() not in _FORMATS:
                    skipped[name] = (
                        f"Unsupported format '{rp.suffix.lower()}'; "
                        "only .docx, .md and .txt are read."
                    )
                else:
                    docs[name] = rp
                    skipped.pop(name, None)
        return dict(sorted(docs.items())), [
            {"document": name, "reason": skipped[name]} for name in sorted(skipped)
        ]

    def _documents(self) -> dict[str, Path]:
        return self._scan()[0]

    def _resolve(self, document: Any) -> Path:
        if (
            not isinstance(document, str)
            or not document
            or Path(document).is_absolute()
            or ".." in Path(document).parts
        ):
            raise AdapterError(f"Document must be a name from {self.adapter_id}_list, inside root.")
        path = self._documents().get(document)
        if path is None:
            raise AdapterError(f"Document must be a name from {self.adapter_id}_list, inside root.")
        if path.stat().st_size > self.settings.max_file_bytes:
            raise AdapterError("File over max_file_bytes.")
        return path

    # --- parsing ----------------------------------------------------------

    def _parse(self, path: Path) -> _ParsedDocument:
        fmt = _FORMATS[path.suffix.lower()]
        if fmt == "docx":
            text = self._parse_docx(path)
        else:
            text = self._parse_text(path)
        headings = _headings_of(text) if fmt != "text" else []
        return _ParsedDocument(text=text, headings=headings)

    def _parse_text(self, path: Path) -> str:
        raw = path.read_bytes()
        if b"\x00" in raw:
            raise AdapterError("Binary file, skipped: not readable as text.")
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AdapterError("Binary or non-UTF-8 file, skipped: not readable as text.") from exc

    def _parse_docx(self, path: Path) -> str:
        # A .docx is a zip: check the unzipped size before handing it to
        # the parser, so a small file cannot expand without bound.
        try:
            with zipfile.ZipFile(path) as archive:
                infos = archive.infolist()
                unzipped = sum(info.file_size for info in infos)
        except zipfile.BadZipFile as exc:
            raise AdapterError(f"Corrupt .docx (not a zip file): {exc}") from exc
        if len(infos) > 10_000:
            raise AdapterError("Corrupt .docx: too many entries in the zip file.")
        if unzipped > self.settings.max_file_bytes:
            raise AdapterError("Unzipped .docx size is over max_file_bytes; refusing to parse it.")
        try:
            from docx import Document
            from docx.table import Table
            from docx.text.paragraph import Paragraph
        except ImportError as exc:
            raise AdapterError("Install legacy2mcp[documents]") from exc
        try:
            document = Document(str(path))
            blocks: list[tuple[bool, str]] = []  # (is_list_item, text)
            number = 0
            # Walk the body elements in order, so headings, paragraphs,
            # lists and tables come out where they are in the document
            # instead of all paragraphs first and all tables after.
            for child in document.element.body.iterchildren():
                tag = child.tag.rsplit("}", 1)[-1]
                if tag == "p":
                    paragraph = Paragraph(child, document)
                    text = paragraph.text.strip()
                    if not text:
                        number = 0
                        continue
                    style = (paragraph.style.name if paragraph.style else "") or ""
                    style_id = (paragraph.style.style_id if paragraph.style else "") or ""
                    heading = re.fullmatch(r"Heading (\d+)", style) or re.fullmatch(
                        r"Heading(\d+)", style_id
                    )
                    if heading:
                        level = min(int(heading.group(1)), 6)
                        blocks.append((False, f"{'#' * level} {text}"))
                        number = 0
                    elif style == "Title" or style_id == "Title":
                        blocks.append((False, f"# {text}"))
                        number = 0
                    elif "List Bullet" in style or style == "List Paragraph":
                        indent = (
                            "  "
                            if style.rstrip()[-1:].isdigit() and not style.endswith("1")
                            else ""
                        )
                        blocks.append((True, f"{indent}- {text}"))
                        number = 0
                    elif "List Number" in style:
                        number += 1
                        blocks.append((True, f"{number}. {text}"))
                    else:
                        blocks.append((False, text))
                        number = 0
                elif tag == "tbl":
                    table = Table(child, document)
                    rows = []
                    for row in table.rows:
                        cells = [
                            " ".join(cell.text.split()).replace("|", "\\|") for cell in row.cells
                        ]
                        rows.append("| " + " | ".join(cells) + " |")
                    if rows:
                        blocks.append((False, "\n".join(rows)))
                    number = 0
            out = ""
            previous_list = False
            for is_list, block in blocks:
                if out:
                    out += "\n" if is_list and previous_list else "\n\n"
                out += block
                previous_list = is_list
            return out + ("\n" if blocks else "")
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(f"Corrupt .docx: {exc}") from exc

    # --- cache / bounded parsing (same shape as the PDF adapter) ---------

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

    def _cached_metadata(self, path: Path) -> _Metadata | None:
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
                raise AdapterError("Document parse timed out previously; file unchanged.")
        return None

    def _document(
        self, document: str, path: Path | None = None, slot_deadline=None
    ) -> _ParsedDocument:
        path = path if path is not None else self._resolve(document)
        key = self._cache_key(path)
        with self._lock:
            if key in self._cache:
                parsed = self._cache.pop(key)
                self._cache[key] = parsed
                self._remember_metadata(key, parsed.metadata)
                return parsed
            if key in self._timed_out:
                raise AdapterError("Document parse timed out previously; file unchanged.")
            failed = self._metadata_cache.get(key)
            if failed is not None and failed.failed:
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
            raise AdapterError("Too many document parses in progress.")
        result: dict[str, Any] = {}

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
            raise AdapterError("Document parse timed out.")
        if "error" in result:
            error = result["error"]
            if not isinstance(error, AdapterError):
                error = AdapterError(str(error))
            with self._lock:
                self._remember_metadata(key, _Metadata(None, note=str(error), failed=True))
            raise error
        parsed = result["parsed"]
        size = parsed.size
        with self._lock:
            self._remember_metadata(key, parsed.metadata)
            if size <= 5_000_000:
                while self._cache and (
                    len(self._cache) >= 20 or self._cache_bytes + size > 5_000_000
                ):
                    old = next(iter(self._cache))
                    self._cache_bytes -= self._cache.pop(old).size
                self._cache[key] = parsed
                self._cache_bytes += size
        return parsed

    # --- tools ------------------------------------------------------------

    def list_documents(self, path_prefix: str | None = None):
        if path_prefix is not None and not isinstance(path_prefix, str):
            raise AdapterError("path_prefix must be a string.")
        docs, skipped = self._scan()
        if path_prefix:
            docs = {name: path for name, path in docs.items() if name.startswith(path_prefix)}
            skipped = [s for s in skipped if s["document"].startswith(path_prefix)]
        entries = []
        parses = 0
        unchecked = 0
        # One shared deadline for waiting on a parse slot, so stuck slots
        # cannot make the call wait once per document.
        slot_deadline = time.monotonic() + self.settings.timeout_seconds
        for name, path in docs.items():
            entry: dict[str, Any] = {
                "document": name,
                "format": _FORMATS[path.suffix.lower()],
                "size_bytes": None,
                "headings": None,
                "note": "",
            }
            try:
                entry["size_bytes"] = path.stat().st_size
                metadata = self._cached_metadata(path)
                if metadata is None:
                    if parses >= self.settings.max_documents_per_call:
                        unchecked += 1
                        entry["note"] = (
                            "Not checked in this call: list parses at most "
                            f"{self.settings.max_documents_per_call} uncached documents "
                            "per call; call again to check more."
                        )
                    else:
                        parses += 1
                        metadata = self._document(name, path, slot_deadline=slot_deadline).metadata
                if metadata is not None:
                    entry["headings"] = metadata.headings
                    entry["note"] = metadata.note
            except AdapterError as exc:
                # One bad file must not break the list.
                entry["headings"] = None
                entry["note"] = str(exc)
            except OSError:
                entry["headings"] = None
                entry["note"] = "Document not found."
            entries.append(entry)
        notes = []
        if unchecked:
            notes.append(
                f"{unchecked} document(s) not checked in this call "
                f"(max_documents_per_call={self.settings.max_documents_per_call}); "
                "call again to check more, as metadata is cached."
            )
        if skipped:
            notes.append(f"Skipped {len(skipped)} file(s); see skipped.")
        if not entries and not skipped:
            notes.append("No documents match include.")
        return {
            "documents": entries,
            "skipped": skipped,
            "cut": bool(unchecked),
            "note": " ".join(notes),
        }

    def read_document(
        self,
        path: str,
        from_heading: str | None = None,
        offset: int = 0,
    ):
        if from_heading is not None and (
            not isinstance(from_heading, str) or not from_heading.strip()
        ):
            raise AdapterError("from_heading must be a non-blank heading title.")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise AdapterError("offset must be an integer of at least 0.")
        parsed = self._document(path)
        text = parsed.text
        headings = parsed.headings
        if from_heading is not None:
            wanted = from_heading.strip().lstrip("#").strip().casefold()
            start = next((h for h in headings if h.title.casefold() == wanted), None)
            if start is None:
                raise AdapterError(
                    f"Heading '{from_heading}' not found in {path}; "
                    f"headings come from {self.adapter_id}_list."
                )
            text = text[start.offset :]
            headings = [
                _Heading(h.level, h.title, h.offset - start.offset)
                for h in headings
                if h.offset >= start.offset
            ]
        if offset > len(text):
            raise AdapterError("offset is past the end of the document.")
        chunk = text[offset:]
        cut = False
        if len(chunk.encode()) > self.settings.max_bytes_per_call:
            chunk = chunk.encode()[: self.settings.max_bytes_per_call].decode(errors="ignore")
            cut = True
        next_offset = offset + len(chunk) if cut else None
        notes = []
        if cut:
            notes.append(
                f"Result cut at max_bytes_per_call ({self.settings.max_bytes_per_call}); "
                f"call again with offset={next_offset} to continue."
            )
        return {
            "document": path,
            "format": _FORMATS[Path(path).suffix.lower()],
            "headings": [h.title for h in headings],
            "from_heading": from_heading,
            "offset": offset,
            "next_offset": next_offset,
            "text": chunk,
            "cut": cut,
            "note": " ".join(notes),
        }

    def search(self, query: str, document: str | None = None):
        if not isinstance(query, str) or not query.strip():
            raise AdapterError("Search query must not be blank.")
        # Any whitespace in the query matches any whitespace in the text,
        # so a phrase that wraps to a new line still matches. The match
        # position is in the text itself; a casefold() position can shift
        # (ß casefolds to ss) and put the snippet in the wrong place.
        pattern = re.compile(r"\s+".join(map(re.escape, query.split())), re.IGNORECASE)
        docs, scan_skipped = self._scan()
        if document is not None:
            items = [(document, self._resolve(document))]
            skipped: list[dict[str, str]] = []
        else:
            items = list(docs.items())
            skipped = list(scan_skipped)
        scanned = items[: self.settings.max_documents_per_call]
        slot_deadline = time.monotonic() + self.settings.timeout_seconds

        results = []
        result_cut = False
        for name, path in scanned:
            try:
                parsed = self._document(name, path, slot_deadline=slot_deadline)
            except AdapterError as exc:
                if document is not None:
                    raise
                skipped.append({"document": name, "reason": str(exc)})
                continue
            for match in pattern.finditer(parsed.text):
                if len(results) >= self.settings.max_search_results:
                    result_cut = True
                    break
                heading = None
                for candidate in parsed.headings:
                    if candidate.offset > match.start():
                        break
                    heading = candidate.title
                idx = match.start()
                results.append(
                    {
                        "document": name,
                        "heading": heading,
                        "snippet": parsed.text[max(0, idx - 40) : idx + 80],
                    }
                )
            if result_cut:
                break

        notes = []
        if len(items) > len(scanned):
            notes.append(
                f"Search cut: only the first {len(scanned)} of {len(items)} documents were "
                f"scanned (max_documents_per_call={self.settings.max_documents_per_call}); "
                f"pass document=<name from {self.adapter_id}_list> to search one of the others."
            )
        if result_cut:
            notes.append(f"Search cut at max_search_results ({self.settings.max_search_results}).")
        if skipped:
            notes.append(f"Skipped {len(skipped)} file(s); see skipped.")
        if not items and not skipped:
            notes.append("No documents match include.")
        return {
            "results": results,
            "cut": result_cut or len(items) > len(scanned),
            "note": " ".join(notes),
            "skipped": skipped,
        }

    def discover_tools(self) -> list[ToolDefinition]:
        s = self.settings
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_list",
                description=(
                    "List the Word (.docx), Markdown (.md) and text (.txt) documents "
                    "matching the configured include globs, each with its format, size "
                    "and headings. Call this first: the path argument of "
                    f"{self.adapter_id}_read and the document argument of "
                    f"{self.adapter_id}_search must be a name returned here. Hidden "
                    "files, Word lock files and unsupported formats are reported in "
                    f"skipped, not listed. At most {s.max_documents_per_call} uncached "
                    "documents are parsed per call; entries not checked yet, and bad "
                    "files, say so in their note instead of failing the list; call "
                    "again to check more, as metadata is cached. Optionally give "
                    "path_prefix to list only names under that prefix."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path_prefix": {
                            "type": "string",
                            "description": (
                                "Optional: only list document names starting with "
                                "this prefix, e.g. 'runbooks/'."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                metadata={"side_effect": "read"},
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_read",
                description=(
                    "Read one document as text. The path must be a name from "
                    f"{self.adapter_id}_list. Word headings become Markdown headings, "
                    "tables come row by row with '|' between cells and lists keep "
                    "their bullets/numbers, in document order; Markdown and text "
                    "files are returned as they are. Optionally start at a heading "
                    "with from_heading (a title from the list tool). At most "
                    f"{s.max_bytes_per_call} bytes are returned per call; a cut "
                    "result says so and gives next_offset, which can be passed as "
                    "offset to continue from there."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": f"A document name from {self.adapter_id}_list.",
                        },
                        "from_heading": {
                            "type": "string",
                            "description": (
                                "Optional: start reading at this heading title "
                                f"(from {self.adapter_id}_list)."
                            ),
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "Character offset to continue from, as given by "
                                "next_offset in a cut result (default 0)."
                            ),
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                metadata={"side_effect": "read"},
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_search",
                description=(
                    "Search document text for a case-insensitive phrase (any "
                    "whitespace in the query matches any whitespace in the text, "
                    "including line breaks), returning document, nearest heading "
                    "and snippet per match. Word headings, tables and lists are "
                    "searchable as the text the read tool returns. Omit document "
                    "to search every listed document, or give a name from "
                    f"{self.adapter_id}_list to search one. Binary, hidden and "
                    "unreadable files are listed in skipped with the reason. At "
                    f"most {s.max_documents_per_call} documents and "
                    f"{s.max_search_results} results per call, and a cut result "
                    "says so; to search a document past that cap, pass it as "
                    "document."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Phrase to find; must not be blank.",
                        },
                        "document": {
                            "type": "string",
                            "description": (
                                f"Optional: one document name from {self.adapter_id}_list."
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
        if not isinstance(arguments, dict):
            raise AdapterError("Tool arguments must be an object.")
        if tool_name == f"{self.adapter_id}_list":
            self._check_arguments(arguments, {"path_prefix"})
            return await asyncio.to_thread(self.list_documents, arguments.get("path_prefix"))
        if tool_name == f"{self.adapter_id}_read":
            self._check_arguments(arguments, {"path", "from_heading", "offset"})
            if "path" not in arguments:
                raise AdapterError("path is required.")
            return await asyncio.to_thread(
                self.read_document,
                arguments["path"],
                arguments.get("from_heading"),
                arguments.get("offset", 0),
            )
        if tool_name == f"{self.adapter_id}_search":
            self._check_arguments(arguments, {"query", "document"})
            if "query" not in arguments:
                raise AdapterError("query is required.")
            return await asyncio.to_thread(
                self.search, arguments["query"], arguments.get("document")
            )
        raise AdapterError(f"Unknown tool '{tool_name}'")

    @staticmethod
    def _check_arguments(arguments: dict[str, Any], allowed: set[str]) -> None:
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            raise AdapterError(f"Unknown argument(s): {', '.join(unknown)}.")
