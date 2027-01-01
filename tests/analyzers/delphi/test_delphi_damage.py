"""Damaged, cut and very large files: no crash, no long wait, and a write never turns into a read."""

from __future__ import annotations

import random
import shutil
import time
from pathlib import Path

import pytest

from legacy2mcp.analysis.pipeline import run_analysis

from .support import click, flow, reasons, risk

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "analyze" / "delphi_orders"
QUERY = "    Q: TIBQuery;"
MANY = 24_000


def _risks(folder):
    return {f.entry_name: f.risk for f in run_analysis(folder).flows}


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURE.iterdir()))
def test_a_file_that_is_cut_never_makes_a_write_a_read(tmp_path, name):
    folder = tmp_path / "x"
    shutil.copytree(FIXTURE, folder)
    whole = _risks(folder)
    raw = (FIXTURE / name).read_bytes()
    for at in random.Random(name).sample(range(len(raw)), 60):
        (folder / name).write_bytes(raw[:at])
        now = _risks(folder)
        assert not [e for e, r in whole.items() if r != "read_only" and now.get(e) == "read_only"], at


def test_damage_does_not_crash(tmp_path):
    folder = tmp_path / "x"
    shutil.copytree(FIXTURE, folder)
    pick = random.Random(71)
    pieces = [b"'", b"{", b"(*", b"*)", b"}", b"end", b"begin", b"<", b">", b"(", b")", b";", b"\x00", b"\xff", b"\r", b"{$IFDEF X}", b"{$ENDIF}", b"class", b"with ", b"inherited "]
    files = sorted(folder.iterdir())
    originals = {path: path.read_bytes() for path in files}
    for _ in range(150):
        path = pick.choice(files)
        raw = originals[path]
        at = pick.randrange(len(raw))
        path.write_bytes(raw[:at] + pick.choice(pieces) + raw[at + pick.randrange(12):])
        run_analysis(folder)
        path.write_bytes(raw)


@pytest.mark.parametrize("body", ["(* open", "{ open", "S := 'open", "if A then begin", "asm", "Q.Open; try", "repeat"])
def test_a_handler_that_ends_too_early_is_never_read_only(tmp_path, body):
    analysis = click(tmp_path, "@@", fields=QUERY)
    path = tmp_path / "MainUnit.pas"
    path.write_text(path.read_text(encoding="utf-8").partition("@@")[0] + body, encoding="utf-8")
    analysis = run_analysis(tmp_path)
    assert risk(analysis) == "low_risk_write"
    assert any(r in reasons(analysis) for r in (f"contains code that {why}; its effects are unverified" for why in ("could not be parsed", "ends too early")))


LARGE = {
    "names": "a" + " . a" * MANY + ";", "sums": "S := 'a'" + " + 'a'" * MANY + ";", "lines": "Q.SQL.Add('x');\n" * MANY, "calls": "Go(Self);\n" * MANY,
    "open brackets": "(" * MANY, "open indexes": "a" + "[" * MANY, "blocks": "begin " * MANY, "conditions": "if A then " * MANY, "withs": "with Q do " * MANY,
    "comments": "(* " * MANY, "quotes": "'" * (MANY + 1), "directives": "{$IFDEF A} " * MANY, "arguments": "Go(" + "a," * MANY + "a);",
    "types": "a" + "<a" * MANY, "empty lines": "\n" * MANY * 4,
    "branches": "if A then Q.SQL.Text := 'delete from a' else Q.SQL.Text := S;\n" * (MANY // 6), "sql": "Q.SQL.Text := 'select * from " + "a . " * MANY + "'; Q.Open;",
    "sql comments": "Q.SQL.Text := '" + "/* " * MANY + "'; Q.Open;", "sql preambles": "Q.SQL.Text := '" + "use a " * MANY + "'; Q.Open;",
}


@pytest.mark.parametrize("name", LARGE)
def test_time_grows_with_the_size_only(tmp_path, name):
    started = time.monotonic()
    click(tmp_path, LARGE[name], "S: string;", fields=QUERY)
    assert time.monotonic() - started < 15  # about a second here; minutes when it grows with the square


def test_a_long_chain_of_routines_is_followed_or_not_read_only(tmp_path):
    routines = "".join(f"procedure P{n}; begin P{n + 1}; end;\n" for n in range(60)) + "procedure P60; begin DeleteFile('x'); end;\n"
    declared = "".join(f"procedure P{n}; forward;\n" for n in range(1, 61))
    analysis = click(tmp_path, "  P0;", helpers=declared + routines)
    assert risk(analysis) == "low_risk_write" and "truncated" in str([r.text for r in flow(analysis).reasons])
