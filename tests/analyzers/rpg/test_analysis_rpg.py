"""Unit tests for the IBM i RPG / RPGLE / SQLRPGLE and CL analyzer."""

from __future__ import annotations

from pathlib import Path

from legacy2mcp.analysis.analyzers.rpg.analyzer import RpgAnalyzer
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.walk import SourceFile


def _analyze(rel: str, text: str):
    return RpgAnalyzer().analyze(SourceFile(rel=rel, path=Path(rel), language="rpg"), text)


def test_free_format_procedures_and_helper_rollup(tmp_path):
    (tmp_path / "app.rpgle").write_text(
        """**FREE
dcl-proc read_cust export;
  dcl-pi *n;
    cust_id char(8);
  end-pi;
  chain cust_id CUSTPF;
end-proc;

dcl-proc purge_cust export;
  dcl-pi *n;
    cust_id char(8);
  end-pi;
  exsr do_purge;
end-proc;

begsr do_purge;
  delete CUSTREC;
endsr;
""",
        encoding="utf-8",
    )
    analysis = run_analysis(tmp_path)
    by_name = {flow.entry_name: flow for flow in analysis.flows}
    assert by_name["read_cust"].risk == "read_only"
    assert by_name["purge_cust"].risk == "high_risk"


def test_embedded_sql_free_and_fixed_formats():
    free_res = _analyze(
        "free.sqlrpgle",
        """**FREE
exec sql
  select count(*) into :cnt
  from orders;
exec sql
  update orders set status = 'SHIPPED';
""",
    )
    effects = free_res.module.functions[0].side_effects
    assert [(e.kind, e.op) for e in effects] == [("db", "read"), ("db", "write")]

    fixed_res = _analyze(
        "fixed.sqlrpgle",
        """     C/EXEC SQL
     C+ DELETE FROM ORDERS WHERE STATUS = 'OLD'
     C/END-EXEC
""",
    )
    fixed_effects = fixed_res.module.functions[0].side_effects
    assert len(fixed_effects) == 1
    assert fixed_effects[0].kind == "db"
    assert fixed_effects[0].op == "write"


def test_cl_entry_points_and_scheduler():
    cli_only = _analyze(
        "run_batch.clle",
        """PGM PARM(&ENV)
  CALL PGM(MYLIB/ORDPROC)
ENDPGM
""",
    )
    assert [ep.kind for ep in cli_only.entry_points] == ["cli_command"]

    scheduled = _analyze(
        "sched.clle",
        """PGM
  ADDJOBSCDE JOB(NIGHTLY) CMD(CALL PGM(ORDPROC))
ENDPGM
""",
    )
    assert {ep.kind for ep in scheduled.entry_points} == {"cli_command", "scheduled_job"}


def test_exfmt_entry_point_is_not_side_effect():
    res = _analyze(
        "screen.rpgle",
        """**FREE
dcl-f MYDSPF workstn;
exfmt SCRN01;
chain key CUSTPF;
""",
    )
    assert len(res.entry_points) == 1
    assert res.entry_points[0].framework == "ibmi_dspf"
    assert all("exfmt" not in e.call.lower() for e in res.module.functions[0].side_effects)


def test_dynamic_call_is_never_read_only(tmp_path):
    (tmp_path / "dyn.clle").write_text(
        """PGM PARM(&TARGET)
  CALL PGM(&TARGET)
ENDPGM
""",
        encoding="utf-8",
    )
    (tmp_path / "dyn_rpg.rpgle").write_text(
        """**FREE
call progVar;
""",
        encoding="utf-8",
    )
    analysis = run_analysis(tmp_path)
    for flow in analysis.flows:
        assert flow.risk != "read_only"


def test_qsys2_http_and_ifs_writes():
    res = _analyze(
        "net.sqlrpgle",
        """**FREE
exec sql select qsys2.http_get('https://api.example.com/status', '') into :r from sysibm.sysdummy1;
exec sql select qsys2.http_post('https://api.example.com/hook', '{}') into :r from sysibm.sysdummy1;
fd = open('/tmp/out.txt': O_WRONLY + O_CREAT);
""",
    )
    effects = res.module.functions[0].side_effects
    assert [(e.kind, e.op) for e in effects] == [
        ("http_out", "read"),
        ("http_out", "write"),
        ("file", "write"),
    ]


def test_parse_errors_are_recorded_without_crashing():
    bad_fixed = _analyze(
        "bad_fixed.rpg",
        "     C                   UNKNOWNOP PARM1\n",
    )
    assert bad_fixed.module.parse_error is not None

    unclosed_proc = _analyze(
        "unclosed.rpgle",
        """**FREE
dcl-proc broken export;
  chain k ORDERS;
""",
    )
    assert unclosed_proc.module.parse_error is not None


def test_http_inside_insert_and_execute_immediate_are_not_read_only(tmp_path):
    (tmp_path / "sync.sqlrpgle").write_text(
        """**free
dcl-proc SyncOrders export;
  dcl-pi *n;
  end-pi;
  exec sql INSERT INTO ORDERS SELECT * FROM JSON_TABLE(QSYS2.HTTP_GET('https://api.example.com/orders', ''), '$');
end-proc;
dcl-proc Dyn export;
  dcl-pi *n;
  end-pi;
  exec sql EXECUTE IMMEDIATE :stmt;
end-proc;
""",
        encoding="utf-8",
    )
    analysis = run_analysis(tmp_path)
    by_name = {flow.entry_name: flow for flow in analysis.flows}
    assert by_name["SyncOrders"].risk != "read_only"
    assert by_name["Dyn"].risk != "read_only"

    decl = _analyze(
        "decl.sqlrpgle",
        "**free\nexec sql DECLARE c CURSOR FOR SELECT * FROM ORDERS;\n",
    )
    assert decl.module.functions[0].side_effects == []
