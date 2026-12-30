"""The Docker image's default command must start on its own.

MCP registries (Glama, for one) build the root Dockerfile, run the image with
no other container and no network, and expect it to answer `initialize` and
`tools/list`. A default config that reaches out to a service (the SOAP demo's
WSDL, say) makes the server exit at startup, and the registry build fails.
"""

from __future__ import annotations

import re
from pathlib import Path

from legacy2mcp.config import load_config
from legacy2mcp.server import Legacy2McpApp

ROOT = Path(__file__).resolve().parents[1]
APP = "/app/"  # the Dockerfile's WORKDIR


def _default_config() -> Path:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^WORKDIR /app$", dockerfile, re.M)
    match = re.search(r"^ENV CONFIG_PATH=(\S+)$", dockerfile, re.M)
    assert match, "the Dockerfile sets no default CONFIG_PATH"
    assert match.group(1).startswith(APP)
    return Path(match.group(1)[len(APP):])


def test_the_default_config_is_copied_into_the_image():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    top = _default_config().parts[0]
    assert re.search(rf"^COPY {top}/ ", dockerfile, re.M), f"{top}/ is not copied into the image"


def test_the_default_config_starts_and_lists_tools_offline(monkeypatch):
    # Relative paths in the config resolve from the WORKDIR, i.e. the repo root here.
    monkeypatch.chdir(ROOT)
    config = load_config(str(_default_config()))
    assert all(adapter.type == "spreadsheet" for adapter in config.adapters), (
        "the default config must not need the network or another container"
    )
    app = Legacy2McpApp(config)  # loads every adapter and discovers its tools
    try:
        assert app._tools
    finally:
        app.close()
