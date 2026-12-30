"""A route that runs another program is never read-only, in every analyzer.

Each language gets the same three routes: one that runs a command built from
the request (high-risk), one that runs a fixed command (a low-risk write) and
one that only reads (read-only, so its tool stays selected).
"""

from __future__ import annotations

import textwrap

import pytest

from legacy2mcp.analysis.analyzers.go import analyzer as go
from legacy2mcp.analysis.analyzers.java import analyzer as java
from legacy2mcp.analysis.analyzers.javascript import analyzer as javascript
from legacy2mcp.analysis.pipeline import run_analysis

PYTHON = {
    "app.py": """
        import os
        import subprocess
        from subprocess import check_output
        from flask import Flask, request

        app = Flask(__name__)

        @app.route("/dynamic")
        def dynamic():
            subprocess.run(["sh", "-c", request.args["cmd"]])
            return "ok"

        @app.route("/shell")
        def shell():
            os.system("convert " + request.args["f"])
            return "ok"

        @app.route("/fixed")
        def fixed():
            check_output(["ls", "-l"])
            return "ok"

        @app.route("/read")
        def read():
            return "ok"
    """,
}

JAVASCRIPT = {
    "app.js": """
        const express = require("express");
        const { exec, execFile } = require("child_process");
        const cp = require("node:child_process");
        const app = express();

        app.get("/dynamic", (req, res) => { exec(req.query.cmd); res.send("ok"); });
        app.get("/shell", (req, res) => { cp.execSync(`ls ${req.query.dir}`); res.send("ok"); });
        app.get("/fixed", (req, res) => { execFile("ls", ["-l"], () => res.send("ok")); });
        app.get("/read", (req, res) => { res.send("ok"); });
        app.listen(3000);
    """,
}

JAVA = {
    "RunController.java": """
        package demo;
        import org.springframework.web.bind.annotation.*;

        @RestController
        public class RunController {
            @GetMapping("/dynamic")
            public String dynamic(@RequestParam String cmd) throws Exception {
                Runtime.getRuntime().exec(cmd);
                return "ok";
            }
            @GetMapping("/shell")
            public String shell(@RequestParam String f) throws Exception {
                ProcessBuilder builder = new ProcessBuilder("convert", f);
                builder.start();
                return "ok";
            }
            @GetMapping("/fixed")
            public String fixed() throws Exception {
                Runtime.getRuntime().exec("ls /tmp");
                return "ok";
            }
            @GetMapping("/read")
            public String read() { return "ok"; }
        }
    """,
}

GO = {
    "main.go": """
        package main

        import (
            "os/exec"
            "github.com/gin-gonic/gin"
        )

        func dynamic(c *gin.Context) { exec.Command("sh", "-c", c.Query("cmd")).Run() }
        func shell(c *gin.Context) { exec.CommandContext(c, "convert", c.Query("f")).Run() }
        func fixed(c *gin.Context) { exec.Command("ls", "-l").Run() }
        func read(c *gin.Context) { c.String(200, "ok") }

        func main() {
            r := gin.Default()
            r.GET("/dynamic", dynamic)
            r.GET("/shell", shell)
            r.GET("/fixed", fixed)
            r.GET("/read", read)
            r.Run()
        }
    """,
}

VBNET = {
    "Controllers/RunController.vb": """
        Imports System.Web.Mvc
        Imports System.Diagnostics

        Public Class RunController
            Inherits Controller

            <HttpGet>
            <Route("dynamic")>
            Public Function Dynamic(command As String) As ActionResult
                Process.Start("cmd.exe", "/c " & command)
                Return View()
            End Function

            <HttpGet>
            <Route("shell")>
            Public Function RunShell(command As String) As ActionResult
                Shell(command)
                Return View()
            End Function

            <HttpGet>
            <Route("fixed")>
            Public Function Fixed() As ActionResult
                Process.Start("notepad.exe")
                Return View()
            End Function

            <HttpGet>
            <Route("read")>
            Public Function Read() As ActionResult
                Return View()
            End Function
        End Class
    """,
}

LANGUAGES = [
    pytest.param(PYTHON, True, id="python"),
    pytest.param(JAVASCRIPT, javascript.available(), id="javascript"),
    pytest.param(JAVA, java.available(), id="java"),
    pytest.param(GO, go.available(), id="go"),
    pytest.param(VBNET, True, id="vbnet"),
]


def _flows(tmp_path, files):
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
    analysis = run_analysis(tmp_path)
    tools = {tool.flow_id: tool for tool in analysis.tools}
    return {flow.path.strip("/"): (flow, tools.get(flow.id)) for flow in analysis.flows}


@pytest.mark.parametrize("files, available", LANGUAGES)
def test_running_a_program_is_never_read_only(tmp_path, files, available):
    if not available:
        pytest.skip("parser not installed")
    flows = _flows(tmp_path, files)

    for path in ("dynamic", "shell"):
        flow, tool = flows[path]
        assert flow.risk == "high_risk", path
        assert any("runs a program" in r.text for r in flow.reasons), path
        assert tool is None or not tool.include, path

    flow, tool = flows["fixed"]
    assert flow.risk == "low_risk_write"
    assert any("runs a program" in r.text for r in flow.reasons)
    assert tool is None or not tool.include

    flow, tool = flows["read"]
    assert flow.risk == "read_only"
    assert tool is not None and tool.include
