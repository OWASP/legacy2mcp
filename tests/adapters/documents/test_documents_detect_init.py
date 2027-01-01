from legacy2mcp.cli import _documents_config
from legacy2mcp.detect import detect


def _write(path, text="# Hi\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_detect_single_files(tmp_path):
    for name in ("guide.md", "notes.txt", "MANUAL.DOCX"):
        f = _write(tmp_path / name, "text\n")
        assert detect(str(f)).kind == "documents"


def test_detect_folder_and_config(tmp_path):
    _write(tmp_path / "guide.md")
    (tmp_path / "sub").mkdir()
    _write(tmp_path / "sub" / "notes.txt", "text\n")
    assert detect(str(tmp_path)).kind == "documents"
    cfg, todos = _documents_config(str(tmp_path))
    adapter = cfg["adapters"][0]
    assert adapter["type"] == "documents"
    assert adapter["config"]["root"] == str(tmp_path.resolve())
    assert adapter["config"]["include"] == [
        "**/*.[dD][oO][cC][xX]",
        "**/*.[mM][dD]",
        "**/*.[tT][xX][tT]",
    ]
    assert todos


def test_single_file_config_escapes_name(tmp_path):
    f = _write(tmp_path / "a b [1].md")
    cfg, _ = _documents_config(str(f))
    config = cfg["adapters"][0]["config"]
    assert config["root"] == str(tmp_path.resolve())
    assert "a b" in config["include"][0]

    from legacy2mcp.adapters.documents.adapter import DocumentsAdapter
    from legacy2mcp.adapters.documents.settings import DocumentsAdapterSettings

    adapter = DocumentsAdapter("docs", DocumentsAdapterSettings(**config))
    listed = adapter.list_documents()["documents"]
    assert [d["document"] for d in listed] == ["a b [1].md"]


def test_code_repo_with_docs_stays_source(tmp_path):
    _write(tmp_path / "docs" / "guide.md")
    _write(tmp_path / "main.py", "print('hi')\n")
    assert detect(str(tmp_path)).kind == "local_path"


def test_top_level_document_with_source_stays_source(tmp_path):
    _write(tmp_path / "README.md")
    _write(tmp_path / "src" / "main.py", "print('hi')\n")
    assert detect(str(tmp_path)).kind == "local_path"


def test_nested_document_only_is_not_a_documents_folder(tmp_path):
    _write(tmp_path / "docs" / "guide.md")
    assert detect(str(tmp_path)).kind == "local_path"


def test_documents_folder_ignores_excluded_trees(tmp_path):
    _write(tmp_path / "guide.md")
    for folder, name in (("node_modules/pkg", "index.js"), (".git/hooks", "hook.py")):
        _write(tmp_path / folder / name, "x\n")
    assert detect(str(tmp_path)).kind == "documents"


def test_mixed_pdf_and_documents_folder_stays_pdf(tmp_path):
    _write(tmp_path / "guide.md")
    (tmp_path / "manual.pdf").write_bytes(b"%PDF-1.4\n")
    assert detect(str(tmp_path)).kind == "pdf"
