import shutil
from pathlib import Path

from legacy2mcp.cli import _pdf_config
from legacy2mcp.detect import detect

FIX = Path(__file__).parents[2] / "fixtures" / "pdf" / "text.pdf"


def test_detect_file(tmp_path):
    f = tmp_path / "a b [1].pdf"
    shutil.copy(FIX, f)
    assert detect(str(f)).kind == "pdf"
    cfg, _ = _pdf_config(str(f))
    assert cfg["adapters"][0]["config"]["root"] == str(tmp_path.resolve())
    assert "a b" in cfg["adapters"][0]["config"]["include"][0]


def test_detect_folder(tmp_path):
    shutil.copy(FIX, tmp_path / "x.pdf")
    assert detect(str(tmp_path)).kind == "pdf"
    cfg, _ = _pdf_config(str(tmp_path))
    assert cfg["adapters"][0]["config"]["include"] == ["**/*.[pP][dD][fF]"]


def test_detect_pdf_folder_with_nested_pdfs_and_no_source(tmp_path):
    shutil.copy(FIX, tmp_path / "manual.pdf")
    (tmp_path / "docs").mkdir()
    shutil.copy(FIX, tmp_path / "docs" / "other.pdf")
    assert detect(str(tmp_path)).kind == "pdf"


def test_detect_code_repo_with_docs_manual_stays_source(tmp_path):
    (tmp_path / "docs").mkdir()
    shutil.copy(FIX, tmp_path / "docs" / "manual.pdf")
    (tmp_path / "main.py").write_text("print('hi')\n")
    assert detect(str(tmp_path)).kind == "local_path"


def test_detect_top_level_pdf_with_source_stays_source(tmp_path):
    shutil.copy(FIX, tmp_path / "manual.pdf")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n")
    assert detect(str(tmp_path)).kind == "local_path"


def test_detect_nested_pdf_only_is_not_a_pdf_folder(tmp_path):
    (tmp_path / "docs").mkdir()
    shutil.copy(FIX, tmp_path / "docs" / "manual.pdf")
    assert detect(str(tmp_path)).kind == "local_path"


def test_detect_pdf_folder_ignores_excluded_trees(tmp_path):
    shutil.copy(FIX, tmp_path / "manual.pdf")
    for folder, name in (("node_modules/pkg", "index.js"), (".git/hooks", "hook.py")):
        path = tmp_path / folder
        path.mkdir(parents=True)
        (path / name).write_text("x\n")
    assert detect(str(tmp_path)).kind == "pdf"


def test_detect_uppercase_pdf_folder(tmp_path):
    shutil.copy(FIX, tmp_path / "MANUAL.PDF")
    assert detect(str(tmp_path)).kind == "pdf"
    cfg, _ = _pdf_config(str(tmp_path))
    assert cfg["adapters"][0]["config"]["include"] == ["**/*.[pP][dD][fF]"]

    from legacy2mcp.adapters.pdf.adapter import PdfAdapter
    from legacy2mcp.adapters.pdf.settings import PdfAdapterSettings

    a = PdfAdapter("manuals", PdfAdapterSettings(root=str(tmp_path)))
    assert [d["document"] for d in a.list_documents()] == ["MANUAL.PDF"]
    assert a.read_pages("MANUAL.PDF", 1, 1)["text"] == "Hello PDF Search"

