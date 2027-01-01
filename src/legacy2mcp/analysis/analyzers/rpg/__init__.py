"""The rpg analyzer: `analyzer.py` holds the code; see README.md.

Names read from this package (`from ...analyzers.rpg import X`) come from
`analyzer.py`, matching the per-language analyzer package layout.
"""

from __future__ import annotations

import importlib
from typing import Any

_SUBMODULES = {"analyzer"}


def __getattr__(name: str) -> Any:
    if name.startswith("__") or name in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f"{__name__}.analyzer"), name)
