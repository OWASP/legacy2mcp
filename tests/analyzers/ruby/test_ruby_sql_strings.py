"""SQL in a Ruby string is read as Ruby reads it: escapes, `"a" "b"` and heredocs."""
import time

import pytest

from legacy2mcp.analysis.analyzers.ruby import analyzer as ruby
from legacy2mcp.analysis.pipeline import run_analysis

pytestmark = pytest.mark.skipif(
    not ruby.available(), reason="tree-sitter-ruby optional dependency is not installed"
)


def run(tmp_path, body):
    (tmp_path / "app.rb").write_text(f'require "sinatra"\nget "/n" do\n{body}\nend\n', encoding="utf-8")
    return run_analysis(tmp_path)


def sql(tmp_path, body):
    """(risk, [(verb, table)]) of a route with this body; C is the connection."""
    analysis = run(tmp_path, body.replace("C.", "ActiveRecord::Base.connection."))
    [flow] = analysis.flows
    return flow.risk, [(e.verb, e.detail) for m in analysis.modules for f in m.functions for e in f.side_effects]


@pytest.mark.parametrize(
    "argument, table",
    [
        (r'"SELECT 1; -- old ones\nDELETE FROM orders"', "orders"),
        (r'"-- old ones\nDELETE FROM orders"', "orders"),
        (r'"DELETE FROM orders\nWHERE id = 1"', "orders"),
        (r'"DELETE\tFROM\torders"', "orders"),
        (r'"DELETE\sFROM\sorders"', "orders"),
        (r'"DELETE FROM \"orders\""', "orders"),
        (r'"\x44ELETE FROM orders"', "orders"),
        (r'"\u0044ELETE FROM \u{6f 72}ders"', "orders"),
        (r'"\104ELETE FROM orders"', "orders"),
        (r'%Q(SELECT 1; -- x\nDELETE FROM orders)', "orders"),
        ('"SELECT 1; \\\n  DELETE FROM orders"', "orders"),
        ('"SELECT 1; " \\\n  "DELETE FROM orders"', "orders"),
        ('"DELETE " "FROM orders"', "orders"),
    ],
)
def test_a_delete_in_a_string_is_found(tmp_path, argument, table):
    assert sql(tmp_path, f"  C.execute({argument})") == ("high_risk", [("DELETE", table)])


@pytest.mark.parametrize(
    "argument",
    [r'"SELECT *\nFROM orders\nWHERE id = 1"', r'"SELECT *\nFROM orders\nFOR UPDATE"', '"SELECT * " \\\n "FROM orders"'],
)
def test_a_query_over_several_lines_is_a_read_of_its_table(tmp_path, argument):
    assert sql(tmp_path, f"  C.execute({argument})") == ("read_only", [("SELECT", "orders")])


def test_a_query_that_writes_a_file_is_not_a_read(tmp_path):
    risk, _ = sql(tmp_path, r'''  C.execute("SELECT * FROM orders\nINTO OUTFILE '/tmp/x'")''')
    assert risk != "read_only"


@pytest.mark.parametrize("start", ["<<~SQL", "<<-SQL", "<<~'SQL'", '<<~"SQL"', "<<~SQL.squish", "<<~SQL.strip.freeze"])
def test_a_heredoc_is_read(tmp_path, start):
    risk, effects = sql(tmp_path, f"  C.execute({start})\n    DELETE FROM orders\n    WHERE id = 1\n  SQL")
    assert (risk, effects) == ("high_risk", [("DELETE", "orders")])


def test_a_heredoc_that_only_reads(tmp_path):
    body = "  C.execute(\n    <<~SQL\n      SELECT *\n      FROM orders\n      WHERE id = #{id}\n    SQL\n  )"
    assert sql(tmp_path, body) == ("read_only", [("SELECT", "orders")])


def test_each_heredoc_on_a_line_gets_its_own_body(tmp_path):
    def body(call):
        return f"  {call}\n    SELECT 1\n  A\n    DELETE FROM orders\n  B"

    assert sql(tmp_path, body("log(<<~A) || C.execute(<<~B)"))[1] == [("DELETE", "orders")]
    assert sql(tmp_path, body("C.execute(<<~A) || log(<<~B)"))[0] == "read_only"


def test_a_heredoc_inside_the_body_of_another_is_never_mixed_up(tmp_path):
    body = "  C.execute(<<~A)\n    DELETE FROM #{f(<<~B)}\n      SELECT 1\n    B\n  A\n  C.execute(<<~A)\n    DROP TABLE t\n  A"
    assert sql(tmp_path, body)[0] == "high_risk"


@pytest.mark.parametrize(
    "body",
    [
        "  C.execute(<<~SQL)\n    SELECT 1",  # never closed
        "  C.execute(<<~SQL.gsub('SELECT 1', sql))\n    SELECT 1\n  SQL",
        "  C.execute(<<~SQL + more)\n    SELECT 1\n  SQL",
        "  C.execute(<<~`SQL`)\n    SELECT 1\n  SQL",  # output of a shell command
        "  C.execute(sql.squish)",
        r'  C.execute("SELECT 1; \u{zz} DELETE FROM orders")',  # not valid Ruby
        "  C.execute(sql.sub('SELECT', 'DELETE'))",
        "  C.execute(build('SELECT 1'))",
    ],
)
def test_sql_that_is_not_known_stays_unclassified(tmp_path, body):
    flows = run(tmp_path, body.replace("C.", "ActiveRecord::Base.connection.")).flows
    assert all(f.risk != "read_only" for f in flows)


@pytest.mark.parametrize("escape", [r"\u{110000}", r"\uD800", r"\xff", r"\0", r"\C-a", r"\M-a", r"\q"])
def test_odd_escapes_in_a_text_hide_nothing(tmp_path, escape):
    analysis = run(tmp_path, f'  ActiveRecord::Base.connection.execute("SELECT \'{escape}\'; DELETE FROM orders")')
    assert analysis.flows[0].risk == "high_risk"


def test_sql_passed_through_arel_is_read(tmp_path):
    assert sql(tmp_path, '  C.execute(Arel.sql("DELETE FROM orders"))') == ("high_risk", [("DELETE", "orders")])


def test_many_heredocs_stay_fast(tmp_path):
    line = "  ActiveRecord::Base.connection.execute(<<~SQL)\n    DELETE FROM orders\n  SQL\n"
    started = time.perf_counter()
    assert run(tmp_path, line * 8000).flows[0].risk == "high_risk"
    assert time.perf_counter() - started < 15


def test_many_heredocs_on_one_line_stay_fast(tmp_path):
    calls = "; ".join(["ActiveRecord::Base.connection.execute(<<~SQL)"] * 3000)
    started = time.perf_counter()
    assert run(tmp_path, calls + "\n" + "DELETE FROM orders\nSQL\n" * 3000).flows[0].risk != "read_only"
    assert time.perf_counter() - started < 15


@pytest.mark.parametrize("call", ["execute", "select_all", "find_by_sql"])
def test_a_wrapped_query_is_never_lost(tmp_path, call):
    assert sql(tmp_path, f'  C.{call}(String.new("DELETE FROM orders"))')[0] == "high_risk"
    assert sql(tmp_path, f'  C.{call}(build("DELETE FROM orders"))')[1] == [(call, "")]


@pytest.mark.parametrize("quotes", ["<<~SQL)\n    {}\n  SQL", '"{}")'])
def test_a_statement_put_into_the_text(tmp_path, quotes):
    def risk(text):
        return sql(tmp_path, "  C.execute(" + quotes.replace("{}", text))[0]

    assert risk("SELECT 1; #{'DELETE FROM orders'}") == "high_risk"
    assert risk("SELECT 1; #{more}") == "low_risk_write"
    assert risk("DELETE FROM orders; #{more}") == "high_risk"
    assert risk("SELECT * FROM orders WHERE id = #{id}") == "read_only"


def test_an_escaped_backslash_is_no_line_break(tmp_path):
    assert sql(tmp_path, r'  C.execute("SELECT 1; -- a\\nDELETE FROM orders")')[0] == "read_only"


def test_squish_makes_the_rest_a_comment(tmp_path):
    body = "  C.execute(<<~SQL{})\n    SELECT 1; -- old\n    DELETE FROM orders\n  SQL"
    assert sql(tmp_path, body.replace("{}", ".squish"))[0] == "read_only"
    assert sql(tmp_path, body.replace("{}", ".strip"))[0] == "high_risk"


def test_a_file_path_or_mode_is_read_as_before(tmp_path):
    assert sql(tmp_path, '  File.open("out", format("%" "s", "w"))')[0] == "low_risk_write"
    assert sql(tmp_path, '  File.write(format("%s" "%s", "/out", ""), data)')[1][0][1] == "/out"
