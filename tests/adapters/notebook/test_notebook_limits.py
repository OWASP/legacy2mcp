import json

from legacy2mcp.adapters.notebook.adapter import NotebookAdapter
from legacy2mcp.adapters.notebook.settings import NotebookAdapterSettings


def make(tmp_path, cells):
    (tmp_path / "a.ipynb").write_text(
        json.dumps({"nbformat": 4, "metadata": {}, "cells": cells}), encoding="utf-8"
    )
    return NotebookAdapter("nb", NotebookAdapterSettings(root=str(tmp_path)))


def test_title_hides_token(tmp_path):
    token = "ghp_" + "a1" * 20
    adapter = make(tmp_path, [{"cell_type": "markdown", "source": f"# Token {token}"}])
    result = json.dumps(adapter.list_notebooks())
    assert token not in result
    assert "[REDACTED]" in result


def test_read_stays_under_limit(tmp_path):
    cells = [{"cell_type": "code", "source": "print(1)", "outputs": []}] * 20_000
    adapter = make(tmp_path, cells)
    result = adapter.read_cells("a.ipynb")
    assert len(json.dumps(result).encode()) <= adapter.settings.max_bytes_per_call
    assert result["cut"] is True

def test_search_stays_under_limit(tmp_path):
    cells = [{"cell_type": "code", "source": "x" * 100, "outputs": []}] * 50
    adapter = make(tmp_path, cells)
    adapter.settings.max_bytes_per_call = 500
    result = adapter.search("x")
    assert len(json.dumps(result).encode()) <= 500
    assert result["cut"] is True