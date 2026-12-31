"""Offline snippet and pipeline tests for the OpenEdge ABL analyzer."""

from __future__ import annotations

import time
from pathlib import Path

from legacy2mcp.analysis.abl_detection import (
    is_abl_cls_text,
    is_abl_include_text,
    is_abl_procedure_text,
)
from legacy2mcp.analysis.analyzers import default_analyzers
from legacy2mcp.analysis.analyzers.abl.analyzer import AblAnalyzer, link_abl
from legacy2mcp.analysis.flows import trace_flows
from legacy2mcp.analysis.graph import Resolver, build_graph
from legacy2mcp.analysis.model import Analysis
from legacy2mcp.analysis.risk import rules
from legacy2mcp.analysis.tools import propose_tools
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile, walk


def _analyze(code: str, rel: str = "src/sample.p"):
    source = SourceFile(path=Path(rel), rel=rel, language="abl")
    return AblAnalyzer().analyze(source, code)


def _effects(code: str, rel: str = "src/sample.p"):
    result = _analyze(code, rel)
    return [eff for func in result.module.functions for eff in func.side_effects]


def _flow_for(results, entry_method: str | None = None):
    link_abl(results)
    modules = [r.module for r in results]
    resolver = Resolver(modules)
    entries = [e for r in results for e in r.entry_points]
    analysis = Analysis(
        project="test",
        modules=modules,
        entry_points=entries,
        graph=build_graph(modules, resolver),
    )
    analysis.flows = trace_flows(analysis)
    if entry_method is None:
        return analysis.flows
    return [f for f in analysis.flows if f.method == entry_method]


def test_extensions_and_registry():
    for ext in (".p", ".w", ".i"):
        assert LANGUAGE_BY_EXT[ext] == "abl"
    assert LANGUAGE_BY_EXT[".cls"] == "cls"  # shared with VB6/VBA; resolved per file
    assert ("abl",) in [a.languages for a in default_analyzers()]


def test_shared_extension_detection_guards():
    vb6_cls = "VERSION 1.0 CLASS\nAttribute VB_Name = \"Orders\"\nEnd Sub\n"
    apex_cls = "@RestResource(urlMapping='/orders')\npublic with sharing class Orders {\n}\n"
    latex_cls = "\\NeedsTeXFormat{LaTeX2e}\n\\ProvidesClass{report}\n"
    abl_cls = "USING OpenEdge.Web.WebHandler.\nCLASS OrdersHandler INHERITS WebHandler:\nEND CLASS.\n"
    assert not is_abl_cls_text(vb6_cls)
    assert not is_abl_cls_text(apex_cls)
    assert not is_abl_cls_text(latex_cls)
    assert is_abl_cls_text(abl_cls)

    assert not is_abl_procedure_text("parent(X, Y) :- father(X, Y).\n")
    assert not is_abl_procedure_text("function y = calc(x)\n  y = x + 1;\nend\n")
    assert not is_abl_procedure_text("/* just a C-style comment */\nint x = 1;\n")
    assert not is_abl_procedure_text("@* Introduction.\n@c\n#include <stdio.h>\n/* comment */\nint main(void) { return 0; }\n")
    assert not is_abl_procedure_text("@* Demo.\nCREATE sample entry.\n@c\nint main(void) { return 0; }\n")
    assert not is_abl_procedure_text("")
    assert not is_abl_procedure_text("plain prose with no ABL statements\n")
    assert is_abl_procedure_text("FOR EACH Order NO-LOCK:\nEND.\n")
    assert is_abl_procedure_text("&ANALYZE-SUSPEND _UIB-CODE-BLOCK _CUSTOM _DEFINITIONS C-Win\n&ANALYZE-RESUME\n")

    assert not is_abl_include_text("#include <stdio.h>\n#define MAX 10\n")
    assert not is_abl_include_text("%module orders\n%include std_string.i\n")
    assert is_abl_include_text("DEFINE TEMP-TABLE ttOrder NO-UNDO.\n")


def test_walk_filters_non_abl_cls_and_keeps_included_i(tmp_path: Path):
    (tmp_path / "Orders.cls").write_text(
        "USING OpenEdge.Web.WebHandler.\nCLASS Orders INHERITS WebHandler:\nEND CLASS.\n",
        encoding="utf-8",
    )
    (tmp_path / "LegacyVb.cls").write_text(
        "VERSION 1.0 CLASS\nAttribute VB_Name = \"LegacyVb\"\n",
        encoding="utf-8",
    )
    (tmp_path / "Apex.cls").write_text(
        "@RestResource(urlMapping='/orders')\npublic with sharing class Apex {}\n",
        encoding="utf-8",
    )
    (tmp_path / "defs.i").write_text("FIELD x AS INTEGER.\n", encoding="utf-8")
    (tmp_path / "main.p").write_text("{defs.i}\nFOR EACH Order NO-LOCK:\nEND.\n", encoding="utf-8")
    walked = walk(tmp_path)
    lang_by_rel = {f.rel: f.language for f in walked.files}
    assert len(lang_by_rel) == len(walked.files)
    assert lang_by_rel == {
        "LegacyVb.cls": "vb6",
        "Orders.cls": "abl",
        "defs.i": "abl",
        "main.p": "abl",
    }


def test_mixed_cls_coexistence_and_dispatch(tmp_path: Path):
    (tmp_path / "VbOrder.cls").write_text(
        'VERSION 1.0 CLASS\nAttribute VB_Name = "VbOrder"\nOption Explicit\n'
        'Private db As ADODB.Connection\nPublic Sub Save()\n  db.Execute "SELECT * FROM Orders"\nEnd Sub\n',
        encoding="utf-8",
    )
    (tmp_path / "AblOrder.cls").write_text(
        "USING OpenEdge.Web.IWebRequest.\nUSING OpenEdge.Web.WebHandler.\n"
        "CLASS api.AblOrder INHERITS WebHandler:\n"
        "  METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):\n"
        "    FOR EACH Order NO-LOCK:\n    END.\n"
        "    RETURN 200.\n"
        "  END METHOD.\n"
        "END CLASS.\n",
        encoding="utf-8",
    )
    (tmp_path / "Salesforce.cls").write_text(
        "@RestResource(urlMapping='/orders')\npublic with sharing class Salesforce {}\n",
        encoding="utf-8",
    )
    (tmp_path / "report.cls").write_text(
        "\\NeedsTeXFormat{LaTeX2e}\n\\ProvidesClass{report}\n",
        encoding="utf-8",
    )
    (tmp_path / "unknown.cls").write_text("just some unrelated text\n", encoding="utf-8")
    (tmp_path / "Helper.bas").write_text(
        'Attribute VB_Name = "Helper"\nOption Explicit\nPublic Sub Ping()\nEnd Sub\n',
        encoding="utf-8",
    )
    (tmp_path / "MainForm.frm").write_text(
        'VERSION 5.00\nBegin VB.Form MainForm\nEnd\nAttribute VB_Name = "MainForm"\nOption Explicit\n',
        encoding="utf-8",
    )

    walked = walk(tmp_path)
    rels = [f.rel for f in walked.files]
    assert len(rels) == len(set(rels))
    assert {f.rel: f.language for f in walked.files} == {
        "AblOrder.cls": "abl",
        "Helper.bas": "vb6",
        "MainForm.frm": "vb6",
        "VbOrder.cls": "vb6",
    }

    from legacy2mcp.analysis.pipeline import run_analysis

    analysis = run_analysis(tmp_path)
    mod_lang = {m.path: m.language for m in analysis.modules}
    assert mod_lang["AblOrder.cls"] == "abl"
    assert mod_lang["VbOrder.cls"] == "vb6"
    assert mod_lang["Helper.bas"] == "vb6"
    assert mod_lang["MainForm.frm"] == "vb6"
    assert "Salesforce.cls" not in mod_lang
    assert "report.cls" not in mod_lang
    assert "unknown.cls" not in mod_lang
    assert not any(m.parse_error for m in analysis.modules)


def test_window_file_content_filtering(tmp_path: Path):
    (tmp_path / "valid_appbuilder.w").write_text(
        "&ANALYZE-SUSPEND _UIB-CODE-BLOCK _CONTROL Btn_OK C-Win\n"
        "ON CHOOSE OF Btn_OK IN FRAME DEFAULT-FRAME DO:\n"
        "  APPLY 'CLOSE':U TO THIS-PROCEDURE.\n"
        "END.\n"
        "&ANALYZE-RESUME\n",
        encoding="utf-8",
    )
    (tmp_path / "valid_window.w").write_text(
        "DEFINE VARIABLE vCount AS INTEGER NO-UNDO.\nFOR EACH Customer NO-LOCK:\n  vCount = vCount + 1.\nEND.\n",
        encoding="utf-8",
    )
    (tmp_path / "valid_proc.w").write_text(
        "PROCEDURE load-orders:\n  FIND FIRST Order NO-LOCK.\nEND PROCEDURE.\n",
        encoding="utf-8",
    )
    (tmp_path / "cweb_source.w").write_text(
        "@* Introduction.\nThis program prints hello.\n@c\n#include <stdio.h>\n"
        "/* ordinary C comment */\nint main(void) { return 0; }\n",
        encoding="utf-8",
    )
    (tmp_path / "cweb_with_keywords.w").write_text(
        "@* Order loader.\nCREATE a helper buffer in prose.\n@c\n/* comment */\nint main(void) { return 0; }\n",
        encoding="utf-8",
    )
    (tmp_path / "empty.w").write_text("", encoding="utf-8")
    (tmp_path / "unrelated.w").write_text("This is plain documentation text.\n", encoding="utf-8")
    (tmp_path / "comment_only.w").write_text("/* just a comment, no ABL code */\nint x = 0;\n", encoding="utf-8")

    walked = walk(tmp_path)
    assert [(f.rel, f.language) for f in walked.files] == [
        ("valid_appbuilder.w", "abl"),
        ("valid_proc.w", "abl"),
        ("valid_window.w", "abl"),
    ]
    assert walked.excluded.get("abl_detection", 0) == 5


def test_reads_and_writes_resolve_buffer_aliases():
    code = """
    DEFINE BUFFER bCust FOR Customer.
    DEFINE BUFFER bOrd  FOR Order.
    FIND FIRST bCust WHERE bCust.CustNum = 1 NO-LOCK.
    FOR EACH OrderLine NO-LOCK:
    END.
    CREATE bOrd.
    ASSIGN bOrd.Status = "OPEN".
    BUFFER-COPY bOrd TO OrderArchive.
    DELETE bOrd.
    """
    effs = _effects(code)
    tuples = [(e.kind, e.op, e.detail, e.verb) for e in effs]
    assert ("db", "read", "Customer", "find") in tuples
    assert ("db", "read", "OrderLine", "for each") in tuples
    assert ("db", "write", "Order", "create") in tuples
    assert ("db", "write", "Order", "assign") in tuples
    assert ("db", "write", "OrderArchive", "buffer-copy") in tuples
    assert ("db", "write", "Order", "delete") in tuples
    del_eff = next(e for e in effs if e.verb == "delete")
    assert rules.classify_effect(del_eff, del_eff.detail)[0] == rules.HIGH


def test_temp_tables_local_vars_and_handles_excluded():
    code = """
    DEFINE TEMP-TABLE ttOrder NO-UNDO FIELD OrderNum AS INTEGER.
    DEFINE BUFFER bTemp FOR TEMP-TABLE ttOrder.
    DEFINE VARIABLE vTotal AS DECIMAL NO-UNDO.
    DEFINE VARIABLE hBuf AS HANDLE NO-UNDO.
    CREATE ttOrder.
    ASSIGN ttOrder.OrderNum = 1 vTotal = 10.
    DELETE bTemp.
    CREATE BUFFER hBuf FOR TABLE "Order".
    DELETE OBJECT hBuf.
    DELETE PROCEDURE hBuf.
    OUTPUT TO TERMINAL.
    """
    assert _effects(code) == []


def test_unresolved_buffer_assign_never_read_only():
    code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS UnknownAssignHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            ASSIGN unknownBuf.Status = "CHECK".
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    res = _analyze(code, "api/UnknownAssignHandler.cls")
    flows = _flow_for([res], "GET")
    assert len(flows) == 1
    assert flows[0].risk != rules.READ_ONLY
    assert flows[0].risk == rules.LOW


def test_missing_include_and_unresolved_run_never_read_only():
    code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS UnresolvedHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            {missing/defs.i}
            RUN missing-helper.p.
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    res = _analyze(code, "api/UnresolvedHandler.cls")
    flows = _flow_for([res], "GET")
    assert len(flows) == 1
    assert flows[0].risk == rules.LOW
    verbs = {e.verb for f in res.module.functions for e in f.side_effects if e.kind == "unresolved"}
    assert "include" in verbs
    assert "call" in verbs


def test_dynamic_create_run_value_and_output_through():
    code = """
    CREATE VALUE(vTable).
    RUN VALUE(vProc).
    OUTPUT THROUGH vCmd.
    OUTPUT TO "/tmp/out.txt".
    """
    effs = _effects(code)
    assert any(e.kind == "db" and e.op == "unknown" and e.verb == "create" for e in effs)
    assert any(e.kind == "unresolved" and e.verb == "dynamic run" for e in effs)
    assert any(e.kind == "process" and e.op == "write" and e.verb == "dynamic" for e in effs)
    assert any(e.kind == "file" and e.op == "write" and e.detail == "/tmp/out.txt" for e in effs)


def test_http_and_smtp_side_effects():
    code = """
    USING OpenEdge.Net.HTTP.ClientBuilder.
    USING OpenEdge.Net.HTTP.RequestBuilder.
    USING OpenEdge.Net.URI.
    DEFINE VARIABLE oReq AS OpenEdge.Net.HTTP.IHttpRequest NO-UNDO.
    oReq = RequestBuilder:GET(URI:Parse("https://api.example.com/orders")):Request.
    ClientBuilder:Build():Client:Execute(oReq).
    oReq = RequestBuilder:POST(URI:Parse("https://hooks.example.com/event")):Request.
    RUN utils/smtpmail.p ("hi").
    """
    effs = _effects(code)
    assert any(e.kind == "http_out" and e.op == "read" and e.detail == "https://api.example.com/orders" for e in effs)
    assert any(e.kind == "http_out" and e.op == "write" and e.detail == "https://hooks.example.com/event" for e in effs)
    assert any(e.kind == "email" and e.op == "write" for e in effs)
    assert not any(e.kind == "http_out" and e.op == "unknown" for e in effs)


def test_comments_nested_comments_and_escaped_strings_are_ignored():
    code = """
    /* DELETE Order.
       /* nested CREATE Invoice. */
       RUN utils/smtpmail.p ("x").
    */
    // OUTPUT TO "/tmp/bad.csv".
    DEFINE VARIABLE vMsg AS CHARACTER NO-UNDO.
    ASSIGN vMsg = "DELETE Order. ~"CREATE Customer.~" RUN smtpmail.p.".
    MESSAGE "Call the support team to delete Order." VIEW-AS ALERT-BOX.
    """
    assert _effects(code) == []


def test_parse_error_sets_field_and_is_not_read_only():
    code = """
    FOR EACH Order NO-LOCK:
    /* unterminated comment
    """
    res = _analyze(code)
    assert res.module.parse_error is not None
    assert "comment" in res.module.parse_error.lower()
    flows = _flow_for([res])
    assert flows[0].risk != rules.READ_ONLY


def test_pasoe_webhandler_route_stays_non_exposable():
    code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS Api.ItemsHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            FOR EACH Item NO-LOCK:
            END.
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    res = _analyze(code, "api/ItemsHandler.cls")
    assert len(res.entry_points) == 1
    ep = res.entry_points[0]
    assert ep.kind == "http_route"
    assert ep.framework == "pasoe"
    assert ep.method == "GET"
    assert ep.path == "/<ItemsHandler>"
    analysis = Analysis(project="p", modules=[res.module], entry_points=[ep], graph=build_graph([res.module]))
    analysis.flows = trace_flows(analysis)
    tools = propose_tools(analysis)
    assert len(tools) == 1
    assert tools[0].exposable is False
    assert tools[0].include is False
    assert tools[0].safe is True
    assert "route path could not be resolved; set the real path before exposing" in tools[0].notes


def test_unresolved_route_mapping_vs_unresolved_execution_path():
    # Unresolved URL mapping with a verified read-only body mirrors ktor_shop's
    # GET /<LEGACY_ORDERS>: read_only/safe, but never exposable or included.
    read_only_code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS Api.ReadHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            FOR EACH Item NO-LOCK:
            END.
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    read_res = _analyze(read_only_code, "api/ReadHandler.cls")
    read_analysis = Analysis(
        project="p",
        modules=[read_res.module],
        entry_points=read_res.entry_points,
        graph=build_graph([read_res.module]),
    )
    read_analysis.flows = trace_flows(read_analysis)
    read_tool = propose_tools(read_analysis)[0]
    assert read_analysis.flows[0].risk == rules.READ_ONLY
    assert read_tool.safe is True
    assert read_tool.exposable is False
    assert read_tool.include is False

    # Unresolved execution path (missing handler) is NEVER read_only.
    from legacy2mcp.analysis.model import EntryPoint

    dangling = EntryPoint(
        kind="http_route",
        framework="pasoe",
        handler="api/Missing.cls::Missing.HandleGet",
        file="api/Missing.cls",
        line=1,
        name="GET /<Missing>",
        method="GET",
        path="/<Missing>",
    )
    dangling_analysis = Analysis(project="p", modules=[], entry_points=[dangling], graph=build_graph([]))
    dangling_analysis.flows = trace_flows(dangling_analysis)
    dangling_tool = propose_tools(dangling_analysis)[0]
    assert dangling_analysis.flows[0].risk == rules.LOW
    assert dangling_tool.safe is False
    assert dangling_tool.exposable is False
    assert dangling_tool.include is False


def test_standalone_procedure_is_cli_command_not_http_tool():
    res = _analyze("FOR EACH Customer NO-LOCK:\nEND.\n", "jobs/list-customers.p")
    assert len(res.entry_points) == 1
    assert res.entry_points[0].kind == "cli_command"
    analysis = Analysis(project="p", modules=[res.module], entry_points=res.entry_points, graph=build_graph([res.module]))
    analysis.flows = trace_flows(analysis)
    assert propose_tools(analysis) == []


def test_long_input_tokenizes_quickly():
    big = "DEFINE VARIABLE vText AS CHARACTER NO-UNDO.\n"
    big += f'ASSIGN vText = "{"a" * 25_000}".\n'
    big += f"/* {'comment ' * 3_500} */\n"
    start = time.monotonic()
    res = _analyze(big)
    elapsed = time.monotonic() - start
    assert res.module.parse_error is None
    assert elapsed < 2.0


def test_procedure_run_chain_stays_linear():
    # Scaling regression test modeled on Kotlin's `test_rejected_annotation_chain_stays_linear`:
    # generate large chains of PROCEDURE/RUN pairs and verify output counts and generous ceilings.
    for n, ceiling in ((2_000, 5.0), (10_000, 15.0)):
        blocks = []
        for i in range(n):
            next_call = f"  RUN proc_{i + 1}.\n" if i + 1 < n else ""
            blocks.append(f"PROCEDURE proc_{i}:\n{next_call}END PROCEDURE.\n")
        code = "".join(blocks)
        start = time.monotonic()
        res = _analyze(code, "jobs/chain.p")
        elapsed = time.monotonic() - start
        assert elapsed < ceiling, f"N={n} too slow: {elapsed:.2f}s"
        assert res.module.parse_error is None
        procs = [f for f in res.module.functions if f.qualname.startswith("proc_")]
        assert len(procs) == n
        assert sum(len(f.calls) for f in procs) == n - 1
        assert procs[0].calls == ["proc_1"]
        assert procs[-1].calls == []


def test_qualified_missing_run_and_include_do_not_fall_back_to_basename():
    handler_code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS Api.PathHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            {missing/defs.i}
            RUN missing/helper.p.
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    other_proc = "DEFINE VARIABLE vOk AS LOGICAL NO-UNDO.\n"
    other_inc = "DEFINE TEMP-TABLE ttOther NO-UNDO FIELD Id AS INTEGER.\n"
    res_handler = _analyze(handler_code, "api/PathHandler.cls")
    res_other_p = _analyze(other_proc, "other/helper.p")
    res_other_i = _analyze(other_inc, "other/defs.i")

    flows = _flow_for([res_handler, res_other_p, res_other_i], "GET")
    assert len(flows) == 1
    assert flows[0].risk == rules.LOW
    unresolved = [
        e for f in res_handler.module.functions for e in f.side_effects if e.kind == "unresolved"
    ]
    assert {(e.verb, e.detail) for e in unresolved} == {
        ("include", "missing/defs.i"),
        ("call", "missing/helper.p"),
    }


def test_ambiguous_bare_run_and_include_stay_unresolved():
    handler_code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS Api.AmbiguousHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            {defs.i}
            RUN helper.p.
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    res_handler = _analyze(handler_code, "api/AmbiguousHandler.cls")
    res_a_p = _analyze("DEFINE VARIABLE vA AS INTEGER NO-UNDO.\n", "a/helper.p")
    res_b_p = _analyze("DEFINE VARIABLE vB AS INTEGER NO-UNDO.\n", "b/helper.p")
    res_a_i = _analyze("DEFINE TEMP-TABLE ttA NO-UNDO.\n", "a/defs.i")
    res_b_i = _analyze("DEFINE TEMP-TABLE ttB NO-UNDO.\n", "b/defs.i")

    flows = _flow_for([res_handler, res_a_p, res_b_p, res_a_i, res_b_i], "GET")
    assert len(flows) == 1
    assert flows[0].risk == rules.LOW
    verbs = {e.verb for f in res_handler.module.functions for e in f.side_effects if e.kind == "unresolved"}
    assert verbs == {"include", "call"}


def test_explicit_assign_preserves_rhs_oo_and_http_side_effects_without_duplication():
    def _wrap(stmt: str) -> str:
        return f"""
        USING OpenEdge.Web.IWebRequest.
        USING OpenEdge.Web.WebHandler.
        CLASS Api.AssignHandler INHERITS WebHandler:
            METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
                DEFINE VARIABLE lOk AS LOGICAL NO-UNDO.
                DEFINE VARIABLE oResp AS Progress.Lang.Object NO-UNDO.
                DEFINE VARIABLE hBuf AS HANDLE NO-UNDO.
                DEFINE VARIABLE hQuery AS HANDLE NO-UNDO.
                DEFINE VARIABLE oClient AS OpenEdge.Net.HTTP.IHttpClient NO-UNDO.
                DEFINE VARIABLE oReq AS OpenEdge.Net.HTTP.IHttpRequest NO-UNDO.
                {stmt}
                RETURN 200.
            END METHOD.
        END CLASS.
        """

    cases = [
        ("lOk = hBuf:BUFFER-DELETE().", "ASSIGN lOk = hBuf:BUFFER-DELETE().", rules.HIGH, ("db", "write", "delete")),
        ("lOk = hQuery:QUERY-PREPARE(\"FOR EACH Order\").", "ASSIGN lOk = hQuery:QUERY-PREPARE(\"FOR EACH Order\").", rules.LOW, ("db", "unknown", "dynamic query")),
        ("oResp = oClient:Execute(oReq).", "ASSIGN oResp = oClient:Execute(oReq).", rules.LOW, ("http_out", "unknown", "execute")),
    ]
    for implicit_stmt, explicit_stmt, expected_risk, expected_tuple in cases:
        imp_res = _analyze(_wrap(implicit_stmt), "api/AssignHandler.cls")
        exp_res = _analyze(_wrap(explicit_stmt), "api/AssignHandler.cls")
        imp_flow = _flow_for([imp_res], "GET")[0]
        exp_flow = _flow_for([exp_res], "GET")[0]
        imp_effs = [(e.kind, e.op, e.verb) for f in imp_res.module.functions for e in f.side_effects]
        exp_effs = [(e.kind, e.op, e.verb) for f in exp_res.module.functions for e in f.side_effects]
        assert imp_flow.risk == expected_risk
        assert exp_flow.risk == expected_risk
        assert imp_effs == [expected_tuple]
        assert exp_effs == [expected_tuple]


def test_indexed_persistent_field_assignments_and_exclusions():
    code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS Api.ExtentHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            DEFINE BUFFER bOrder FOR Order.
            DEFINE VARIABLE i AS INTEGER NO-UNDO.
            FIND FIRST bOrder NO-LOCK.
            ASSIGN bOrder.Notes[1] = "first"
                   Order.Tags[i + 1] = "urgent".
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    res = _analyze(code, "api/ExtentHandler.cls")
    flow = _flow_for([res], "GET")[0]
    assert flow.risk == rules.LOW
    db_writes = [
        (e.kind, e.op, e.detail, e.verb)
        for f in res.module.functions
        for e in f.side_effects
        if e.op == "write"
    ]
    assert ("db", "write", "Order", "assign") in db_writes
    assert len(db_writes) == 2

    # Unresolved indexed target must not be treated as read_only.
    unknown_code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS Api.UnknownExtentHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            ASSIGN unknownBuf.Arr[1] = "check".
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    unk_res = _analyze(unknown_code, "api/UnknownExtentHandler.cls")
    unk_flow = _flow_for([unk_res], "GET")[0]
    assert unk_flow.risk == rules.LOW
    unk_effs = [(e.kind, e.op, e.detail, e.verb) for f in unk_res.module.functions for e in f.side_effects]
    assert ("db", "unknown", "unknownBuf", "assign") in unk_effs

    # Local arrays and temp-table arrays must remain excluded.
    excluded_code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS Api.LocalExtentHandler INHERITS WebHandler:
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            DEFINE TEMP-TABLE ttOrder NO-UNDO FIELD Notes AS CHARACTER EXTENT 3.
            DEFINE VARIABLE vArr AS INTEGER EXTENT 5 NO-UNDO.
            DEFINE VARIABLE i AS INTEGER NO-UNDO.
            ASSIGN vArr[1] = 42
                   vArr[i + 1] = 99
                   ttOrder.Notes[1] = "ok".
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    exc_res = _analyze(excluded_code, "api/LocalExtentHandler.cls")
    exc_flow = _flow_for([exc_res], "GET")[0]
    assert exc_flow.risk == rules.READ_ONLY
    assert [e for f in exc_res.module.functions for e in f.side_effects] == []


def _analyze_with_graph(results, entry_method: str = "GET"):
    link_abl(results)
    modules = [r.module for r in results]
    resolver = Resolver(modules)
    entries = [e for r in results for e in r.entry_points]
    graph = build_graph(modules, resolver)
    analysis = Analysis(project="test", modules=modules, entry_points=entries, graph=graph)
    analysis.flows = trace_flows(analysis)
    flow = next(f for f in analysis.flows if f.method == entry_method)
    return flow, graph


def test_relative_run_targets_resolve_and_trace_db_deletes():
    delete_proc = "DELETE Order.\n"
    for call_stmt, target_path, expected_target_key in (
        ("RUN save.p.", "api/save.p", "api/save.p::save"),
        ("RUN ./save.p.", "api/save.p", "api/save.p::save"),
        ('RUN "./save.p".', "api/save.p", "api/save.p::save"),
        ("RUN ../helpers/save.p.", "helpers/save.p", "helpers/save.p::save"),
        ('RUN "../helpers/save.p".', "helpers/save.p", "helpers/save.p::save"),
    ):
        handler_code = f"""
        USING OpenEdge.Web.IWebRequest.
        USING OpenEdge.Web.WebHandler.
        CLASS Api.RelHandler INHERITS WebHandler:
            METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
                {call_stmt}
                RETURN 200.
            END METHOD.
        END CLASS.
        """
        res_h = _analyze(handler_code, "api/RelHandler.cls")
        res_p = _analyze(delete_proc, target_path)
        flow, graph = _analyze_with_graph([res_h, res_p], "GET")
        assert flow.risk == rules.HIGH, f"{call_stmt} produced {flow.risk}"
        assert any(e.target == expected_target_key for e in graph.call_edges), (
            f"{call_stmt} missing edge to {expected_target_key}: {graph.call_edges}"
        )


def test_relative_missing_absolute_and_outside_repo_refs_stay_unresolved():
    # `other/save.p` and root `save.p` exist, but must NOT satisfy wrong relative/absolute/outside targets.
    res_other = _analyze("DELETE Order.\n", "other/save.p")
    res_root = _analyze("DELETE Order.\n", "save.p")
    res_other_inc = _analyze("DEFINE TEMP-TABLE ttOther NO-UNDO.\n", "other/defs.i")

    for bad_stmt in (
        "RUN ./missing.p.",
        "RUN ./save.p.",
        "RUN ../missing/save.p.",
        "RUN ../../outside/save.p.",
        "RUN /abs/save.p.",
        'RUN "C:\\abs\\save.p".',
        "{/abs/defs.i}",
        "{../../outside/defs.i}",
    ):
        handler_code = f"""
        USING OpenEdge.Web.IWebRequest.
        USING OpenEdge.Web.WebHandler.
        CLASS Api.BadPathHandler INHERITS WebHandler:
            METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
                {bad_stmt}
                RETURN 200.
            END METHOD.
        END CLASS.
        """
        res_h = _analyze(handler_code, "api/BadPathHandler.cls")
        flow, graph = _analyze_with_graph([res_h, res_other, res_root, res_other_inc], "GET")
        assert flow.risk == rules.LOW, f"{bad_stmt} produced {flow.risk}"
        assert not graph.call_edges, f"{bad_stmt} unexpectedly resolved: {graph.call_edges}"
        assert any(
            e.kind == "unresolved"
            for f in res_h.module.functions
            for e in f.side_effects
        ), f"{bad_stmt} missing unresolved side effect"


def test_parent_directory_include_propagates_temp_table_and_stays_read_only():
    inc_code = "DEFINE TEMP-TABLE ttOrder NO-UNDO FIELD OrderNum AS INTEGER.\n"
    handler_code = """
    USING OpenEdge.Web.IWebRequest.
    USING OpenEdge.Web.WebHandler.
    CLASS Api.IncHandler INHERITS WebHandler:
        {../defs/temp-tables.i}
        METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
            CREATE ttOrder.
            ASSIGN ttOrder.OrderNum = 1.
            FOR EACH Order NO-LOCK:
            END.
            RETURN 200.
        END METHOD.
    END CLASS.
    """
    res_h = _analyze(handler_code, "api/IncHandler.cls")
    res_i = _analyze(inc_code, "defs/temp-tables.i")
    flow, _graph = _analyze_with_graph([res_h, res_i], "GET")
    assert flow.risk == rules.READ_ONLY
    assert [(r.resource, r.op) for r in flow.resources] == [("db:Order", "read")]
