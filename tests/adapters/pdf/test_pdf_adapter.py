import asyncio
import os
import shutil
import time
from pathlib import Path

import pytest
from pypdf import PdfWriter

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.pdf.adapter import PdfAdapter, _ParsedPdf
from legacy2mcp.adapters.pdf.settings import PdfAdapterSettings

FIX = Path(__file__).parents[2] / "fixtures" / "pdf"


def adapter(root, **kw):
    return PdfAdapter("manuals", PdfAdapterSettings(root=str(root), **kw))


def make(tmp_path, **kw):
    shutil.copy(FIX / "text.pdf", tmp_path / "text.pdf")
    return adapter(tmp_path, **kw)


def test_list_read_search(tmp_path):
    a = make(tmp_path)
    assert a.adapter_id == "manuals"
    assert a.list_documents() == [
        {
            "document": "text.pdf",
            "page_count": 1,
            "title": None,
            "has_text_layer": True,
            "note": "",
        }
    ]
    read = a.read_pages("text.pdf", 1, 1)
    assert read["text"] == "Hello PDF Search"
    assert read["has_text_layer"] is True and read["cut"] is False
    result = a.search("hello")
    assert result["results"][0]["document"] == "text.pdf"
    assert result["results"][0]["page"] == 1
    assert "Hello" in result["results"][0]["snippet"]
    assert result["cut"] is False and result["skipped"] == []
    assert result["has_text_layer"] is True


def test_only_listed_names_are_readable(tmp_path):
    (tmp_path / "docs").mkdir()
    shutil.copy(FIX / "text.pdf", tmp_path / "docs" / "manual.pdf")
    shutil.copy(FIX / "text.pdf", tmp_path / "text.pdf")

    top_only = adapter(tmp_path, include=["*.pdf"])
    assert [d["document"] for d in top_only.list_documents()] == ["text.pdf"]
    with pytest.raises(AdapterError):
        top_only.read_pages("docs/manual.pdf", 1, 1)

    docs_only = adapter(tmp_path, include=["docs/*.pdf"])
    assert [d["document"] for d in docs_only.list_documents()] == ["docs/manual.pdf"]
    assert docs_only.read_pages("docs/manual.pdf", 1, 1)["text"] == "Hello PDF Search"
    # The bare file name is not a listed name, even though it exists under root.
    with pytest.raises(AdapterError):
        docs_only.read_pages("manual.pdf", 1, 1)


def test_symlink_alias_inside_root_is_not_a_listed_name(tmp_path):
    a = make(tmp_path)
    os.symlink(tmp_path / "text.pdf", tmp_path / "link.pdf")
    assert [d["document"] for d in a.list_documents()] == ["text.pdf"]
    with pytest.raises(AdapterError):
        a.read_pages("link.pdf", 1, 1)


def test_image_only_keeps_real_pages(tmp_path):
    writer = PdfWriter()
    writer.add_metadata({"/Title": "Scanned Manual"})
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)
    with open(tmp_path / "scan.pdf", "wb") as fh:
        writer.write(fh)
    a = make(tmp_path)

    read = a.read_pages("scan.pdf", 1, 3)
    assert read["to_page"] == 3
    assert read["text"] == ""
    assert read["has_text_layer"] is False
    assert "No text layer" in read["note"]
    assert a.read_pages("scan.pdf", 3, 3)["has_text_layer"] is False
    with pytest.raises(AdapterError):
        a.read_pages("scan.pdf", 4, 4)

    listed = {d["document"]: d for d in a.list_documents()}
    assert listed["scan.pdf"]["page_count"] == 3
    assert listed["scan.pdf"]["title"] == "Scanned Manual"
    assert listed["scan.pdf"]["has_text_layer"] is False
    assert "No text layer" in listed["scan.pdf"]["note"]
    assert listed["text.pdf"]["has_text_layer"] is True

    # The old marker text must not be searchable.
    result = a.search("text", document="scan.pdf")
    assert result["results"] == []
    assert result["has_text_layer"] is False
    assert "No text layer" in result["note"]
    assert result["skipped"] == []

    folder = a.search("hello")
    assert [r["document"] for r in folder["results"]] == ["text.pdf"]
    assert folder["has_text_layer"] is True
    assert "scan.pdf" in folder["note"]


@pytest.mark.parametrize("query", ["", "   ", "\t\n"])
def test_search_rejects_blank_query(tmp_path, query):
    with pytest.raises(AdapterError, match="blank"):
        make(tmp_path).search(query)


def test_search_skips_encrypted_and_corrupt_in_folder(tmp_path):
    shutil.copy(FIX / "encrypted.pdf", tmp_path / "encrypted.pdf")
    (tmp_path / "bad.pdf").write_bytes(b"nope")
    result = make(tmp_path).search("hello")
    assert [r["document"] for r in result["results"]] == ["text.pdf"]
    skipped = {s["document"]: s["reason"] for s in result["skipped"]}
    assert "Encrypted" in skipped["encrypted.pdf"]
    assert "Corrupt" in skipped["bad.pdf"]
    assert result["cut"] is False


def test_search_document_cap_is_reported(tmp_path):
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        shutil.copy(FIX / "text.pdf", tmp_path / name)
    result = adapter(tmp_path, max_documents_per_call=2).search("hello")
    assert [r["document"] for r in result["results"]] == ["a.pdf", "b.pdf"]
    assert result["cut"] is True
    assert "first 2 of 3 documents" in result["note"]
    assert "max_documents_per_call" in result["note"]
    assert "pass document=" in result["note"]


def test_list_documents_bad_file_and_parse_bound(tmp_path):
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        shutil.copy(FIX / "text.pdf", tmp_path / name)
    (tmp_path / "bad.pdf").write_bytes(b"nope")
    a = adapter(tmp_path, max_documents_per_call=2)

    first = {d["document"]: d for d in a.list_documents()}
    assert first["a.pdf"]["has_text_layer"] is True
    assert first["b.pdf"]["has_text_layer"] is True
    assert first["bad.pdf"]["has_text_layer"] is None
    assert first["bad.pdf"]["page_count"] is None and first["bad.pdf"]["title"] is None
    assert "Not checked" in first["bad.pdf"]["note"]
    assert first["c.pdf"]["has_text_layer"] is None

    # Cached documents do not consume the parse budget, so the next call
    # reaches the rest; the bad file is reported, not fatal.
    second = {d["document"]: d for d in a.list_documents()}
    assert second["c.pdf"]["has_text_layer"] is True
    assert second["bad.pdf"]["has_text_layer"] is None
    assert "Corrupt" in second["bad.pdf"]["note"]


def test_out_of_range(tmp_path):
    with pytest.raises(AdapterError):
        make(tmp_path).read_pages("text.pdf", 9, 9)


@pytest.mark.parametrize(
    ("from_page", "to_page"), [(0, None), (0, 0), (1, 0), (3, 2)]
)
def test_read_pages_rejects_bad_page_range(tmp_path, from_page, to_page):
    with pytest.raises(AdapterError):
        make(tmp_path).read_pages("text.pdf", from_page, to_page)


def test_read_pages_schema():
    tools = {t.name: t for t in PdfAdapter(
        "manuals", PdfAdapterSettings(root="/tmp/docs")
    ).discover_tools()}
    read = tools["manuals_read_pages"].input_schema
    assert read["properties"]["from_page"]["minimum"] == 1
    assert read["properties"]["to_page"]["minimum"] == 1
    assert all(t.input_schema["additionalProperties"] is False for t in tools.values())


@pytest.mark.parametrize("doc", ["../text.pdf", "/etc/passwd"])
def test_escape(tmp_path, doc):
    with pytest.raises(AdapterError):
        make(tmp_path).read_pages(doc, 1, 1)


def test_symlink_escape(tmp_path):
    outside = tmp_path.parent / "outside.pdf"
    shutil.copy(FIX / "text.pdf", outside)
    os.symlink(outside, tmp_path / "link.pdf")
    with pytest.raises(AdapterError):
        make(tmp_path).read_pages("link.pdf", 1, 1)


def test_corrupt_and_size(tmp_path):
    (tmp_path / "bad.pdf").write_bytes(b"nope")
    with pytest.raises(AdapterError):
        adapter(tmp_path).read_pages("bad.pdf", 1, 1)
    with pytest.raises(AdapterError):
        make(tmp_path, max_file_bytes=10).read_pages("text.pdf", 1, 1)


def test_caps_cut(tmp_path):
    assert make(tmp_path, max_pages_per_call=1).read_pages("text.pdf", 1, 5)["cut"] is True
    assert make(tmp_path, max_bytes_per_call=1).read_pages("text.pdf", 1, 1)["cut"] is True
    # Exactly at the cap, with nothing left over, is not cut.
    exact = make(tmp_path, max_search_results=1).search("hello")
    assert len(exact["results"]) == 1 and exact["cut"] is False

    for name in ("a.pdf", "b.pdf"):
        shutil.copy(FIX / "text.pdf", tmp_path / name)
    over = adapter(tmp_path, max_search_results=2).search("hello")
    assert len(over["results"]) == 2 and over["cut"] is True
    assert "max_search_results" in over["note"]


def test_reread_and_timeout(tmp_path, monkeypatch):
    a = make(tmp_path)
    a.read_pages("text.pdf", 1, 1)
    time.sleep(0.01)
    os.utime(tmp_path / "text.pdf", None)
    a.read_pages("text.pdf", 1, 1)
    monkeypatch.setattr(PdfAdapter, "_parse", lambda self, p: time.sleep(1))
    with pytest.raises(AdapterError):
        adapter(tmp_path, timeout_seconds=0.01).read_pages("text.pdf", 1, 1)


def test_thread_cap_and_cache_bound(tmp_path):
    a = make(tmp_path)
    assert a._slots._value == 2
    assert a._cache_bytes == 0


def test_list_metadata_comes_from_cache_without_reparsing(tmp_path, monkeypatch):
    writer = PdfWriter()
    writer.add_metadata({"/Title": "Quarterly Report"})
    writer.add_blank_page(width=200, height=200)
    writer.add_blank_page(width=200, height=200)
    with open(tmp_path / "report.pdf", "wb") as fh:
        writer.write(fh)
    a = make(tmp_path)

    calls = []
    original = PdfAdapter._parse

    def counting(self, path):
        calls.append(path.name)
        return original(self, path)

    monkeypatch.setattr(PdfAdapter, "_parse", counting)
    listed = {d["document"]: d for d in a.list_documents()}
    assert listed["report.pdf"]["page_count"] == 2
    assert listed["report.pdf"]["title"] == "Quarterly Report"
    assert listed["text.pdf"]["page_count"] == 1

    # Reading, searching and listing again reuse the cached parse.
    a.read_pages("text.pdf", 1, 1)
    a.search("hello")
    a.list_documents()
    assert sorted(calls) == ["report.pdf", "text.pdf"]


def test_tool_descriptions_say_what_is_searchable_and_the_limits(tmp_path):
    a = make(tmp_path, max_pages_per_call=7, max_bytes_per_call=1234,
             max_documents_per_call=9, max_search_results=11)
    tools = {t.name: t.description for t in a.discover_tools()}
    assert "manuals_list_documents" in tools["manuals_read_pages"]
    assert "7 pages" in tools["manuals_read_pages"]
    assert "1234 bytes" in tools["manuals_read_pages"]
    assert "no text layer" in tools["manuals_read_pages"]
    search = tools["manuals_search"]
    assert "case-insensitive phrase" in search
    assert "any whitespace" in search
    assert "Only documents with a text layer are searchable" in search
    assert "skipped" in search
    assert "manuals_list_documents" in search
    assert "9 documents" in search and "11 results" in search
    assert "pass it as document" in search
    listing = tools["manuals_list_documents"]
    assert "page count" in listing and "title" in listing
    assert "9 uncached documents" in listing


def test_invoke_matches_exact_tool_names_only(tmp_path):
    a = make(tmp_path)
    listed = asyncio.run(a.invoke("manuals_list_documents", {}))
    assert listed[0]["document"] == "text.pdf"
    found = asyncio.run(a.invoke("manuals_search", {"query": "hello"}))
    assert found["results"][0]["page"] == 1
    for name in (
        "other_list_documents",
        "manuals_list_documents_extra",
        "xmanuals_search",
        "manuals_read_page",
        "list_documents",
    ):
        with pytest.raises(AdapterError, match="Unknown tool"):
            asyncio.run(a.invoke(name, {}))


def test_list_more_than_text_cache_eventually_reports_all(tmp_path, monkeypatch):
    for i in range(45):
        shutil.copy(FIX / "text.pdf", tmp_path / f"doc{i:02d}.pdf")
    a = adapter(tmp_path)  # parses at most 20 uncached documents per call

    calls = []
    original = PdfAdapter._parse

    def counting(self, path):
        calls.append(path.name)
        return original(self, path)

    monkeypatch.setattr(PdfAdapter, "_parse", counting)

    def checked(entries):
        return sum(1 for e in entries if e["page_count"] is not None)

    assert checked(a.list_documents()) == 20
    assert checked(a.list_documents()) == 40
    entries = a.list_documents()
    assert checked(entries) == 45
    assert all(
        e["page_count"] == 1 and e["has_text_layer"] is True and e["note"] == ""
        for e in entries
    )
    # Metadata is cached apart from the 20-entry text cache, so a further
    # list neither loses entries nor re-parses evicted documents.
    assert checked(a.list_documents()) == 45
    assert len(calls) == 45


def test_search_matches_wrapped_phrase_and_snippet_position(tmp_path, monkeypatch):
    shutil.copy(FIX / "text.pdf", tmp_path / "text.pdf")
    pages = ["This is not\nmedical advice today. " + "ß" * 100 + " Hello target"]
    monkeypatch.setattr(
        PdfAdapter, "_parse", lambda self, path: _ParsedPdf(pages=pages, title=None)
    )
    a = adapter(tmp_path)

    wrapped = a.search("not   medical\tadvice")
    assert len(wrapped["results"]) == 1
    assert "not\nmedical advice" in wrapped["results"][0]["snippet"]

    # casefold() expands each ß to ss, so a casefold position would point
    # far past the real match and the snippet would miss it.
    after_sharp_s = a.search("hello target")
    assert len(after_sharp_s["results"]) == 1
    assert "Hello target" in after_sharp_s["results"][0]["snippet"]


def test_four_folder_searches_at_once_all_finish(tmp_path, monkeypatch):
    for i in range(6):
        shutil.copy(FIX / "text.pdf", tmp_path / f"doc{i}.pdf")
    original = PdfAdapter._parse

    def slow(self, path):
        time.sleep(0.2)
        return original(self, path)

    monkeypatch.setattr(PdfAdapter, "_parse", slow)
    a = adapter(tmp_path, timeout_seconds=10)

    async def run_all():
        return await asyncio.gather(
            *(a.invoke("manuals_search", {"query": "hello"}) for _ in range(4))
        )

    for result in asyncio.run(run_all()):
        assert result["skipped"] == []
        assert len(result["results"]) == 6


def test_slot_wait_failure_does_not_mark_file_timed_out(tmp_path):
    a = make(tmp_path, timeout_seconds=0.05)
    assert a._slots.acquire(blocking=False)
    assert a._slots.acquire(blocking=False)
    try:
        with pytest.raises(AdapterError, match="Too many PDF parses"):
            a.read_pages("text.pdf", 1, 1)
    finally:
        a._slots.release()
        a._slots.release()
    # The file itself never timed out, so it must still be readable.
    assert a.read_pages("text.pdf", 1, 1)["text"] == "Hello PDF Search"


def test_stuck_slots_do_not_make_folder_search_wait_per_file(tmp_path):
    for i in range(6):
        shutil.copy(FIX / "text.pdf", tmp_path / f"doc{i}.pdf")
    a = adapter(tmp_path, timeout_seconds=0.3)
    assert a._slots.acquire(blocking=False)
    assert a._slots.acquire(blocking=False)
    try:
        started = time.monotonic()
        result = a.search("hello")
        elapsed = time.monotonic() - started
    finally:
        a._slots.release()
        a._slots.release()
    assert len(result["skipped"]) == 6
    assert elapsed < 1.0  # one shared wait, not 6 x timeout_seconds


def test_shared_deadline_limits_slot_wait_not_total_parse_time(tmp_path, monkeypatch):
    # Each file parses in 0.3s (well under the 1s timeout) but six of
    # them take ~1.8s in total. The shared deadline only limits time
    # spent waiting for a parse slot, so all six must still be
    # searched/listed. Margins are wide so a slow CI runner scheduling
    # the parse thread late cannot trip the per-file timeout.
    for i in range(6):
        shutil.copy(FIX / "text.pdf", tmp_path / f"doc{i}.pdf")
    original = PdfAdapter._parse

    def slow(self, path):
        time.sleep(0.3)
        return original(self, path)

    monkeypatch.setattr(PdfAdapter, "_parse", slow)

    result = adapter(tmp_path, timeout_seconds=1.0).search("hello")
    assert result["skipped"] == []
    assert len(result["results"]) == 6

    listed = adapter(tmp_path, timeout_seconds=1.0).list_documents()
    assert all(d["page_count"] == 1 and d["note"] == "" for d in listed)
