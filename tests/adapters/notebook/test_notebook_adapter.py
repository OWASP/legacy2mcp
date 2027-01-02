import asyncio
import json

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.notebook.adapter import NotebookAdapter
from legacy2mcp.adapters.notebook.settings import NotebookAdapterSettings
from legacy2mcp.cli import _notebook_config
from legacy2mcp.detect import detect

# Built at run time so secret scanners don't flag this file.
TOKEN = "ghp_" + "a" * 36


def write(path, cells, **extra):
    nb = {"nbformat": 4, "nbformat_minor": 5, "metadata": {"kernelspec": {"language": "python"}},
          "cells": cells, **extra}
    path.write_text(json.dumps(nb), encoding="utf-8")


def sample(root):
    write(root / "a.ipynb", [
        {"cell_type": "markdown", "source": ["# Sales\n", "totals"]},
        {"cell_type": "code", "source": f"token = '{TOKEN}'", "outputs": [
            {"output_type": "stream", "text": [TOKEN + "\n"]},
            {"output_type": "error", "traceback": ["\x1b[0;31mValueError\x1b[0m: bad"]},
            {"output_type": "display_data", "data": {"image/png": "AAAA", "text/plain": "<Figure>"}},
        ]},
    ])


def adapter(root, **kwargs):
    return NotebookAdapter("nb", NotebookAdapterSettings(root=str(root), **kwargs))


def call(a, name, **args):
    return asyncio.run(a.invoke(f"nb_{name}", args))


def test_list_read_search(tmp_path):
    sample(tmp_path)
    a = adapter(tmp_path)
    assert [t.name for t in a.discover_tools()] == ["nb_list", "nb_read", "nb_search"]
    assert call(a, "list")["notebooks"] == [
        {"notebook": "a.ipynb", "title": "Sales", "cells": 2, "language": "python"}
    ]
    assert call(a, "read", path="a.ipynb")["cells"][1]["outputs"] == []
    assert call(a, "search", query="sales")["results"][0]["cell"] == 1


def test_fake_token_is_redacted_and_outputs_cleaned(tmp_path):
    sample(tmp_path)
    a = adapter(tmp_path, include_outputs=True)
    read = json.dumps(call(a, "read", path="a.ipynb"))
    assert TOKEN not in read
    assert TOKEN not in json.dumps(call(a, "search", query="token"))
    assert call(a, "search", query=TOKEN)["results"] == []
    assert "image/png output omitted" in read
    assert "ValueError: bad" in read
    assert "x1b" not in read and "u001b" not in read


def test_bad_files_do_not_break_list(tmp_path):
    sample(tmp_path)
    (tmp_path / "bad.ipynb").write_text("{oops")
    write(tmp_path / "old.ipynb", [], nbformat=3)
    entries = {e["notebook"]: e for e in call(adapter(tmp_path), "list")["notebooks"]}
    assert "note" in entries["bad.ipynb"] and "note" in entries["old.ipynb"]
    assert entries["a.ipynb"]["cells"] == 2


def test_only_allowed_files(tmp_path):
    root = tmp_path / "root"
    (root / ".ipynb_checkpoints").mkdir(parents=True)
    write(tmp_path / "outside.ipynb", [])
    write(root / ".ipynb_checkpoints" / "a-checkpoint.ipynb", [])
    (root / "link.ipynb").symlink_to(tmp_path / "outside.ipynb")
    a = adapter(root)
    assert call(a, "list")["notebooks"] == []
    for name in ("link.ipynb", "../outside.ipynb"):
        with pytest.raises(AdapterError):
            call(a, "read", path=name)


def test_limits_say_cut(tmp_path):
    write(tmp_path / "a.ipynb", [{"cell_type": "code", "source": "x" * 100}] * 3)
    read = call(adapter(tmp_path, max_bytes_per_call=200), "read", path="a.ipynb")
    assert read["cut"] and len(read["cells"][0]["source"]) == 50
    found = call(adapter(tmp_path, max_search_results=1), "search", query="x")
    assert found["cut"] and len(found["results"]) == 1


@pytest.mark.parametrize("config", [{}, {"root": "a", "path": "b"}, {"root": " "},
                                    {"root": "a", "include": ["../*"]}])
def test_bad_settings(config):
    with pytest.raises(ValueError):
        NotebookAdapterSettings(**config)


def test_detect_and_init(tmp_path):
    sample(tmp_path)
    (tmp_path / "README.md").write_text("notes")
    assert detect(str(tmp_path)).kind == "notebook"
    assert detect(str(tmp_path / "a.ipynb")).kind == "notebook"
    for target in (tmp_path, tmp_path / "a.ipynb"):
        cfg = _notebook_config(str(target))[0]["adapters"][0]["config"]
        assert call(NotebookAdapter("nb", NotebookAdapterSettings(**cfg)), "list")["notebooks"]


def test_code_repo_with_a_notebook_stays_source(tmp_path):
    sample(tmp_path)
    (tmp_path / "main.py").write_text("print(1)\n")
    assert detect(str(tmp_path)).kind == "local_path"
