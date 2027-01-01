"""A backslash at the end of a line, in a string of JavaScript and of Perl."""
import pytest

from legacy2mcp.analysis.analyzers.javascript import analyzer as javascript
from legacy2mcp.analysis.analyzers.perl import analyzer as perl
from legacy2mcp.analysis.pipeline import run_analysis

JS = 'const app = require("express")();\napp.get("/n", (q, r) => {{ db.query({0}); r.json(1); }});\n'
PERL = 'use Mojolicious::Lite;\nget "/n" => sub {{ my $c = shift; $dbh->do({0}); $c->render(text => 1); }};\napp->start;\n'


def risk(tmp_path, name, text):
    (tmp_path / name).write_bytes(text.encode("utf-8"))
    [flow] = run_analysis(tmp_path).flows
    return flow.risk


@pytest.mark.skipif(not javascript.available(), reason="tree-sitter-javascript is not installed")
@pytest.mark.parametrize("end", ["\n", "\r\n"])
@pytest.mark.parametrize("quote", ['"', "`"])
def test_javascript_goes_on_with_the_string(tmp_path, quote, end):
    def of(sql):
        return risk(tmp_path, "a.js", JS.format(quote + sql.replace("\n", end) + quote))

    assert of("SELECT 1; \\\nDELETE FROM orders") == "high_risk"
    assert of("SELECT 1; -- old \\\nDELETE FROM orders") == "read_only"  # it is one line
    assert of("SELECT * \\\nFROM orders") == "read_only"


@pytest.mark.skipif(not perl.available(), reason="tree-sitter-perl is not installed")
def test_perl_keeps_the_line_break(tmp_path):
    assert risk(tmp_path, "a.pl", PERL.format('"SELECT 1; \\\nDELETE FROM orders"')) == "high_risk"
    assert risk(tmp_path, "a.pl", PERL.format('"SELECT 1; -- old \\\nDELETE FROM orders"')) == "high_risk"
    assert risk(tmp_path, "a.pl", PERL.format('"SELECT * \\\nFROM orders"')) == "read_only"
