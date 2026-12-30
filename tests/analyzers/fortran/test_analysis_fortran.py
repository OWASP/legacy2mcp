from __future__ import annotations

from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers.fortran import analyzer as fortran
from legacy2mcp.analysis.model import SideEffect
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.risk import rules
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile

pytestmark = pytest.mark.skipif(
    not fortran.available(), reason="tree-sitter-fortran optional dependency is not installed"
)

FIXTURES = Path(__file__).parents[2] / "fixtures" / "analyze"


def analyze(tmp_path: Path, rel: str, text: str):
    source = SourceFile(path=tmp_path / Path(rel).name, rel=rel, language="fortran")
    return fortran.FortranAnalyzer().analyze(source, text)


def effects(result):
    return [
        (effect.kind, effect.op, effect.call, effect.detail, effect.verb, effect.line)
        for function in result.module.functions
        for effect in function.side_effects
    ]


def test_fortran_extensions_are_walked():
    assert LANGUAGE_BY_EXT[".f"] == LANGUAGE_BY_EXT[".f90"] == LANGUAGE_BY_EXT[".for"] == "fortran"


def test_availability_is_boolean():
    assert isinstance(fortran.available(), bool)


def test_program_and_public_module_procedures_are_batch_entry_points(tmp_path: Path):
    result = analyze(
        tmp_path,
        "src/billing.f90",
        """module billing
  implicit none
  private
  public :: run_batch, quote
contains
  subroutine run_batch(id)
    integer, intent(in) :: id
    call write_reserve(id)
  end subroutine run_batch

  function quote(amount) result(total)
    integer, intent(in) :: amount
    real :: total
    total = amount * 1.1
  end function quote

  subroutine write_reserve(id)
    integer, intent(in) :: id
  end subroutine write_reserve
end module billing

program nightly
  use billing
  call run_batch(42)
end program nightly
""",
    )
    assert result.module.name == "billing"
    assert result.module.exports == {
        "run_batch": "billing.run_batch",
        "quote": "billing.quote",
    }
    assert {function.qualname for function in result.module.functions} == {
        "billing.run_batch",
        "billing.quote",
        "billing.write_reserve",
        "nightly",
    }
    assert [(entry.kind, entry.framework, entry.handler, entry.name) for entry in result.entry_points] == [
        ("cli_command", "fortran", "src/billing.f90::billing.run_batch", "billing.run_batch"),
        ("cli_command", "fortran", "src/billing.f90::billing.quote", "billing.quote"),
        ("cli_command", "fortran", "src/billing.f90::nightly", "nightly"),
    ]
    run_batch = next(f for f in result.module.functions if f.qualname == "billing.run_batch")
    assert [(p.name, p.type, p.required) for p in run_batch.params] == [("id", "integer", True)]
    assert run_batch.calls == ["write_reserve"]
    assert run_batch.call_sites == {"write_reserve": 8}
    assert "fortran" in result.frameworks


def test_default_public_module_and_private_override(tmp_path: Path):
    result = analyze(
        tmp_path,
        "api.f90",
        """module api
  public
  private :: hidden
contains
  subroutine visible()
  end subroutine visible

  subroutine hidden()
  end subroutine hidden
end module api
""",
    )
    assert [entry.handler for entry in result.entry_points] == ["api.f90::api.visible"]


def test_optional_parameters_and_interface_prototypes(tmp_path: Path):
    result = analyze(
        tmp_path,
        "pricing.f90",
        """module pricing
  interface
    subroutine external_rate(code, rate)
      integer, intent(in) :: code
      real, intent(out) :: rate
    end subroutine external_rate
  end interface
contains
  subroutine price(code, rate, discount)
    integer, intent(in) :: code
    real, intent(out) :: rate
    real, optional :: discount
    call external_rate(code, rate)
  end subroutine price
end module pricing
""",
    )
    functions = {function.qualname: function for function in result.module.functions}
    assert "pricing.price" in functions
    assert "external_rate" in functions
    price = functions["pricing.price"]
    assert [(p.name, p.type, p.required) for p in price.params] == [
        ("code", "integer", True),
        ("rate", "real", True),
        ("discount", "real", False),
    ]
    assert price.calls == ["external_rate"]
    assert [(p.name, p.type, p.required) for p in functions["external_rate"].params] == [
        ("code", "integer", True),
        ("rate", "real", True),
    ]


def test_open_read_write_units_and_stdout_ignoring(tmp_path: Path):
    result = analyze(
        tmp_path,
        "io_job.f90",
        """program io_job
  integer :: unit, out_unit
  real :: value
  unit = 10
  open(unit=unit, file='data/input.dat', status='old', action='read')
  read(unit, *) value
  open(newunit=out_unit, file='out/result.dat', status='replace', action='write')
  write(out_unit, '(F8.2)') value
  close(out_unit)
  open(unit=12, file='out/append.log', position='append')
  write(12, '(A)') 'done'
  open(unit=13, file='out/scratch.dat', status='new')
  print *, 'finished'
  write(*, *) 'log'
  write(6, *) 'log'
  write(output_unit, *) 'log'
  write(error_unit, *) 'stderr'
  read(*, *) value
  read(5, *) value
end program io_job
""",
    )
    assert effects(result) == [
        ("file", "read", "open", "data/input.dat", "open", 5),
        ("file", "read", "read", "data/input.dat", "read", 6),
        ("file", "write", "open", "out/result.dat", "open", 7),
        ("file", "write", "write", "out/result.dat", "write", 8),
        ("file", "write", "open", "out/append.log", "open", 10),
        ("file", "write", "write", "out/append.log", "write", 11),
        ("file", "write", "open", "out/scratch.dat", "open", 12),
    ]


def test_close_with_delete_is_a_file_write(tmp_path: Path):
    result = analyze(
        tmp_path,
        "cleanup.f90",
        """program cleanup
  open(unit=11, file='tmp/work.dat', status='old')
  close(11, status='delete')
end program cleanup
""",
    )
    assert effects(result) == [
        ("file", "read", "open", "tmp/work.dat", "open", 2),
        ("file", "write", "close", "tmp/work.dat", "delete", 3),
    ]


def test_shell_commands_use_process_email_and_http_out(tmp_path: Path):
    result = analyze(
        tmp_path,
        "shell_job.f90",
        """program shell_job
  character(len=80) :: command
  call system('gzip -f out.dat')
  call execute_command_line('sendmail -t < report.txt')
  call system('mail -s report ops@example.test < report.txt')
  call execute_command_line('curl -X POST https://api.example.test/orders')
  call system('wget https://api.example.test/status')
  call execute_command_line(command)
  call system('curl -d a=b https://api.example.test/orders')
  call system('curl -G https://api.example.test/search')
end program shell_job
""",
    )
    assert effects(result) == [
        ("process", "write", "system", "gzip -f out.dat", "execute", 3),
        ("email", "write", "execute_command_line", "sendmail -t < report.txt", "send", 4),
        ("email", "write", "system", "mail -s report ops@example.test < report.txt", "send", 5),
        (
            "http_out",
            "write",
            "execute_command_line",
            "https://api.example.test/orders",
            "POST",
            6,
        ),
        (
            "http_out",
            "read",
            "system",
            "https://api.example.test/status",
            "GET",
            7,
        ),
        ("process", "write", "execute_command_line", "command", "dynamic", 8),
        (
            "http_out",
            "write",
            "system",
            "https://api.example.test/orders",
            "POST",
            9,
        ),
        (
            "http_out",
            "read",
            "system",
            "https://api.example.test/search",
            "GET",
            10,
        ),
    ]
    functions = result.module.functions
    assert len(functions) == 1
    assert sorted(functions[0].calls) == ["execute_command_line", "system"]


def test_embedded_sql_blocks_attach_to_the_containing_procedure(tmp_path: Path):
    result = analyze(
        tmp_path,
        "ledger.f90",
        """module ledger
contains
  subroutine load()
    EXEC SQL SELECT premium FROM policies WHERE policy_id = 1 END-EXEC
  end subroutine load

  subroutine purge()
    ! EXEC SQL DELETE FROM commented_out END-EXEC
    print *, 'EXEC SQL DELETE FROM quoted_text END-EXEC'
    EXEC SQL
      DELETE FROM reserves
      WHERE policy_id = 42
    END-EXEC
  end subroutine purge

  subroutine dynamic_sql()
    EXEC SQL EXECUTE IMMEDIATE 'DELETE FROM reserves' END-EXEC
  end subroutine dynamic_sql

  subroutine opens_shell()
    EXEC SQL EXEC xp_cmdshell 'dir' END-EXEC
  end subroutine opens_shell
end module ledger
""",
    )
    functions = {function.qualname: function for function in result.module.functions}
    assert [
        (effect.kind, effect.op, effect.detail, effect.verb, effect.line)
        for effect in functions["ledger.load"].side_effects
    ] == [("db", "read", "policies", "SELECT", 4)]
    assert [
        (effect.kind, effect.op, effect.call, effect.detail, effect.verb, effect.line)
        for effect in functions["ledger.purge"].side_effects
    ] == [("db", "write", "EXEC SQL", "reserves", "DELETE", 10)]
    assert [
        (effect.kind, effect.op, effect.verb) for effect in functions["ledger.dynamic_sql"].side_effects
    ] == [("db", "unknown", "EXEC SQL")]
    assert [
        (effect.kind, effect.op, effect.verb) for effect in functions["ledger.opens_shell"].side_effects
    ] == [("process", "write", "xp_cmdshell")]


def test_fixed_form_comments_and_source_are_best_effort(tmp_path: Path):
    result = analyze(
        tmp_path,
        "legacy.f",
        """C     Fixed form comment with EXEC SQL DELETE FROM not_real END-EXEC
      PROGRAM OLDJOB
      INTEGER U
      U = 10
      OPEN(UNIT=U, FILE='IN.DAT', STATUS='OLD')
      READ(U, *) X
      CALL SYSTEM('sendmail -t < report.txt')
      END
""",
    )
    assert result.module.parse_error is None
    assert [(entry.kind, entry.handler) for entry in result.entry_points] == [
        ("cli_command", "legacy.f::OLDJOB")
    ]
    assert effects(result) == [
        ("file", "read", "open", "IN.DAT", "open", 5),
        ("file", "read", "read", "IN.DAT", "read", 6),
        ("email", "write", "SYSTEM", "sendmail -t < report.txt", "send", 7),
    ]


def test_parse_error_is_reported_without_stopping_analysis(tmp_path: Path):
    (tmp_path / "broken.f90").write_text(
        "program broken\n  call do_thing(\nend program broken\n", encoding="utf-8"
    )
    (tmp_path / "valid.f90").write_text(
        "program valid\n  print *, 'ok'\nend program valid\n", encoding="utf-8"
    )
    analysis = run_analysis(tmp_path)
    modules = {module.path: module for module in analysis.modules}
    assert modules["broken.f90"].parse_error
    assert modules["valid.f90"].parse_error is None
    assert [entry.handler for entry in analysis.entry_points] == ["valid.f90::valid"]


def test_cross_file_use_only_rename_wildcard_and_private_helpers(tmp_path: Path):
    (tmp_path / "billing.f90").write_text(
        """module Billing_Core
  implicit none
  private
  public :: Run_Archive, Purge
contains
  subroutine Run_Archive()
    call archive_inner()
  end subroutine Run_Archive

  subroutine archive_inner()
    call system('echo archived')
  end subroutine archive_inner

  subroutine Purge()
    call delete_inner()
  end subroutine Purge

  subroutine delete_inner()
    EXEC SQL DELETE FROM reserves WHERE policy_id = 1 END-EXEC
  end subroutine delete_inner
end module Billing_Core
""",
        encoding="utf-8",
    )
    (tmp_path / "plain.f90").write_text(
        """module plainlib
contains
  subroutine read_policy(policy_id)
    integer, intent(in) :: policy_id
    open(unit=10, file='data/policies.dat', status='old')
    read(10, *) policy_id
    close(10)
  end subroutine read_policy
end module plainlib
""",
        encoding="utf-8",
    )
    (tmp_path / "nightly.f90").write_text(
        """program nightly
  use Billing_Core, only: Archive => Run_Archive, Purge
  use plainlib
  call Archive()
  call Purge()
  call read_policy(7)
end program nightly
""",
        encoding="utf-8",
    )
    analysis = run_analysis(tmp_path)
    edges = {(edge.source, edge.target) for edge in analysis.graph.call_edges}
    assert ("nightly.f90::nightly", "billing.f90::Billing_Core.Run_Archive") in edges
    assert ("nightly.f90::nightly", "billing.f90::Billing_Core.Purge") in edges
    assert ("nightly.f90::nightly", "plain.f90::plainlib.read_policy") in edges
    assert ("billing.f90::Billing_Core.Run_Archive", "billing.f90::Billing_Core.archive_inner") in edges
    assert ("billing.f90::Billing_Core.Purge", "billing.f90::Billing_Core.delete_inner") in edges

    purge = next(flow for flow in analysis.flows if flow.entry_name == "Billing_Core.Purge")
    assert purge.risk == "high_risk"
    assert any(reason.where == "billing.f90:19" for reason in purge.reasons)
    assert any(
        step.kind == "effect" and step.function == "billing.f90::Billing_Core.delete_inner"
        for step in purge.steps
    )
    nightly = next(flow for flow in analysis.flows if flow.entry_name == "nightly")
    assert nightly.risk == "high_risk"
    assert any(
        step.kind == "call" and step.function == "billing.f90::Billing_Core.delete_inner"
        for step in nightly.steps
    )


@pytest.mark.parametrize("op", ["read", "write", "unknown"])
def test_process_effects_are_always_writes_and_never_read_only(op):
    literal = rules.classify_effect(
        SideEffect(kind="process", op=op, call="system", line=1, detail="echo hi", verb="execute")
    )
    assert literal == (rules.LOW, "runs a program outside the analyzed code; verify its effects")
    dynamic = rules.classify_effect(
        SideEffect(kind="process", op=op, call="system", line=1, detail="cmd", verb="dynamic")
    )
    assert dynamic == (rules.HIGH, "runs a program outside the analyzed code; verify its effects")
    dangerous = rules.classify_effect(
        SideEffect(
            kind="process", op=op, call="EXEC SQL", line=1, detail="EXEC xp_cmdshell 'dir'", verb="xp_cmdshell"
        )
    )
    assert dangerous == (rules.HIGH, "runs a program outside the analyzed code; verify its effects")


def test_fixture_traces_high_risk_flow_through_helpers_and_every_reason_has_a_line():
    analysis = run_analysis(FIXTURES / "fortran_batch")
    flows = {flow.entry_name: flow for flow in analysis.flows}
    assert flows["billing.read_policy"].risk == "read_only"
    assert flows["billing.write_reserve"].risk == "low_risk_write"
    void_policy = flows["billing.void_policy"]
    assert void_policy.risk == "high_risk"
    assert any(
        step.kind == "call" and step.function.endswith("billing.delete_reserve")
        for step in void_policy.steps
    )
    assert any(
        step.kind == "effect"
        and step.function.endswith("billing.delete_reserve")
        and step.op == "write"
        and step.risk == "high_risk"
        for step in void_policy.steps
    )
    assert all("::" not in flow.entry_name for flow in analysis.flows)
    reasons = [reason for flow in analysis.flows for reason in flow.reasons if reason.where]
    assert reasons
    for reason in reasons:
        path, _, raw_line = reason.where.rpartition(":")
        source = FIXTURES / "fortran_batch" / path
        assert source.exists(), reason.where
        lines = source.read_text(encoding="utf-8").splitlines()
        assert 1 <= int(raw_line) <= len(lines), reason.where
        assert lines[int(raw_line) - 1].strip(), reason.where
    assert analysis.tools == []
