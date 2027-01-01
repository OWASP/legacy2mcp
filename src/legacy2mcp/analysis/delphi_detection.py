"""Tell Delphi and Free Pascal files from other files that use .pp, .fmx or .lfm."""

from __future__ import annotations

import re

_SPACE = re.compile(r"\s+|//[^\n]*|\{[^}]*\}|\(\*.*?\*\)", re.S)
_PUPPET = re.compile(r"(?m)^[ \t]*(?:class|node|define)[ \t]+[\w:'\".-]+\s{0,9}(?:\([^{]{0,2000})?\{|=>")
_FIRST_WORD = re.compile(r"(?:unit|program|library|package|uses|interface|const|type|var|procedure|function|begin)\b", re.I)
_HEADING = re.compile(r"(?:unit|program|library)\s+[\w.]+", re.I)
_HEADED = re.compile(r"(?:unit|program|library)", re.I)
_END = re.compile(r"(?m)^[ \t]*end\s{0,99}\.(?!\w)", re.I)
_FORM = re.compile(rb"\s*(?:object|inherited|inline)\s+\w", re.I)
FORM_SUFFIXES = (".dfm", ".lfm", ".fmx")


def looks_like_pascal(text: str, suffix: str) -> bool:
    """The first word of a Pascal file is one of a few; Puppet manifests are called .pp too."""
    at = 0
    text = text.lstrip("\ufeff")
    while match := _SPACE.match(text, at):
        at = match.end()
    if not _FIRST_WORD.match(text, at):
        return False
    if heading := _HEADING.match(text, at):  # `program Shop;`, whatever follows
        at_end = heading.end()
        while match := _SPACE.match(text, at_end):
            at_end = match.end()
        if text[at_end:at_end + 1] == ";":
            return True
    if suffix != ".pp":
        return True
    # A program can leave out its heading. What is always there is the `end.`
    return (_HEADED.match(text, at) is not None or _END.search(text, at) is not None) and not _PUPPET.search(text)


def looks_like_form(start: bytes) -> bool:
    """A form as text, or in Delphi's binary format with or without its resource header. Oracle Forms uses .fmx too."""
    if start.startswith(b"TPF0") or start[:1] == b"\xff" and b"TPF0" in start:
        return True
    return bool(_FORM.match(start.removeprefix(b"\xef\xbb\xbf")))
