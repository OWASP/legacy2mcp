import asyncio
import zipfile

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.documents.adapter import DocumentsAdapter
from legacy2mcp.adapters.documents.settings import DocumentsAdapterSettings


def make_docx(path):
    from docx import Document

    doc = Document()
    doc.add_heading("Runbook", level=1)
    doc.add_paragraph("First paragraph.")
    doc.add_paragraph("step one", style="List Number")
    doc.add_paragraph("step two", style="List Number")
    doc.add_paragraph("a bullet", style="List Bullet")
    table = doc.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Name"
    table.rows[0].cells[1].text = "Value|x"
    table.rows[1].cells[0].text = "alpha"
    table.rows[1].cells[1].text = "beta"
    doc.add_heading("After the table", level=2)
    doc.add_paragraph("Tail paragraph.")
    doc.save(str(path))
    return path


@pytest.fixture
def root(tmp_path):
    (tmp_path / "guide.md").write_text(
        "# Guide\n\nHello wrapped\nphrase here.\n\n```\n# not a heading\n```\n\n"
        "## Second part\n\nBody text.\n",
        encoding="utf-8",
    )
    (tmp_path / "notes.txt").write_text("plain notes\n", encoding="utf-8")
    make_docx(tmp_path / "runbook.docx")
    return tmp_path


def adapter(root, **kwargs):
    return DocumentsAdapter("runbooks", DocumentsAdapterSettings(root=str(root), **kwargs))


def test_list_read_search(root):
    a = adapter(root)
    listed = a.list_documents()
    assert [d["document"] for d in listed["documents"]] == [
        "guide.md",
        "notes.txt",
        "runbook.docx",
    ]
    by_name = {d["document"]: d for d in listed["documents"]}
    assert by_name["guide.md"]["format"] == "markdown"
    assert by_name["guide.md"]["headings"] == ["Guide", "Second part"]
    assert by_name["notes.txt"]["format"] == "text"
    assert by_name["notes.txt"]["headings"] == []
    assert by_name["runbook.docx"]["format"] == "docx"
    assert by_name["runbook.docx"]["headings"] == ["Runbook", "After the table"]
    assert by_name["guide.md"]["size_bytes"] > 0
    assert listed["skipped"] == [] and listed["cut"] is False

    read = a.read_document("guide.md")
    assert read["text"].startswith("# Guide")
    assert read["cut"] is False and read["next_offset"] is None

    found = a.search("wrapped phrase")
    assert found["cut"] is False and found["skipped"] == []
    assert len(found["results"]) == 1
    assert found["results"][0]["document"] == "guide.md"
    assert found["results"][0]["heading"] == "Guide"
    assert "wrapped" in found["results"][0]["snippet"]


def test_docx_headings_tables_lists_in_document_order(root):
    text = adapter(root).read_document("runbook.docx")["text"]
    assert text.index("# Runbook") < text.index("First paragraph.")
    assert "1. step one\n2. step two" in text
    assert "- a bullet" in text
    assert "| Name | Value\\|x |" in text
    assert "| alpha | beta |" in text
    # The table stays between the list and the next heading.
    assert text.index("- a bullet") < text.index("| Name")
    assert text.index("| alpha") < text.index("## After the table")
    assert text.index("## After the table") < text.index("Tail paragraph.")


def test_markdown_code_fence_hash_is_not_a_heading(root):
    a = adapter(root)
    assert a.read_document("guide.md")["headings"] == ["Guide", "Second part"]
    with pytest.raises(AdapterError, match="not found"):
        a.read_document("guide.md", from_heading="not a heading")


def test_from_heading(root):
    read = adapter(root).read_document("guide.md", from_heading="second part")
    assert read["text"].startswith("## Second part")
    assert read["headings"] == ["Second part"]
    with pytest.raises(AdapterError, match="not found"):
        adapter(root).read_document("guide.md", from_heading="Nope")
    with pytest.raises(AdapterError, match="from_heading"):
        adapter(root).read_document("guide.md", from_heading="  ")


def test_uppercase_extensions(root):
    (root / "MANUAL.DOCX").write_bytes((root / "runbook.docx").read_bytes())
    (root / "UPPER.MD").write_text("# Upper\n", encoding="utf-8")
    a = adapter(root)
    names = [d["document"] for d in a.list_documents()["documents"]]
    assert "MANUAL.DOCX" in names and "UPPER.MD" in names
    assert a.read_document("MANUAL.DOCX")["text"].startswith("# Runbook")
    assert a.search("Upper", document="UPPER.MD")["results"]


def test_path_prefix(root):
    (root / "sub").mkdir()
    (root / "sub" / "deep.md").write_text("# Deep\n", encoding="utf-8")
    a = adapter(root)
    listed = a.list_documents(path_prefix="sub/")
    assert [d["document"] for d in listed["documents"]] == ["sub/deep.md"]
    assert a.list_documents(path_prefix="nope/")["documents"] == []


def test_only_listed_names_are_readable(root, tmp_path):
    (root / "secret.md").write_text("# Secret\n", encoding="utf-8")
    a = adapter(root, include=["**/guide.md"])
    assert [d["document"] for d in a.list_documents()["documents"]] == ["guide.md"]
    for bad in ("secret.md", "../secret.md", "/etc/passwd", "", "guide.md/../secret.md"):
        with pytest.raises(AdapterError, match="must be a name from"):
            a.read_document(bad)
    with pytest.raises(AdapterError, match="must be a name from"):
        a.search("Secret", document="secret.md")


def test_symlink_escape_is_never_listed(root, tmp_path):
    outside = tmp_path.parent / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    try:
        (root / "escape.md").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not available")
    a = adapter(root)
    names = [d["document"] for d in a.list_documents()["documents"]]
    assert "escape.md" not in names
    with pytest.raises(AdapterError, match="must be a name from"):
        a.read_document("escape.md")
    assert a.search("Outside")["results"] == []


def test_hidden_lock_and_unsupported_files_are_skipped(root):
    (root / ".hidden.md").write_text("# Hidden\n", encoding="utf-8")
    (root / "~$runbook.docx").write_bytes(b"lock")
    (root / "image.png").write_bytes(b"\x89PNG")
    a = adapter(root, include=["**/*"])
    listed = a.list_documents()
    skipped = {s["document"]: s["reason"] for s in listed["skipped"]}
    assert "Hidden" in skipped[".hidden.md"]
    assert "lock" in skipped["~$runbook.docx"]
    assert "Unsupported" in skipped["image.png"]
    names = [d["document"] for d in listed["documents"]]
    assert ".hidden.md" not in names and "image.png" not in names
    found = a.search("Hidden")
    assert found["results"] == []
    assert {s["document"] for s in found["skipped"]} >= {".hidden.md", "image.png"}


def test_binary_and_corrupt_files_are_reported_not_fatal(root):
    (root / "binary.md").write_bytes(b"\x00\x01\x02binary")
    (root / "broken.docx").write_bytes(b"not a zip")
    a = adapter(root)
    listed = {d["document"]: d for d in a.list_documents()["documents"]}
    assert "Binary" in listed["binary.md"]["note"]
    assert "Corrupt" in listed["broken.docx"]["note"]
    assert listed["guide.md"]["note"] == ""
    found = a.search("Guide")
    assert [r["document"] for r in found["results"]] == ["guide.md"]
    assert {s["document"] for s in found["skipped"]} == {"binary.md", "broken.docx"}
    with pytest.raises(AdapterError, match="Binary"):
        a.read_document("binary.md")
    with pytest.raises(AdapterError, match="Binary"):
        a.search("x", document="binary.md")


def test_truncation_and_offset_continuation(root):
    (root / "long.txt").write_text("abcdefghij" * 10, encoding="utf-8")
    a = adapter(root, max_bytes_per_call=30)
    first = a.read_document("long.txt")
    assert first["cut"] is True and len(first["text"]) == 30
    assert first["next_offset"] == 30 and "offset=30" in first["note"]
    rest = a.read_document("long.txt", offset=first["next_offset"])
    assert first["text"] + rest["text"][:30] == ("abcdefghij" * 10)[:60]
    with pytest.raises(AdapterError, match="offset"):
        a.read_document("long.txt", offset=-1)
    with pytest.raises(AdapterError, match="offset"):
        a.read_document("long.txt", offset=True)
    with pytest.raises(AdapterError, match="past the end"):
        a.read_document("long.txt", offset=10_000)


def test_blank_query_rejected(root):
    a = adapter(root)
    for query in ("", "   ", None):
        with pytest.raises(AdapterError, match="blank"):
            a.search(query)


def test_search_caps(root):
    for i in range(5):
        (root / f"doc{i}.md").write_text(f"# Doc {i}\n\nneedle needle\n", encoding="utf-8")
    a = adapter(root, max_search_results=3, max_documents_per_call=2)
    found = a.search("needle")
    assert len(found["results"]) == 3
    assert found["cut"] is True and "cut" in found["note"]
    # One named document past the folder cap is still searchable.
    assert a.search("needle", document="doc4.md")["results"]


def test_list_parses_at_most_max_documents_per_call(root):
    a = adapter(root, max_documents_per_call=1)
    first = a.list_documents()
    assert first["cut"] is True
    assert sum(1 for d in first["documents"] if d["headings"] is None) == 2
    a.list_documents()
    third = a.list_documents()
    assert third["cut"] is False
    assert all(d["headings"] is not None for d in third["documents"])


def test_unzipped_docx_size_checked_before_parsing(root):
    big = root / "big.docx"
    with zipfile.ZipFile(big, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", "x" * 50_000)
    assert big.stat().st_size < 10_000
    a = adapter(root, max_file_bytes=10_000)
    with pytest.raises(AdapterError, match="Unzipped"):
        a.read_document("big.docx")


def test_oversized_file_refused(root):
    a = adapter(root, max_file_bytes=10)
    with pytest.raises(AdapterError, match="max_file_bytes"):
        a.read_document("guide.md")


def test_parse_slots_are_bounded_and_wait_failure_is_not_a_timeout(root):
    a = adapter(root, timeout_seconds=0.2)
    assert a._slots.acquire(timeout=1) and a._slots.acquire(timeout=1)
    try:
        with pytest.raises(AdapterError, match="Too many"):
            a.read_document("guide.md")
    finally:
        a._slots.release()
        a._slots.release()
    # The file was not marked timed out: it reads fine once a slot frees.
    assert a.read_document("guide.md")["text"].startswith("# Guide")


def test_tools_and_exact_dispatch(root):
    a = adapter(root)
    tools = a.discover_tools()
    assert [t.name for t in tools] == ["runbooks_list", "runbooks_read", "runbooks_search"]
    for tool in tools:
        assert tool.input_schema["additionalProperties"] is False
        assert tool.metadata["side_effect"] == "read"
        assert "runbooks_list" in tool.description or tool.name == "runbooks_list"
    read_schema = tools[1].input_schema
    assert read_schema["properties"]["offset"]["minimum"] == 0
    assert read_schema["required"] == ["path"]

    async def run():
        listed = await a.invoke("runbooks_list", {})
        assert listed["documents"]
        read = await a.invoke("runbooks_read", {"path": "guide.md"})
        assert read["text"].startswith("# Guide")
        found = await a.invoke("runbooks_search", {"query": "Guide"})
        assert found["results"]
        for name, args in (
            ("runbooks_list_documents", {}),
            ("other_list", {}),
            ("runbooks_read", {}),
            ("runbooks_read", {"path": "guide.md", "bogus": 1}),
            ("runbooks_read", {"path": "guide.md", "offset": 1.5}),
            ("runbooks_search", {}),
            ("runbooks_search", {"query": "  "}),
            ("runbooks_list", {"path_prefix": 3}),
        ):
            with pytest.raises(AdapterError):
                await a.invoke(name, args)

    asyncio.run(run())


def test_config_wiring_builds_adapter(root):
    from legacy2mcp.config import AdapterConfig
    from legacy2mcp.server import build_adapter

    config = AdapterConfig(id="runbooks", type="documents", config={"root": str(root)})
    built = build_adapter(config)
    assert [t.name for t in built.discover_tools()] == [
        "runbooks_list",
        "runbooks_read",
        "runbooks_search",
    ]
