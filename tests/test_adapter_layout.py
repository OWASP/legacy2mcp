"""Every adapter keeps everything about one technology in one place.

`src/legacy2mcp/adapters/<type>/` has the code, config model and a README, the
registry knows it, and its tests are in `tests/adapters/<type>/`. The old flat
module paths still import, so code written before the move keeps working.
"""

from __future__ import annotations

import importlib
import re
import typing
from pathlib import Path

import pytest

from legacy2mcp.adapters import _MOVED
from legacy2mcp.adapters.base import BaseAdapter
from legacy2mcp.adapters.registry import ADAPTERS
from legacy2mcp.config import AdapterConfig

ROOT = Path(__file__).resolve().parents[1]
ADAPTERS_DIR = ROOT / "src" / "legacy2mcp" / "adapters"
TYPES = sorted(typing.get_args(AdapterConfig.model_fields["type"].annotation))


def test_the_registry_covers_exactly_the_config_types():
    assert sorted(ADAPTERS) == TYPES
    assert all(issubclass(cls, BaseAdapter) for cls in ADAPTERS.values())


@pytest.mark.parametrize("adapter_type", TYPES)
def test_each_adapter_has_its_own_folder(adapter_type):
    folder = ADAPTERS_DIR / adapter_type
    for name in ("__init__.py", "adapter.py", "settings.py", "README.md"):
        assert (folder / name).is_file(), f"missing {folder / name}"
    assert ADAPTERS[adapter_type].__module__ == f"legacy2mcp.adapters.{adapter_type}.adapter"
    assert callable(getattr(AdapterConfig, f"{adapter_type}_settings", None))
    tests = ROOT / "tests" / "adapters" / adapter_type
    assert (tests / "__init__.py").is_file() and list(tests.glob("test_*.py")), f"no tests in {tests}"


@pytest.mark.parametrize("adapter_type", TYPES)
def test_each_readme_links_only_to_files_that_exist(adapter_type):
    folder = ADAPTERS_DIR / adapter_type
    text = (folder / "README.md").read_text(encoding="utf-8")
    links = [link.split("#")[0] for link in re.findall(r"\]\(([^)]+)\)", text) if not link.startswith("http")]
    assert links
    broken = [link for link in links if link and not (folder / link).resolve().exists()]
    assert not broken, f"broken links in {adapter_type}/README.md: {broken}"


@pytest.mark.parametrize("old_name", sorted(_MOVED))
def test_old_module_paths_still_import_the_same_module(old_name):
    old = importlib.import_module(f"legacy2mcp.adapters.{old_name}")
    new = importlib.import_module(f"legacy2mcp.adapters.{_MOVED[old_name]}")
    assert old is new


def test_from_package_import_of_an_old_name_works():
    from legacy2mcp.adapters import soap_adapter
    from legacy2mcp.adapters.soap import adapter

    assert soap_adapter is adapter


def test_no_adapter_module_is_left_at_the_top_level():
    flat = sorted(p.name for p in ADAPTERS_DIR.glob("*.py") if p.name not in {"__init__.py", "base.py", "registry.py"})
    assert not flat, f"put these in an adapters/<type>/ folder: {flat}"
