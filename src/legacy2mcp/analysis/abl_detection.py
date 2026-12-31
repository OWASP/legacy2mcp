"""Conservative content-based identification for shared OpenEdge ABL extensions."""

from __future__ import annotations

import posixpath
import re

# Matches `{path/to/file.i ...}` include references in ABL source.
_INCLUDE_RE = re.compile(r"\{\s*([A-Za-z0-9_./\\\-]+\.i)\b", re.IGNORECASE)

# Explicit OpenEdge ABL class/interface markers for `.cls` files (shared with VB6, Apex, LaTeX).
_ABL_CLS_MARKER_RE = re.compile(
    r"(?im)^[ \t]*(?:"
    r"USING[ \t]+(?:OpenEdge|Progress)\."
    r"|INHERITS[ \t]+(?:OpenEdge|Progress)\."
    r"|CLASS[ \t]+[A-Za-z_][A-Za-z0-9_.]*[ \t]*(?::|INHERITS\b|IMPLEMENTS\b|ABSTRACT\b|FINAL\b|SERIALIZABLE\b|USE-WIDGET-POOL\b)"
    r"|METHOD[ \t]+(?:PUBLIC|PRIVATE|PROTECTED|INTERNAL|PACKAGE-PRIVATE|PACKAGE-PROTECTED)\b"
    r"|END[ \t]+CLASS[ \t]*\."
    r")"
)
_VB6_CLS_MARKER_RE = re.compile(
    r"(?im)^[ \t]*(?:VERSION[ \t]+1\.0[ \t]+CLASS\b|Attribute[ \t]+VB_Name\b|End[ \t]+(?:Sub|Function|Property)\b)"
)
_APEX_CLS_MARKER_RE = re.compile(
    r"(?im)^[ \t]*(?:@(?:RestResource|IsTest|HttpGet|HttpPost)\b|(?:public|global|private)[ \t]+(?:with[ \t]+sharing[ \t]+)?class[ \t]+\w+[ \t]*\{)"
)
_LATEX_CLS_MARKER_RE = re.compile(
    r"(?m)\\(?:NeedsTeXFormat|ProvidesClass|LoadClass|DeclareOption)\b"
)

# Markers for `.p`/`.w` (shared with Prolog, MATLAB, Pascal, CWEB) and `.i` (shared with C/SWIG).
_PROLOG_MARKER_RE = re.compile(r"(?m)(?:^\s*\?-|:\-)")
_MATLAB_MARKER_RE = re.compile(r"(?m)^[ \t]*function[ \t]+(?:\[[^\]]*\]|[A-Za-z_]\w*)[ \t]*=")
_CWEB_MARKER_RE = re.compile(r"(?m)^[ \t]*@(?:[*cpdf](?:[ \t]|$)|<[^>\n]+>[ \t]*=)")
_C_PREPROC_RE = re.compile(r"(?m)^[ \t]*#[ \t]*(?:include|define|ifndef|ifdef|pragma)\b")
_SWIG_MARKER_RE = re.compile(r"(?m)^[ \t]*%(?:module|include|typemap)\b")

_ABL_CODE_MARKER_RE = re.compile(
    r"(?im)(?:"
    r"\b(?:PROCEDURE|FUNCTION|END[ \t]+PROCEDURE|END[ \t]+FUNCTION|END[ \t]+CLASS|DEFINE|DEF)\b"
    r"|\b(?:TEMP-TABLE|WORK-TABLE|NO-LOCK|EXCLUSIVE-LOCK|SHARE-LOCK|NO-UNDO|NO-ERROR|BUFFER-COPY)\b"
    r"|\b(?:FOR[ \t]+EACH|FIND[ \t]+(?:FIRST|LAST|NEXT|PREV|CURRENT|[A-Za-z_])|OUTPUT[ \t]+(?:STREAM|STREAM-HANDLE|TO|THROUGH))\b"
    r"|\b(?:CREATE|DELETE|ASSIGN)[ \t]+[A-Za-z_]"
    r"|\bRUN[ \t]+(?:[A-Za-z0-9_./\\\-]+\.p\b|VALUE\s*\(|[A-Za-z_][A-Za-z0-9_\-]*)"
    r"|\bUSING[ \t]+(?:OpenEdge|Progress)\."
    r"|\b(?:INPUT|OUTPUT|INPUT-OUTPUT)[ \t]+PARAMETER\b"
    r"|&(?:ANALYZE-SUSPEND|ANALYZE-RESUME)\b"
    r"|\b_UIB-CODE-BLOCK\b"
    r"|\{\s*[A-Za-z0-9_./\\\-]+\.i\b"
    r"|\bDO[ \t]*:"
    r")"
)


_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:/")


def resolve_abl_include(caller_rel: str, target: str) -> str | None:
    """Resolve an in-repo ABL `{path/file.i}` include target to a repo-relative POSIX path."""
    cleaned = target.replace("\\", "/").strip()
    if not cleaned or cleaned.startswith("/") or _DRIVE_ABS_RE.match(cleaned):
        return None
    base_dir = posixpath.dirname(caller_rel)
    joined = posixpath.join(base_dir, cleaned) if base_dir else cleaned
    norm = posixpath.normpath(joined)
    if norm in ("", ".") or norm.startswith("/") or norm == ".." or norm.startswith("../"):
        return None
    if norm.startswith("./"):
        norm = norm[2:]
    return norm


def abl_include_targets(text: str, caller_rel: str) -> list[str]:
    """Return resolved repo-relative POSIX paths for in-repo literal `.i` includes in `text`."""
    resolved: list[str] = []
    for target in _INCLUDE_RE.findall(text):
        path = resolve_abl_include(caller_rel, target)
        if path is not None:
            resolved.append(path)
    return resolved


def is_abl_cls_text(text: str) -> bool:
    """Return True if a `.cls` file looks like OpenEdge ABL rather than VB6, Apex, or LaTeX."""
    if _VB6_CLS_MARKER_RE.search(text) or _LATEX_CLS_MARKER_RE.search(text) or _APEX_CLS_MARKER_RE.search(text):
        return False
    return _ABL_CLS_MARKER_RE.search(text) is not None


def is_abl_procedure_text(text: str) -> bool:
    """Return True if a `.p` or `.w` file looks like OpenEdge ABL rather than Prolog, MATLAB, or CWEB."""
    if _PROLOG_MARKER_RE.search(text) or _MATLAB_MARKER_RE.search(text) or _CWEB_MARKER_RE.search(text):
        return False
    return _ABL_CODE_MARKER_RE.search(text) is not None


def is_abl_include_text(text: str) -> bool:
    """Return True if a `.i` file looks like OpenEdge ABL rather than C or SWIG."""
    if _C_PREPROC_RE.search(text) or _SWIG_MARKER_RE.search(text):
        return False
    return _ABL_CODE_MARKER_RE.search(text) is not None
