"""The contributor skill for adding an analyzer must stay accurate as the code moves.

It names real files and functions; a rename that leaves it pointing at nothing
would send contributors (and their coding agents) the wrong way.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / ".claude" / "skills" / "legacy2mcp-add-analyzer"
SKILL = SKILL_DIR / "SKILL.md"


def _frontmatter(text: str) -> dict[str, str]:
    match = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    assert match, "SKILL.md must start with a --- frontmatter block"
    fields = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def test_frontmatter_follows_the_agent_skills_rules():
    fields = _frontmatter(SKILL.read_text(encoding="utf-8"))
    assert fields["name"] == SKILL_DIR.name
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", fields["name"])
    assert 1 <= len(fields["description"]) <= 1024


def test_every_repo_path_it_names_exists():
    text = SKILL.read_text(encoding="utf-8")
    paths = {p for p in re.findall(r"`((?:src|tests|docs)/[^`\s]+)`", text) if "<" not in p}
    assert paths, "expected the skill to point at real files"
    missing = sorted(p for p in paths if not (ROOT / p).exists())
    assert not missing, f"SKILL.md names files that don't exist: {missing}"


def test_its_relative_links_resolve():
    text = SKILL.read_text(encoding="utf-8")
    links = re.findall(r"\]\((\.\.?/[^)#]+)", text)
    assert links
    broken = sorted(link for link in links if not (SKILL_DIR / link).resolve().exists())
    assert not broken, f"broken links in SKILL.md: {broken}"


def test_the_names_it_tells_contributors_to_use_exist():
    from legacy2mcp.analysis import model, walk
    from legacy2mcp.analysis.analyzers import common, default_analyzers
    from legacy2mcp.analysis.risk import rules

    assert callable(common.sql_effect) and callable(default_analyzers) and callable(rules.classify_effect)
    assert isinstance(walk.LANGUAGE_BY_EXT, dict)
    text = SKILL.read_text(encoding="utf-8")
    for kind in model.SIDE_EFFECT_KINDS:
        if kind != "unresolved":
            assert f"`{kind}`" in text, f"side-effect kind {kind!r} missing from the skill"
    for kind in model.ENTRY_POINT_KINDS:
        assert f"`{kind}`" in text, f"entry-point kind {kind!r} missing from the skill"
    assert "`unresolved`" in text
    for golden_test in ("tests/test_analysis_golden.py", "tests/test_analysis_sql_effect.py"):
        assert (ROOT / golden_test).exists()
    assert "def test_a_long_text_after_a_call_keyword_is_read_quickly" in (
        ROOT / "tests/test_analysis_sql_effect.py"
    ).read_text(encoding="utf-8")


def test_the_guide_links_to_it():
    guide = (ROOT / "docs" / "adding-an-analyzer.md").read_text(encoding="utf-8")
    assert "../.claude/skills/legacy2mcp-add-analyzer/SKILL.md" in guide
