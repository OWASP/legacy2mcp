"""`legacy2mcp generate --scaffold python`: a FastAPI wrapper around plain functions.

The golden file is the wrapper for every candidate in the `python_calculator`
fixture. After an intentional change to the generated code, regenerate it with:
    UPDATE_GOLDEN=1 pytest tests/test_generate_scaffold.py
and review the diff like any other code change.
"""

from __future__ import annotations

import ast
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from legacy2mcp import cli
from legacy2mcp.analysis.generate import GenerateError
from legacy2mcp.analysis.generate.scaffold import WRAPPER_FILE, build_scaffold, candidate_functions
from legacy2mcp.analysis.pipeline import run_analysis

FIXTURE = Path(__file__).parent / "fixtures" / "analyze" / "python_calculator"
GOLDEN = Path(__file__).parent / "golden" / "scaffold" / "python_calculator.py"


@pytest.fixture(scope="module")
def analysis():
    return run_analysis(FIXTURE)


@pytest.fixture(scope="module")
def full(analysis):
    return build_scaffold(analysis, candidate_functions(analysis))


def _write_project(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_wrapper_matches_golden(full):
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(full.text, encoding="utf-8")
    assert GOLDEN.exists(), f"missing golden file; run with UPDATE_GOLDEN=1 to create {GOLDEN}"
    assert full.text == GOLDEN.read_text(encoding="utf-8")


def test_wrapper_compiles(full):
    compile(full.text, WRAPPER_FILE, "exec")


def test_wrapper_passes_ruff(full, tmp_path):
    if subprocess.run([sys.executable, "-m", "ruff", "--version"], capture_output=True).returncode != 0:
        pytest.skip("ruff is not installed")
    # Checked where a user would keep it: the repo root, beside the packages it imports.
    project = tmp_path / "project"
    shutil.copytree(FIXTURE, project)
    (project / WRAPPER_FILE).write_text(full.text, encoding="utf-8")
    check = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--isolated", "--select", "E4,E7,E9,F,I",
         "--target-version", "py39", WRAPPER_FILE],
        cwd=project, capture_output=True, text=True,
    )
    assert check.returncode == 0, check.stdout + check.stderr


def test_get_only_for_provably_pure_functions(full):
    routes = {r.function_id: r for r in full.routes}
    methods = {fid.split("::")[1]: r.method for fid, r in routes.items()}
    assert methods == {
        "Calculator.add": "GET",
        "Calculator.divide": "GET",
        "Calculator.round_to": "GET",  # calls round(), a known-pure builtin
        "describe": "GET",
        "exchange_rate": "GET",
        "total": "GET",  # calls sum()
        "normalise_code": "POST",  # code.strip() can't be resolved
        "save_price": "POST",  # a db write of its own
        "apply_discount": "POST",  # calls save_price
    }
    assert "could not be resolved" in routes["pricing/calc.py::normalise_code"].why_post
    assert "save_price has a db side effect" in routes["pricing/store.py::apply_discount"].why_post


def test_route_names_calls_and_params(full):
    routes = {r.function_id: r for r in full.routes}
    add = routes["pricing/calc.py::Calculator.add"]
    assert (add.path, add.operation_id, add.call) == (
        "/pricing.calc/Calculator.add", "pricing_calc__Calculator_add", "instance")
    assert routes["pricing/calc.py::Calculator.round_to"].call == "class"  # staticmethod
    assert routes["pricing/calc.py::exchange_rate"].is_async
    assert [(p.name, p.type, p.required) for p in routes["pricing/calc.py::total"].params] == [
        ("prices", "list[float]", True)]
    item = routes["pricing/calc.py::describe"].params[0]
    assert (item.type, item.needs_review) == ("str", True)
    assert full.todos == [
        "pricing/calc.py::describe: parameter 'item' has no type the wrapper understands, so it is sent as a string"]
    assert "# TODO(legacy2mcp): check the type of item" in full.text


def test_skips_say_why(full):
    skipped = "\n".join(full.skipped)
    # A read-only function with a dict param is skipped, not made a POST.
    assert "pricing/calc.py::merge: parameter 'base' is a dict" in skipped
    assert "pricing/store.py::PriceBook.lookup: 'PriceBook' needs arguments to be created" in skipped
    assert {r.function_id for r in full.routes}.isdisjoint({"pricing/calc.py::merge", "pricing/store.py::PriceBook.lookup"})


def test_header_warns_and_gives_the_commands(full):
    header = ast.get_docstring(ast.parse(full.text))
    assert "NO AUTHENTICATION" in header and "127.0.0.1" in header
    assert "uvicorn legacy2mcp_wrapper:app --app-dir . --host 127.0.0.1 --port 8000" in header
    assert "legacy2mcp init http://127.0.0.1:8000" in header
    assert str(FIXTURE) not in full.text  # no absolute path to the analyzed repo


def test_unknown_ids_and_nothing_left_to_wrap(analysis):
    result = build_scaffold(analysis, ["pricing/calc.py::Calculator.add", "nope.py::f"])
    assert [r.function_id for r in result.routes] == ["pricing/calc.py::Calculator.add"]
    assert result.skipped == [
        "nope.py::f: no such function in this analysis (ids look like `path/to/file.py::Class.method`)"]
    with pytest.raises(GenerateError, match="none of the picked functions can be wrapped"):
        build_scaffold(analysis, ["pricing/calc.py::merge"])
    with pytest.raises(GenerateError, match="not supported yet"):
        build_scaffold(analysis, ["pricing/calc.py::Calculator.add"], "java")


def test_side_effects_found_through_a_chain_and_cycles_are_safe(tmp_path):
    project = _write_project(tmp_path / "chain", {
        "lib/__init__.py": "",
        "lib/ops.py": (
            "import subprocess\n\n\n"
            "def even(n: int) -> bool:\n    return True if n == 0 else odd(n - 1)\n\n\n"
            "def odd(n: int) -> bool:\n    return False if n == 0 else even(n - 1)\n\n\n"
            "def outer(n: int) -> int:\n    return middle(n)\n\n\n"
            "def middle(n: int) -> int:\n    return inner(n)\n\n\n"
            "def inner(n: int) -> int:\n    subprocess.run(['true'])\n    return n\n"
        ),
    })
    result = build_scaffold(run_analysis(project), ["lib/ops.py::even", "lib/ops.py::outer"])
    methods = {r.qualname: (r.method, r.why_post) for r in result.routes}
    assert methods["even"] == ("GET", "")  # mutual recursion, but nothing impure
    assert methods["outer"][0] == "POST" and methods["outer"][1].startswith("inner ")


CYCLE_WITH_A_SIDE_EFFECT = (
    "import os\n\n\n"
    "def walk(n: int) -> int:\n"
    "    if n <= 0:\n        return 0\n"
    "    helper(n - 1)\n    wipe()\n    return n\n\n\n"
    "def helper(n: int) -> int:\n    return walk(n)\n\n\n"
    "def wipe() -> None:\n    os.remove('/tmp/important')\n"
)


@pytest.mark.parametrize("order", [["walk", "helper"], ["helper", "walk"]])
def test_a_side_effect_behind_a_cycle_makes_every_function_in_it_a_post(tmp_path, order):
    # helper -> walk -> helper is a cycle, and walk -> wipe reaches os.remove. A
    # result worked out with the cycle cut must not be cached as pure, so both are
    # POST whichever order --functions names them in.
    project = _write_project(tmp_path / "cycle", {"pkg/__init__.py": "", "pkg/m.py": CYCLE_WITH_A_SIDE_EFFECT})
    result = build_scaffold(run_analysis(project), [f"pkg/m.py::{name}" for name in order])
    assert {r.qualname: r.method for r in result.routes} == {"walk": "POST", "helper": "POST"}
    assert all("os.remove" in r.why_post for r in result.routes)


def test_a_pure_recursive_function_stays_get(tmp_path):
    project = _write_project(tmp_path / "factorial", {
        "pkg/__init__.py": "",
        "pkg/m.py": "def factorial(n: int) -> int:\n    return 1 if n <= 1 else n * factorial(n - 1)\n",
    })
    result = build_scaffold(run_analysis(project), ["pkg/m.py::factorial"])
    assert [(r.qualname, r.method) for r in result.routes] == [("factorial", "GET")]


def test_route_and_operation_id_collisions_are_refused(tmp_path):
    project = _write_project(tmp_path / "clash", {
        "a_b/__init__.py": "", "a_b/c.py": "def f(x: int) -> int:\n    return x\n",
        "a/__init__.py": "", "a/b_c.py": "def f(x: int) -> int:\n    return x\n",
    })
    with pytest.raises(GenerateError, match=r"a/b_c.py::f and a_b/c.py::f would both get the operation id"):
        build_scaffold(run_analysis(project), ["a/b_c.py::f", "a_b/c.py::f"])


def test_names_and_text_cannot_inject_code(tmp_path):
    project = _write_project(tmp_path / "evil", {
        "pkg/__init__.py": "",
        "pkg/mod.py": (
            "def f(x: int) -> int:\n"
            '    """Ends \\"\\"\\" here\'; import os  # \\\\"""\n'
            "    return x\n"
        ),
    })
    analysis = run_analysis(project)
    # The project name comes from a folder name. Set it here rather than naming a
    # folder with quotes, which Windows doesn't allow.
    analysis.project = 'evil"""name\\'
    func = next(f for m in analysis.modules for f in m.functions if f.qualname == "f")
    assert '"""' in func.docstring
    result = build_scaffold(analysis, ["pkg/mod.py::f"])
    tree = ast.parse(result.text)  # still valid Python: nothing closed the docstring early
    assert ast.get_docstring(tree).splitlines()[0].endswith("of evil___name_, generated by")
    summaries = [n.value.value for n in ast.walk(tree) if isinstance(n, ast.keyword) and n.arg == "summary"]
    assert summaries == [func.docstring]  # written as a literal, so it stays text
    assert not [n for n in tree.body if isinstance(n, ast.Import) and n.names[0].name == "os"]

    # A name that isn't a plain identifier (as a crafted analysis.json could hold) is refused.
    func.qualname = "f(); import os; g"
    with pytest.raises(GenerateError, match="not a plain Python identifier"):
        build_scaffold(analysis, ["pkg/mod.py::f(); import os; g"])


def test_module_that_cannot_be_imported_is_skipped(tmp_path):
    project = _write_project(tmp_path / "dash", {
        "my-lib/calc.py": "def f(x: int) -> int:\n    return x\n",
        "ok.py": "def g(x: int) -> int:\n    return x\n",
    })
    result = build_scaffold(run_analysis(project), ["my-lib/calc.py::f", "ok.py::g"])
    assert [r.qualname for r in result.routes] == ["g"]
    assert "can't be imported as written" in result.skipped[0]


def test_generated_wrapper_is_never_wrapped_again(analysis, full, tmp_path):
    project = tmp_path / "again"
    shutil.copytree(FIXTURE, project)
    (project / WRAPPER_FILE).write_text(full.text, encoding="utf-8")
    again = run_analysis(project)
    assert not [c for c in candidate_functions(again) if c.startswith(WRAPPER_FILE)]
    result = build_scaffold(again, ["pricing/calc.py::total", f"{WRAPPER_FILE}::pricing_calc__total"])
    assert result.skipped == [f"{WRAPPER_FILE}::pricing_calc__total: it is in {WRAPPER_FILE}, a wrapper legacy2mcp generated"]


def test_wrapper_serves_the_functions(full, tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    project = tmp_path / "served"
    shutil.copytree(FIXTURE, project)
    (project / WRAPPER_FILE).write_text(full.text, encoding="utf-8")
    monkeypatch.syspath_prepend(str(project))
    for name in [n for n in sys.modules if n == "pricing" or n.startswith("pricing.")] + ["legacy2mcp_wrapper"]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    wrapper = importlib.import_module("legacy2mcp_wrapper")
    client = TestClient(wrapper.app, raise_server_exceptions=False)

    assert client.get("/pricing.calc/Calculator.add", params={"a": 2, "b": 3}).json() == 5
    assert client.get("/pricing.calc/Calculator.round_to", params={"value": 3.14159}).json() == 3.14
    assert client.get("/pricing.calc/Calculator.round_to", params={"value": 3.14159, "places": 3}).json() == 3.142
    assert client.get("/pricing.calc/total", params=[("prices", 1.5), ("prices", 2.25)]).json() == 3.75
    assert client.get("/pricing.calc/exchange_rate", params={"currency": "EUR"}).json() == 0.92
    assert client.post("/pricing.calc/normalise_code", json={"code": " eur "}).json() == "EUR"
    assert client.get("/pricing.calc/Calculator.add", params={"a": "x", "b": 3}).status_code == 422

    failed = client.get("/pricing.calc/Calculator.divide", params={"a": 1, "b": 0})
    assert failed.status_code == 500
    assert failed.json() == {"detail": "The wrapped function failed."}  # no traceback, no exception text

    spec = client.get("/openapi.json").json()
    operations = {op["operationId"]: method for item in spec["paths"].values() for method, op in item.items()}
    assert operations["pricing_calc__Calculator_add"] == "get"
    assert operations["pricing_store__save_price"] == "post"
    places = next(p for p in spec["paths"]["/pricing.calc/Calculator.round_to"]["get"]["parameters"]
                  if p["name"] == "places")
    assert places["schema"]["type"] == "integer" and not places["required"]  # a plain type `init` can read


def _run_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["legacy2mcp", *argv])
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code or 0
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_lists_writes_and_refuses_to_overwrite(tmp_path, monkeypatch, capsys):
    analysis_dir = tmp_path / "analysis"
    assert _run_cli(monkeypatch, capsys, "analyze", str(FIXTURE), "--no-ai", "--out", str(analysis_dir))[0] == 0
    out_dir = tmp_path / "wrapper"

    code, out, _ = _run_cli(monkeypatch, capsys, "generate", str(analysis_dir), "--scaffold", "python")
    assert code == 0 and "pricing/calc.py::Calculator.add" in out and not out_dir.exists()

    picked = "pricing/calc.py::Calculator.add,pricing/store.py::save_price,pricing/calc.py::merge"
    code, out, err = _run_cli(monkeypatch, capsys, "generate", str(analysis_dir), "--scaffold", "python",
                              "--functions", picked, "--out", str(out_dir))
    assert code == 0
    assert "2 route(s) (1 GET, 1 POST)" in out and "uvicorn legacy2mcp_wrapper:app --app-dir ." in out
    assert "note: skipped pricing/calc.py::merge" in err
    assert (out_dir / WRAPPER_FILE).is_file()

    code, _, err = _run_cli(monkeypatch, capsys, "generate", str(analysis_dir), "--scaffold", "python",
                            "--functions", picked, "--out", str(out_dir))
    assert code == 1 and "pass --force to overwrite it" in err
    code, _, _ = _run_cli(monkeypatch, capsys, "generate", str(analysis_dir), "--scaffold", "python",
                          "--functions", picked, "--out", str(out_dir), "--force")
    assert code == 0


def test_cli_rejects_flags_that_do_not_fit(tmp_path, monkeypatch, capsys):
    analysis_dir = tmp_path / "analysis"
    _run_cli(monkeypatch, capsys, "analyze", str(FIXTURE), "--no-ai", "--out", str(analysis_dir))
    code, _, err = _run_cli(monkeypatch, capsys, "generate", str(analysis_dir), "--scaffold", "python",
                            "--functions", "pricing/calc.py::total", "--allow-writes")
    assert code == 1 and "--allow-writes can't be used with --scaffold" in err
    code, _, err = _run_cli(monkeypatch, capsys, "generate", str(analysis_dir), "--functions", "x")
    assert code == 1 and "only apply with --scaffold" in err
    code, _, err = _run_cli(monkeypatch, capsys, "generate", str(analysis_dir), "--scaffold", "python",
                            "--functions", "pricing/calc.py::total", "--out", str(tmp_path / "w.py"))
    assert code == 1 and "--out is a folder for --scaffold" in err
