from pathlib import Path

from legacy2mcp.analysis.analyzers.vbnet import analyzer as vbnet
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.risk.rules import is_auth_middleware
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile

FIXTURES = Path(__file__).parents[2] / "fixtures" / "analyze"


def analyze(tmp_path: Path, rel: str, text: str):
    source = SourceFile(path=tmp_path / Path(rel).name, rel=rel, language="vbnet")
    return vbnet.VBnetAnalyzer().analyze(source, text)


def routes(tmp_path: Path, rel: str, text: str):
    return {(e.method, e.path): e.handler for e in analyze(tmp_path, rel, text).entry_points}


def effects(tmp_path: Path, rel: str, text: str):
    found = analyze(tmp_path, rel, text)
    return [
        (e.kind, e.op, e.detail, e.verb, e.line)
        for f in found.module.functions
        for e in f.side_effects
    ]


def test_vbnet_extension_is_walked():
    assert LANGUAGE_BY_EXT[".vb"] == "vbnet"


def test_aspnet_mvc_attributes_and_route_prefix(tmp_path: Path):
    found = routes(
        tmp_path,
        "Controllers/OrdersController.vb",
        """Imports System.Web.Mvc

<RoutePrefix("api/[controller]")>
Public Class OrdersController
    Inherits Controller

    <HttpGet("orders/{id:int}")>
    Public Function GetOrder(id As Integer) As ActionResult
        Return View()
    End Function

    <HttpPost>
    <Route("orders")>
    Public Function CreateOrder(order As Order) As ActionResult
        Return View()
    End Function

    <AcceptVerbs("GET", "POST")>
    <Route("orders/bulk")>
    Public Function Bulk() As ActionResult
        Return View()
    End Function

    <Route("files/{*path}")>
    Public Function GetFile(path As String) As ActionResult
        Return View()
    End Function
End Class
""",
    )
    assert found == {
        ("GET", "/api/Orders/orders/{id}"): "Controllers/OrdersController.vb::OrdersController.GetOrder",
        ("POST", "/api/Orders/orders"): "Controllers/OrdersController.vb::OrdersController.CreateOrder",
        ("GET", "/api/Orders/orders/bulk"): "Controllers/OrdersController.vb::OrdersController.Bulk",
        ("POST", "/api/Orders/orders/bulk"): "Controllers/OrdersController.vb::OrdersController.Bulk",
        ("ANY", "/api/Orders/files/{path}"): "Controllers/OrdersController.vb::OrdersController.GetFile",
    }


def test_aspnet_authorization_attributes_and_allow_anonymous(tmp_path: Path):
    result = analyze(
        tmp_path,
        "Controllers/AdminController.vb",
        """<Authorize(Roles:="Admin")>
Public Class AdminController
    Inherits Controller

    <HttpGet>
    Public Function Secret() As ActionResult
        Return View()
    End Function

    <AllowAnonymous>
    <HttpGet>
    Public Function Health() As ActionResult
        Return View()
    End Function
End Class
""",
    )
    by_name = {e.name: e for e in result.entry_points}
    secret = by_name["GET /Admin/Secret"]
    health = by_name["GET /Admin/Health"]
    assert any("Authorize" in item for item in secret.middleware)
    assert any(is_auth_middleware(item) for item in secret.middleware)
    assert not any("Authorize" in item for item in health.middleware)
    assert not any(is_auth_middleware(item) for item in health.middleware)


def test_webforms_page_load_and_button_handlers_share_the_aspx_path(tmp_path: Path):
    result = analyze(
        tmp_path,
        "Pages/Orders.aspx.vb",
        """Public Class Orders
    Inherits System.Web.UI.Page

    Protected Sub Page_Load(sender As Object, e As EventArgs) Handles Me.Load
        Dim id = Request.QueryString("id")
    End Sub

    Protected Sub btnSave_Click(sender As Object, e As EventArgs) Handles btnSave.Click
        Dim orderId = Request.Form("orderId")
    End Sub
End Class
""",
    )
    found = {(e.method, e.path): e for e in result.entry_points}
    assert set(found) == {("GET", "/Pages/Orders.aspx"), ("POST", "/Pages/Orders.aspx")}
    assert found[("GET", "/Pages/Orders.aspx")].handler.endswith("Orders.Page_Load")
    assert found[("POST", "/Pages/Orders.aspx")].handler.endswith("Orders.btnSave_Click")
    page_load = found[("GET", "/Pages/Orders.aspx")]
    button = found[("POST", "/Pages/Orders.aspx")]
    assert [(p.name, p.location) for p in page_load.params] == [("id", "query")]
    assert [(p.name, p.location) for p in button.params] == [("orderId", "form")]
    assert all(p.name not in {"sender", "e"} for e in result.entry_points for p in e.params)


def test_web_config_authorization_is_read_and_nested_config_can_override(tmp_path: Path):
    root = tmp_path / "site"
    (root / "Controllers").mkdir(parents=True)
    (root / "Public").mkdir()
    (root / "Web.config").write_text(
        """<?xml version="1.0"?>
<configuration>
  <system.web>
    <authorization>
      <deny users="?" />
    </authorization>
  </system.web>
</configuration>
"""
    )
    (root / "Public" / "Web.config").write_text(
        """<?xml version="1.0"?>
<configuration>
  <system.web>
    <authorization>
      <allow users="*" />
    </authorization>
  </system.web>
</configuration>
"""
    )
    (root / "Controllers" / "PrivateController.vb").write_text(
        """Public Class PrivateController
    Inherits Controller

    <HttpGet>
    <Route("secret")>
    Public Function Secret() As String
        File.WriteAllText("C:\\temp\\a.txt", "x")
        Return "ok"
    End Function
End Class
"""
    )
    (root / "Public" / "OpenController.vb").write_text(
        """Public Class OpenController
    Inherits Controller

    <HttpGet>
    <Route("open")>
    Public Function Open() As String
        File.WriteAllText("C:\\temp\\b.txt", "x")
        Return "ok"
    End Function
End Class
"""
    )
    analysis = run_analysis(root)
    flows = {flow.entry_name: flow for flow in analysis.flows}
    private = flows["GET /secret"]
    public = flows["GET /open"]
    assert any("Web.config::authorization" in m for m in private.middleware)
    assert private.authenticated is True
    assert not any("Web.config::authorization" in m for m in public.middleware)
    assert public.authenticated is False


def test_web_config_with_only_anonymous_allow_does_not_mark_auth(tmp_path: Path):
    root = tmp_path / "site"
    root.mkdir()
    (root / "Web.config").write_text(
        """<configuration><system.web><authorization>
  <allow users="*" />
</authorization></system.web></configuration>
"""
    )
    (root / "HomeController.vb").write_text(
        """Public Class HomeController
    Inherits Controller

    <HttpGet>
    <Route("index")>
    Public Function Index() As String
        Return "ok"
    End Function
End Class
"""
    )
    entry = run_analysis(root).entry_points[0]
    assert "Web.config::authorization" not in entry.middleware


def test_ado_commands_are_classified_by_execute_method_and_sql(tmp_path: Path):
    found = effects(
        tmp_path,
        "Orders.vb",
        """Imports System.Data.SqlClient

Public Class Orders
    Public Sub Run(id As Integer)
        Dim readCmd As New SqlCommand("SELECT * FROM Orders WHERE Id = @id", Nothing)
        Dim reader = readCmd.ExecuteReader()
        Dim countCmd As New SqlCommand("SELECT COUNT(*) FROM Orders", Nothing)
        Dim total = countCmd.ExecuteScalar()
        Dim insertCmd As New SqlCommand("INSERT INTO Orders (CustomerId) VALUES (@c)", Nothing)
        insertCmd.ExecuteNonQuery()
        Dim deleteCmd As New SqlCommand("SELECT 1", Nothing)
        deleteCmd.CommandText = "DELETE FROM Orders WHERE Id = @id"
        deleteCmd.ExecuteNonQuery()
        Dim sql As String = "UPDATE Inventory SET Qty = 0"
        Dim updateCmd As New SqlCommand(sql, Nothing)
        updateCmd.ExecuteNonQuery()
    End Sub
End Class
""",
    )
    assert [(kind, op, detail, verb) for kind, op, detail, verb, _line in found] == [
        ("db", "read", "Orders", "SELECT"),
        ("db", "read", "Orders", "SELECT"),
        ("db", "write", "Orders", "INSERT"),
        ("db", "write", "Orders", "DELETE"),
        ("db", "write", "Inventory", "UPDATE"),
    ]


def test_entity_framework_and_table_adapter_effects(tmp_path: Path):
    found = effects(
        tmp_path,
        "Data.vb",
        """Imports System.Data
Imports System.Data.SqlClient

Public Class Worker
    Private ReadOnly _adapter As New OrdersTableAdapter()

    Public Sub Run(order As Order)
        Dim ctx As New ShopContext()
        Dim existing = ctx.Orders.Find(1)
        ctx.Orders.Add(order)
        ctx.Orders.Remove(order)
        ctx.SaveChanges()
        ctx.Database.ExecuteSqlRaw("DELETE FROM Orders WHERE Id = 1")
        _adapter.Update(Nothing)
        Dim rows = _adapter.Fill(Nothing)
        Dim da As New SqlDataAdapter("SELECT * FROM Orders", Nothing)
        da.Fill(Nothing)
    End Sub
End Class
""",
    )
    assert [(kind, op, detail, verb) for kind, op, detail, verb, _line in found] == [
        ("db", "read", "Orders", "SELECT"),
        ("db", "write", "Orders", "INSERT"),
        ("db", "write", "Orders", "DELETE"),
        ("db", "write", "ShopContext", "SAVE"),
        ("db", "write", "Orders", "DELETE"),
        ("db", "write", "Orders", "UPDATE"),
        ("db", "read", "Orders", "SELECT"),
        ("db", "read", "Orders", "SELECT"),
    ]


def test_outbound_http_email_file_and_queue_effects(tmp_path: Path):
    found = effects(
        tmp_path,
        "Integrations.vb",
        """Imports System.IO
Imports System.Messaging
Imports System.Net
Imports System.Net.Http
Imports System.Net.Mail

Public Class Integrations
    Private ReadOnly _mail As New SmtpClient("smtp.example.com")
    Private ReadOnly _queue As New MessageQueue(".\\private$\\events")
    Private ReadOnly _http As New HttpClient()

    Public Sub Run()
        Dim client As New WebClient()
        Dim data = client.DownloadString("https://api.example.com/data")
        client.UploadString("https://api.example.com/send", "POST", data)
        Dim req As HttpWebRequest = CType(WebRequest.Create("https://api.example.com/status"), HttpWebRequest)
        Dim response = req.GetResponse()
        Dim postReq As HttpWebRequest = CType(WebRequest.Create("https://api.example.com/notify"), HttpWebRequest)
        postReq.Method = "POST"
        Dim postResponse = postReq.GetResponse()
        _http.PostAsync("https://api.example.com/events", Nothing)
        _mail.Send(New MailMessage())
        File.WriteAllText("C:\\temp\\out.txt", data)
        Dim input = File.ReadAllText("C:\\temp\\in.txt")
        File.Delete("C:\\temp\\old.txt")
        _queue.Send(data)
        Dim nextMessage = _queue.Receive()
    End Sub
End Class
""",
    )
    assert [(kind, op, detail, verb) for kind, op, detail, verb, _line in found] == [
        ("http_out", "read", "https://api.example.com/data", "get"),
        ("http_out", "write", "https://api.example.com/send", "post"),
        ("http_out", "read", "https://api.example.com/status", "get"),
        ("http_out", "write", "https://api.example.com/notify", "post"),
        ("http_out", "write", "https://api.example.com/events", "post"),
        ("email", "write", "", "send"),
        ("file", "write", "C:\\temp\\out.txt", "writealltext"),
        ("file", "read", "C:\\temp\\in.txt", "readalltext"),
        ("file", "write", "C:\\temp\\old.txt", "delete"),
        ("queue", "write", ".\\private$\\events", "send"),
        ("queue", "read", ".\\private$\\events", "receive"),
    ]


def test_comments_strings_and_line_continuations(tmp_path: Path):
    result = analyze(
        tmp_path,
        "Controllers/ThingsController.vb",
        """Public Class ThingsController
    Inherits Controller

    <HttpGet( _
        "things/{id}")>
    Public Function GetThing(id As Integer) As String
        ' readCmd.ExecuteNonQuery()
        Dim note As String = "It's a DELETE FROM Nothing string"
        Return note
    End Function
End Class
""",
    )
    assert result.module.parse_error is None
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/things/{id}")]
    assert [s for f in result.module.functions for s in f.side_effects] == []


def test_cross_file_helper_call_is_followed_and_high_risk(tmp_path: Path):
    root = tmp_path / "site"
    (root / "Controllers").mkdir(parents=True)
    (root / "Services").mkdir()
    (root / "Controllers" / "OrdersController.vb").write_text(
        """Public Class OrdersController
    Inherits Controller
    Private ReadOnly _gateway As New PaymentGateway()

    <HttpPost>
    <Route("orders/{id}/refund")>
    Public Function RefundOrder(id As Integer) As ActionResult
        _gateway.Refund(id)
        Return View()
    End Function
End Class
"""
    )
    (root / "Services" / "PaymentGateway.vb").write_text(
        """Imports System.Net

Public Class PaymentGateway
    Public Sub Refund(orderId As Integer)
        Dim req As HttpWebRequest = CType(WebRequest.Create("https://payments.example.com/refund"), HttpWebRequest)
        req.Method = "POST"
        Dim response = req.GetResponse()
    End Sub
End Class
"""
    )
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "POST /orders/{id}/refund")
    assert flow.risk == "high_risk"
    assert any(step.kind == "call" and step.function.endswith("PaymentGateway.Refund") for step in flow.steps)
    assert any("sends data to an external service" in reason.text for reason in flow.reasons)


def test_caller_auth_check_inside_a_handler_marks_the_flow_authenticated(tmp_path: Path):
    root = tmp_path / "site"
    root.mkdir()
    (root / "HomeController.vb").write_text(
        """Public Class HomeController
    Inherits Controller

    <HttpGet>
    <Route("export")>
    Public Function Export() As String
        If Not User.Identity.IsAuthenticated Then Return "no"
        System.IO.File.WriteAllText("C:\\temp\\export.txt", "data")
        Return "ok"
    End Function
End Class
"""
    )
    analysis = run_analysis(root)
    flow = analysis.flows[0]
    assert flow.risk == "low_risk_write"
    assert flow.authenticated is True


def test_malformed_vbnet_sets_parse_error(tmp_path: Path):
    string_error = analyze(tmp_path, "Bad.vb", 'Public Class Bad\n    Public Sub X()\n        Dim s = "oops\n    End Sub\nEnd Class\n')
    assert string_error.module.parse_error is not None
    assert "unterminated string" in string_error.module.parse_error
    assert string_error.module.functions == []

    block_error = analyze(tmp_path, "BadBlock.vb", "Public Class Bad\n    Public Sub X()\n        Dim value = 1\nEnd Class\n")
    assert block_error.module.parse_error is not None
    assert "unterminated" in block_error.module.parse_error
    assert any(f.qualname.endswith("Bad.X") for f in block_error.module.functions)


def test_vbnet_portal_fixture_covers_the_scope():
    analysis = run_analysis(FIXTURES / "vbnet_portal")
    data = analysis.to_dict()
    assert data["summary"]["languages"] == {"vbnet": {"files": 5, "lines": 128}}
    assert {"aspnet-mvc", "aspnet-webforms", "vbnet"} <= set(data["summary"]["frameworks"])
    routes_found = {entry.name for entry in analysis.entry_points}
    assert {
        "GET /api/Orders/orders/{id}",
        "POST /api/Orders/orders",
        "POST /api/Orders/orders/{id}/refund",
        "GET /api/Orders/orders/export",
        "GET /api/Orders/orders/report",
        "GET /Pages/Orders.aspx",
        "POST /Pages/Orders.aspx",
        "POST /checkout",
    } == routes_found
    flows = {flow.entry_name: flow for flow in analysis.flows}
    assert flows["GET /api/Orders/orders/{id}"].risk == "read_only"
    assert flows["GET /api/Orders/orders/{id}"].authenticated is True
    assert flows["POST /api/Orders/orders"].risk == "low_risk_write"
    assert flows["POST /api/Orders/orders/{id}/refund"].risk == "high_risk"
    assert any(
        step.kind == "call" and step.function.endswith("PaymentGateway.Refund")
        for step in flows["POST /api/Orders/orders/{id}/refund"].steps
    )
    assert flows["GET /Pages/Orders.aspx"].risk == "read_only"
    assert flows["POST /Pages/Orders.aspx"].risk == "high_risk"
    assert flows["POST /checkout"].risk == "low_risk_write"
    assert flows["POST /checkout"].authenticated is False
    assert any("no authentication" in reason.text for reason in flows["POST /checkout"].reasons)
