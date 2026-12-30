"""The javascript analyzer: `analyzer.py` holds the code; see README.md.

`legacy2mcp.analysis.analyzers.javascript` used to be the analyzer module itself.
Names read from this package (`from ...analyzers.javascript import X`) still come
from `analyzer.py`, so older imports keep working. Patch `analyzer` itself,
not this package.
"""

from __future__ import annotations

import importlib
from typing import Any

_SUBMODULES = {"analyzer"}


def __getattr__(name: str) -> Any:
    if name.startswith("__") or name in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f"{__name__}.analyzer"), name)
