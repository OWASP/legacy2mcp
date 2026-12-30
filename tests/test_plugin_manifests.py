"""The agent plugin manifests stay valid and in step with the package version.

One plugin folder, plugins/legacy2mcp/, is published to several clients:
the Agent Plugins format (Codex, Cursor, Grok Build), Claude Code's
.claude-plugin manifest, two marketplace files and the Gemini / Antigravity
extension manifest at the repository root.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "legacy2mcp"
VERSION = re.search(r'(?m)^version\s*=\s*"([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8")).group(1)

# Agent Plugins 1.x: the only top-level fields plugin.json may have.
AGENT_PLUGIN_FIELDS = {
    "$schema", "name", "displayName", "version", "description", "author", "homepage",
    "repository", "license", "privacyPolicyUrl", "termsOfServiceUrl", "keywords", "extensions",
}
# 1-64 characters of a-z, 0-9, "-" and ".", alphanumeric at both ends, no "--" or "..".
AGENT_PLUGIN_NAME = re.compile(r"^(?!.*(--|\.\.))[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?$")
# Agent Skills: lowercase letters, digits and single hyphens, at most 64 characters.
SKILL_NAME = re.compile(r"^(?!.*--)[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _skills() -> list[Path]:
    return sorted(p for p in (PLUGIN / "skills").iterdir() if (p / "SKILL.md").is_file())


def test_agent_plugin_manifest_follows_the_standard():
    manifest = _json(PLUGIN / "plugin.json")
    assert re.fullmatch(r"https://agent-plugins\.org/schemas/1\.\d+\.\d+/plugin\.schema\.json", manifest["$schema"])
    assert set(manifest) <= AGENT_PLUGIN_FIELDS
    assert AGENT_PLUGIN_NAME.fullmatch(manifest["name"])
    assert set(manifest.get("author", {})) <= {"name", "email", "url"}
    assert all(isinstance(k, str) for k in manifest.get("keywords", []))


def test_claude_plugin_manifest_matches_the_agent_plugin_manifest():
    agent = _json(PLUGIN / "plugin.json")
    claude = _json(PLUGIN / ".claude-plugin" / "plugin.json")
    for field in ("name", "version", "description", "license", "repository", "homepage"):
        assert claude[field] == agent[field], field


@pytest.mark.parametrize("path, keys", [
    ("plugins/legacy2mcp/plugin.json", ["version"]),
    ("plugins/legacy2mcp/.claude-plugin/plugin.json", ["version"]),
    ("plugins/legacy2mcp/.cursor-plugin/plugin.json", ["version"]),
    ("gemini-extension.json", ["version"]),
    ("server.json", ["version"]),
])
def test_every_manifest_carries_the_package_version(path, keys):
    data = _json(ROOT / path)
    for key in keys:
        assert data[key] == VERSION, f"{path}: {key} is {data[key]}, pyproject.toml says {VERSION}"


def test_claude_marketplace_lists_the_plugin_folder():
    market = _json(ROOT / ".claude-plugin" / "marketplace.json")
    assert {"name", "owner", "plugins"} <= set(market)
    assert market["name"] not in {"claude-plugins-official", "anthropic-marketplace"}
    [entry] = market["plugins"]
    assert entry["name"] == _json(PLUGIN / "plugin.json")["name"]
    assert entry["version"] == VERSION
    assert entry["source"].startswith("./") and ".." not in entry["source"]
    assert (ROOT / entry["source"]).resolve() == PLUGIN


def test_codex_marketplace_lists_the_plugin_folder():
    market = _json(ROOT / ".agents" / "plugins" / "marketplace.json")
    [entry] = market["plugins"]
    assert entry["name"] == _json(PLUGIN / "plugin.json")["name"]
    assert {"installation", "authentication"} <= set(entry["policy"])
    assert entry["category"]
    source = entry["source"]
    assert source["source"] == "local" and source["path"].startswith("./") and ".." not in source["path"]
    # Resolved from the marketplace root (the repository), not from .agents/plugins/.
    assert (ROOT / source["path"]).resolve() == PLUGIN


def test_gemini_extension_loads_an_existing_context_file():
    manifest = _json(ROOT / "gemini-extension.json")
    assert re.fullmatch(r"[a-z0-9-]+", manifest["name"])
    assert (ROOT / manifest.get("contextFileName", "GEMINI.md")).is_file()


def test_there_are_skills_and_each_is_valid():
    skills = _skills()
    assert {p.name for p in skills} >= {"legacy2mcp", "legacy2mcp-connect", "legacy2mcp-analyze", "legacy2mcp-wire"}
    for skill in skills:
        text = (skill / "SKILL.md").read_text(encoding="utf-8")
        match = re.match(r"---\n(.*?)\n---\n", text, re.S)
        assert match, f"{skill.name}: SKILL.md has no frontmatter"
        front = yaml.safe_load(match.group(1))
        assert front["name"] == skill.name, f"{skill.name}: frontmatter name must match the folder"
        assert SKILL_NAME.fullmatch(front["name"])
        assert 0 < len(front["description"]) <= 1024, f"{skill.name}: description must be 1-1024 characters"
        assert text[match.end():].strip(), f"{skill.name}: SKILL.md has no body"



def test_cursor_plugin_manifest_and_marketplace():
    agent = _json(PLUGIN / "plugin.json")
    cursor = _json(PLUGIN / ".cursor-plugin" / "plugin.json")
    assert AGENT_PLUGIN_NAME.fullmatch(cursor["name"])
    for field in ("name", "version", "description", "license", "repository", "homepage"):
        assert cursor[field] == agent[field], field
    assert set(cursor["author"]) <= {"name", "email"}

    market = _json(ROOT / ".cursor-plugin" / "marketplace.json")
    assert {"name", "owner", "plugins"} <= set(market) and market["owner"]["name"]
    [entry] = market["plugins"]
    assert entry["name"] == cursor["name"] and entry["version"] == VERSION
    assert not entry["source"].startswith("/") and ".." not in entry["source"]
    assert (ROOT / entry["source"]).resolve() == PLUGIN


def test_cursor_rules_have_frontmatter():
    rules = sorted((PLUGIN / "rules").glob("*.mdc"))
    assert rules
    for rule in rules:
        text = rule.read_text(encoding="utf-8")
        match = re.match(r"---\n(.*?)\n---\n", text, re.S)
        assert match, f"{rule.name}: no frontmatter"
        front = yaml.safe_load(match.group(1))
        assert front["description"] and isinstance(front.get("alwaysApply", False), bool)
        assert text[match.end():].strip()
