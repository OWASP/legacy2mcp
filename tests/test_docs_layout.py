"""One docs page per adapter (docs/adapters/<type>.md), and no broken links.

Checks every relative link and #anchor in the docs, the top-level READMEs and
the per-adapter READMEs, so moving a section can't silently break a link.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from legacy2mcp.adapters.registry import ADAPTERS

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
PAGES = DOCS / "adapters"

_FENCE = re.compile(r"^\s*(```+|~~~+)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_HTML_ANCHOR = re.compile(r"<a\s+(?:name|id)=\"([^\"]+)\"")


def _strip_code(text: str) -> list[str]:
    """Lines outside fenced code blocks, with inline code removed."""
    out, fence = [], None
    for line in text.split("\n"):
        m = _FENCE.match(line)
        if m:
            marker = m.group(1)[:3]
            if fence is None:
                fence = marker
            elif line.strip().startswith(fence) and not line.strip().strip("`~"):
                fence = None
            continue
        if fence is None:
            out.append(re.sub(r"`[^`]*`", "", line))
    return out


def github_slug(heading: str) -> str:
    text = re.sub(r"`", "", heading.strip().lower())
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    raw = path.read_text(encoding="utf-8")
    seen: dict[str, int] = {}
    found: set[str] = set(_HTML_ANCHOR.findall(raw))
    fence = None
    for line in raw.split("\n"):
        m = _FENCE.match(line)
        if m:
            marker = m.group(1)[:3]
            if fence is None:
                fence = marker
            elif line.strip().startswith(fence) and not line.strip().strip("`~"):
                fence = None
            continue
        if fence is not None:
            continue
        h = _HEADING.match(line)
        if h:
            slug = github_slug(h.group(2))
            n = seen.get(slug, 0)
            found.add(slug if n == 0 else f"{slug}-{n}")
            seen[slug] = n + 1
    return found


def _checked_files() -> list[Path]:
    files = sorted(DOCS.rglob("*.md"))
    files += [ROOT / "README.md", ROOT / "CONTRIBUTING.md"]
    files += sorted((ROOT / "src/legacy2mcp/adapters").glob("*/README.md"))
    return [f for f in files if f.is_file()]


@pytest.mark.parametrize("adapter_type", sorted(ADAPTERS))
def test_every_adapter_has_a_docs_page(adapter_type):
    page = PAGES / f"{adapter_type}.md"
    assert page.is_file(), f"add docs/adapters/{adapter_type}.md (see docs/adding-an-adapter.md)"
    text = page.read_text(encoding="utf-8")
    assert text.startswith("# ") and f"`type: {adapter_type}`" in text.split("\n", 1)[0]
    assert f"[{adapter_type}.md]({adapter_type}.md)" in (PAGES / "README.md").read_text(encoding="utf-8")
    readme = (ROOT / "src/legacy2mcp/adapters" / adapter_type / "README.md").read_text(encoding="utf-8")
    assert f"docs/adapters/{adapter_type}.md" in readme


def test_no_stray_pages():
    pages = {p.stem for p in PAGES.glob("*.md")} - {"README"}
    assert pages == set(ADAPTERS)


@pytest.mark.parametrize("path", _checked_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_relative_links_and_anchors_resolve(path):
    broken = []
    own = None
    for line in _strip_code(path.read_text(encoding="utf-8")):
        for target in _LINK.findall(line):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target):
                continue  # http:, https:, mailto:, ...
            file_part, _, anchor = target.partition("#")
            dest = (path.parent / file_part).resolve() if file_part else path
            if not dest.exists():
                broken.append(f"{target} (no such file)")
                continue
            if anchor and dest.suffix == ".md":
                if dest == path:
                    own = own if own is not None else anchors(path)
                    names = own
                else:
                    names = anchors(dest)
                if anchor not in names:
                    broken.append(f"{target} (no such anchor)")
    assert not broken, "broken links:\n  " + "\n  ".join(broken)
