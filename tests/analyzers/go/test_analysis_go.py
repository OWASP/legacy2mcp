from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import default_analyzers
from legacy2mcp.analysis.analyzers import go as go_analyzer
from legacy2mcp.analysis.analyzers.go.analyzer import GoAnalyzer, available
from legacy2mcp.analysis.graph.resolve import Resolver
from legacy2mcp.analysis.model import EntryPoint, Param
from legacy2mcp.analysis.pipeline import _locate_params, run_analysis
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile


def analyze(code: str, path: str = "shop/handler.go"):
    return GoAnalyzer().analyze(SourceFile(Path(path), path, "go"), code)


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_go_structure_and_static_receiver_resolution():
    service = analyze(
        """package shop
type RefundService struct{}
func (s *RefundService) ProcessRefund(id string) error { return nil }
""",
        "shop/service.go",
    ).module
    handler = analyze("""package shop
func RefundHandler() { service := &RefundService{}; service.ProcessRefund("x") }
""").module
    assert handler.name == "shop"
    assert service.classes[0].name == "RefundService"
    assert service.functions[0].qualname == "RefundService.ProcessRefund"
    assert handler.functions[0].calls == ["RefundService.ProcessRefund"]
    assert (
        Resolver([service, handler]).function(
            handler.functions[0].calls[0], handler, "RefundHandler"
        )
        == "shop/service.go::RefundService.ProcessRefund"
    )


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_receiver_types_are_scoped_to_their_own_methods():
    result = analyze("""package shop
type Alpha struct{}
type Beta struct{}
func (a *Alpha) Invoke() { a.Do(); h.Do() }
func (h *Beta) Other() {}
func (b *Beta) Do() {}
func (a *Alpha) Do() {}
""")
    invoke = next(
        function for function in result.module.functions if function.qualname == "Alpha.Invoke"
    )
    assert "Alpha.Do" in invoke.calls
    assert "h.Do" in invoke.calls
    assert "Beta.Do" not in invoke.calls


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_local_types_pair_names_and_values_and_respect_shadow_scopes():
    result = analyze("""package shop
type Alpha struct{}
type Beta struct{}
func (a *Alpha) Run() {}
func (b *Beta) Run() {}
func Handle(first, second *Alpha) {
    first.Run()
    second.Run()
    var left, right *Alpha
    left.Run()
    right.Run()
    one, two := &Alpha{}, &Beta{}
    one.Run()
    two.Run()
    outer := &Alpha{}
    {
        outer.Run()
        outer := &Beta{}
        outer.Run()
    }
    outer.Run()
}
func UnknownShadow() {
    outer := &Alpha{}
    {
        outer := makeUnknown()
        outer.Run()
    }
    outer.Run()
}
""")
    handle = next(function for function in result.module.functions if function.qualname == "Handle")
    assert set(handle.calls) == {"Alpha.Run", "Beta.Run"}
    assert [(param.name, param.type) for param in handle.params] == [
        ("first", "Alpha"),
        ("second", "Alpha"),
    ]
    shadowed = next(
        function for function in result.module.functions if function.qualname == "UnknownShadow"
    )
    assert "Alpha.Run" in shadowed.calls
    assert "outer.Run" in shadowed.calls


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_cobra_ast_handles_nested_fields_and_local_commands():
    result = analyze("""package shop
import "github.com/spf13/cobra"
func execute(cmd *cobra.Command, args []string) error { return nil }
func setup() {
    local := &cobra.Command{
        Use: "local",
        Short: "short command help",
        Long: "long command help",
        Args: cobra.ExactArgs(1),
        RunE: execute,
        Example: []string{`Use: "unrelated"`},
    }
    _ = local
}
""")
    command = next(entry for entry in result.entry_points if entry.framework == "cobra")
    assert command.name == "local"
    assert command.handler.endswith("::execute")
    assert command.line == 5
    assert "cobra" in result.frameworks
    assert (
        next(
            function for function in result.module.functions if function.qualname == "execute"
        ).docstring
        == "short command help"
    )


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_cobra_value_literal_is_discovered_and_marks_framework():
    result = analyze("""package shop
import "github.com/spf13/cobra"
func execute(cmd *cobra.Command, args []string) {}
func setup() {
    local := cobra.Command{Use: `value`, Run: execute}
    _ = local
}
""")
    command = next(entry for entry in result.entry_points if entry.framework == "cobra")
    assert command.name == "value"
    assert command.line == 5
    assert "cobra" in result.frameworks


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_cobra_method_value_handler_resolves_from_local_receiver_type(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "service.go").write_text("""package shop
type RefundService struct{}
func (s *RefundService) ProcessRefund(cmd *cobra.Command, args []string) error { return nil }
""")
    (tmp_path / "cli.go").write_text("""package shop
import "github.com/spf13/cobra"
func setup() {
    service := &RefundService{}
    root := &cobra.Command{Use: "refund", RunE: service.ProcessRefund}
    _ = root
}
""")
    analysis = run_analysis(tmp_path)
    command = next(entry for entry in analysis.entry_points if entry.framework == "cobra")
    assert command.handler.endswith("::RefundService.ProcessRefund")
    flow = next(flow for flow in analysis.flows if flow.entry_name == command.name)
    assert any(step.function.endswith("::RefundService.ProcessRefund") for step in flow.steps)


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_cobra_typed_receiver_with_unknown_method_stays_unresolved(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "cli.go").write_text("""package shop
import "github.com/spf13/cobra"
type RefundService struct{}
func (s *RefundService) ProcessRefund(cmd *cobra.Command, args []string) error { return nil }
func setup() {
    service := &RefundService{}
    root := &cobra.Command{Use: "refund", RunE: service.UnknownMethod}
    _ = root
}
""")
    analysis = run_analysis(tmp_path)
    command = next(entry for entry in analysis.entry_points if entry.framework == "cobra")
    flow = next(flow for flow in analysis.flows if flow.entry_name == command.name)
    assert command.handler == "RefundService.UnknownMethod"
    assert not flow.steps
    assert any("could not be resolved" in reason.text for reason in flow.reasons)


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_dynamic_cobra_handler_stays_unresolved(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "cli.go").write_text("""package shop
import "github.com/spf13/cobra"
func chooseHandler() func(*cobra.Command, []string) error { return nil }
func setup() {
    root := &cobra.Command{Use: "dynamic", RunE: chooseHandler()}
    _ = root
}
""")
    analysis = run_analysis(tmp_path)
    command = next(entry for entry in analysis.entry_points if entry.framework == "cobra")
    assert "chooseHandler()" in command.handler
    flow = next(flow for flow in analysis.flows if flow.entry_name == command.name)
    assert not flow.steps
    assert any("could not be resolved" in reason.text for reason in flow.reasons)


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_ambiguous_cobra_method_handler_stays_unresolved(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "service.go").write_text("""package shop
type RefundService struct{}
func (s *RefundService) ProcessRefund(cmd *cobra.Command, args []string) error { return nil }
""")
    (tmp_path / "cli.go").write_text("""package shop
import "github.com/spf13/cobra"
func setup() {
    service := &RefundService{}
    root := &cobra.Command{Use: "refund", RunE: service.ProcessRefund}
    _ = root
}
""")
    (tmp_path / "duplicate.go").write_text("""package shop
type RefundService struct{}
func (s *RefundService) ProcessRefund(cmd *cobra.Command, args []string) error { return nil }
""")
    analysis = run_analysis(tmp_path)
    command = next(entry for entry in analysis.entry_points if entry.framework == "cobra")
    flow = next(flow for flow in analysis.flows if flow.entry_name == command.name)
    assert command.handler == "RefundService.ProcessRefund"
    assert not flow.steps
    assert any("could not be resolved" in reason.text for reason in flow.reasons)


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_cobra_method_does_not_resolve_to_same_named_method_in_other_package(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "service.go").write_text("""package shop
type RefundService struct{}
func (s *RefundService) ExistingMethod() {}
""")
    (tmp_path / "cli.go").write_text("""package shop
import "github.com/spf13/cobra"
func setup() {
    service := &RefundService{}
    root := &cobra.Command{Use: "refund", RunE: service.UnknownMethod}
    _ = root
}
""")
    other = tmp_path / "other"
    other.mkdir()
    (other / "service.go").write_text("""package other
type RefundService struct{}
func (s *RefundService) UnknownMethod(cmd *cobra.Command, args []string) error { return nil }
""")
    analysis = run_analysis(tmp_path)
    command = next(entry for entry in analysis.entry_points if entry.framework == "cobra")
    flow = next(flow for flow in analysis.flows if flow.entry_name == command.name)
    assert command.handler == "RefundService.UnknownMethod"
    assert not flow.steps
    assert any("could not be resolved" in reason.text for reason in flow.reasons)


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_unrelated_do_charge_and_database_named_methods_are_not_side_effects():
    result = analyze("""package shop
type Worker struct{}
type PaymentService struct{}
func (w *Worker) Do() {}
func (w *Worker) Charge() {}
func (w *Worker) Refund() {}
func (w *Worker) Query() {}
func (w *Worker) Exec() {}
func (p *PaymentService) Charge() {}
func Handle() { worker := &Worker{}; worker.Do(); worker.Charge(); worker.Query(); worker.Exec() }
func PaymentOperation() { payment := &PaymentService{}; payment.Charge() }
""")
    unrelated = [
        function
        for function in result.module.functions
        if function.qualname
        in {"Worker.Do", "Worker.Charge", "Worker.Refund", "Worker.Query", "Worker.Exec", "Handle"}
    ]
    assert all(not function.side_effects for function in unrelated)
    payment_operation = next(
        function for function in result.module.functions if function.qualname == "PaymentOperation"
    )
    assert [(effect.kind, effect.op) for effect in payment_operation.side_effects] == [
        ("payment", "write")
    ]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_untyped_handlefunc_receiver_does_not_create_net_http_route():
    result = analyze("""package shop
func routes(server *ApplicationServer) { server.HandleFunc("/not-http", Handle) }
func Handle() {}
""")
    assert not result.entry_points


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_unrelated_get_group_and_use_methods_are_not_gin_operations():
    result = analyze("""package shop
type Application struct{}
func (a *Application) GET(path string, handler any) {}
func (a *Application) Group(path string) *Application { return a }
func (a *Application) Use(middleware ...any) {}
func Handle() {}
func routes(app *Application) {
    app.GET("/not-gin", Handle)
    child := app.Group("/still-not-gin")
    child.Use(Handle)
    child.GET("/also-not-gin", Handle)
}
""")
    assert not result.entry_points
    assert "gin" not in result.frameworks


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_real_net_http_calls_and_sql_receiver_remain_detected():
    result = analyze("""package shop
import "database/sql"
import "net/http"
var db *sql.DB
func Handle() { db.Query("SELECT * FROM orders"); db.Exec("UPDATE orders SET active = 1"); http.Get("https://example.test"); client := &http.Client{}; client.Do(nil) }
""")
    handle = next(function for function in result.module.functions if function.qualname == "Handle")
    assert {(effect.kind, effect.op) for effect in handle.side_effects} == {
        ("db", "read"),
        ("db", "write"),
        ("http_out", "read"),
        ("http_out", "write"),
    }


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_database_sql_effects_follow_literal_sql_and_context_argument_positions():
    result = analyze("""package shop
import "context"
import "database/sql"
var db *sql.DB
func Handle(ctx context.Context, query string) {
    db.Exec("DELETE FROM orders")
    db.QueryRow("INSERT INTO orders (status) VALUES ('new') RETURNING id")
    db.ExecContext(ctx, "UPDATE orders SET status = 'old'")
    db.QueryRowContext(ctx, "SELECT id FROM orders")
    db.Exec(query)
}
""")
    handle = next(function for function in result.module.functions if function.qualname == "Handle")
    assert [(effect.kind, effect.op, effect.detail, effect.verb) for effect in handle.side_effects] == [
        ("db", "write", "orders", "DELETE"),
        ("db", "write", "orders", "INSERT"),
        ("db", "write", "orders", "UPDATE"),
        ("db", "read", "orders", "SELECT"),
        ("db", "unknown", "", "Exec"),
    ]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_go_delete_sql_makes_gin_flow_high_risk(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "handler.go").write_text("""package shop
import (
    "database/sql"
    "github.com/gin-gonic/gin"
)
var db *sql.DB
func purge(c *gin.Context) {
    db.Exec("DELETE FROM orders")
    c.JSON(200, nil)
}
func routes(r *gin.Engine) { r.POST("/purge", purge) }
""")
    analysis = run_analysis(tmp_path)
    entry = next(entry for entry in analysis.entry_points if entry.name == "POST /purge")
    flow = next(flow for flow in analysis.flows if flow.entry_name == entry.name)
    effect = next(
        effect
        for module in analysis.modules
        for function in module.functions
        for effect in function.side_effects
    )
    assert (effect.kind, effect.op, effect.detail, effect.verb) == ("db", "write", "orders", "DELETE")
    assert flow.risk == "high_risk"


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_http_request_construction_is_not_io_but_real_http_calls_are():
    result = analyze("""package shop
import "net/http"
type App struct{}
func (a *App) Do() {}
func (a *App) Get() {}
func (a *App) Post() {}
func Handle() {
    http.NewRequest("GET", "/", nil)
    http.NewRequestWithContext(ctx, "GET", "/", nil)
    client := &http.Client{}
    client.Do(nil)
    http.Get("https://example.test")
    http.Post("https://example.test", "text/plain", nil)
    app := &App{}
    app.Do()
    app.Get()
    app.Post()
}
""")
    handle = next(function for function in result.module.functions if function.qualname == "Handle")
    assert [
        (effect.kind, effect.op, effect.call.rsplit(".", 1)[-1]) for effect in handle.side_effects
    ] == [("http_out", "write", "Do"), ("http_out", "read", "Get"), ("http_out", "write", "Post")]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_net_http_request_inputs_require_verified_request_parameter(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "routes.go").write_text("""package shop
import (
    "encoding/json"
    "net/http"
)
func GetUser(w http.ResponseWriter, r *http.Request) {
    _ = r.PathValue("id")
    _ = r.URL.Query().Get("search")
    _ = r.FormValue("name")
    _ = r.PostFormValue("email")
    _ = r.Header.Get("Authorization")
    json.NewDecoder(r.Body).Decode(nil)
}
type ApplicationRequest struct{}
func (r *ApplicationRequest) PathValue(name string) string { return name }
func (r *ApplicationRequest) FormValue(name string) string { return name }
func (r *ApplicationRequest) Get(name string) string { return name }
func Fake(app *ApplicationRequest) {
    app.PathValue("fake")
    app.FormValue("fake")
    app.Get("fake")
}
func routes(mux *http.ServeMux) {
        mux.HandleFunc("POST /users/{id}", GetUser)
    mux.HandleFunc("/fake", Fake)
}
""")
    analysis = run_analysis(tmp_path)
    routes = {entry.name: entry for entry in analysis.entry_points}
    user = routes["POST /users/{id}"]
    assert {(param.name, param.location) for param in user.params} == {
        ("id", "path"),
        ("search", "query"),
        ("name", "form"),
        ("email", "form"),
        ("Authorization", "header"),
        ("body", "body"),
    }
    fake_params = routes["HTTP /fake"].params
    assert not any(
        param.name == "fake" or param.location in {"path", "query", "form", "header"}
        for param in fake_params
    )


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
@pytest.mark.parametrize(
    ("imports", "body_code", "has_body"),
    [
        ('json "encoding/json"', "json.NewDecoder(r.Body).Decode(nil)", True),
        ('"encoding/json"', "_ = json.NewDecoder(r.Body)", False),
        ('json "example.com/custom/json"', "json.NewDecoder(r.Body).Decode(nil)", False),
    ],
)
def test_json_request_body_requires_exact_decoder_decode_use(
    tmp_path, imports, body_code, has_body
):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "routes.go").write_text(f"""package shop
import (
    "net/http"
    {imports}
)
func Handle(w http.ResponseWriter, r *http.Request) {{ {body_code} }}
func routes(mux *http.ServeMux) {{ mux.HandleFunc("POST /", Handle) }}
""")
    analysis = run_analysis(tmp_path)
    route = next(entry for entry in analysis.entry_points if entry.name == "POST /")
    assert (
        any(param.name == "body" and param.location == "body" for param in route.params) is has_body
    )


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_package_level_gin_and_serve_mux_constructor_types(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "routes.go").write_text("""package shop
import (
    "github.com/gin-gonic/gin"
    "net/http"
)
var ginRouter = gin.Default()
var mux = http.NewServeMux()
func Handle() {}
func routes() {
    ginRouter.GET("/gin", Handle)
    mux.HandleFunc("CONNECT /connect", Handle)
    mux.HandleFunc("TRACE /trace", Handle)
    mux.HandleFunc("/plain", Handle)
}
""")
    analysis = run_analysis(tmp_path)
    routes = {entry.name: entry for entry in analysis.entry_points}
    assert set(routes) == {"GET /gin", "CONNECT /connect", "TRACE /trace", "HTTP /plain"}
    assert routes["CONNECT /connect"].method == "CONNECT"
    assert routes["TRACE /trace"].method == "TRACE"
    assert routes["HTTP /plain"].path == "/plain"


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_nested_function_literal_calls_are_only_counted_when_invoked():
    result = analyze("""package shop
import "net/http"
func Handle() {
    unused := func() { http.Get("https://unused.test") }
    _ = unused
    defer func() { http.Post("https://deferred.test", "text/plain", nil) }()
    func() { http.Get("https://invoked.test") }()
}
""")
    handle = next(function for function in result.module.functions if function.qualname == "Handle")
    assert [(effect.op, effect.detail) for effect in handle.side_effects] == [
        ("read", "https://invoked.test")
    ]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_refund_status_and_payment_intent_lookups_are_not_payment_writes():
    result = analyze("""package shop
type RefundService struct{}
type PaymentService struct{}
func (s *RefundService) GetRefundStatus() {}
func (s *RefundService) ListRefunds() {}
func (s *PaymentService) FindPaymentIntent() {}
func Handle() {
    refund := &RefundService{}
    payment := &PaymentService{}
    refund.GetRefundStatus()
    refund.ListRefunds()
    payment.FindPaymentIntent()
}
""")
    handle = next(function for function in result.module.functions if function.qualname == "Handle")
    assert not any(effect.kind == "payment" for effect in handle.side_effects)


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_switch_and_select_clause_bindings_do_not_leak_across_clauses():
    result = analyze("""package shop
type Alpha struct{}
type Beta struct{}
func (a *Alpha) Run() {}
func (b *Beta) Run() {}
func Handle(mode int, ch chan int) {
    switch mode {
    case 0:
        local := &Alpha{}
        local.Run()
    case 1:
        local.Run()
        local := &Beta{}
        local.Run()
    }
    select {
    case ch <- mode:
        selected := &Alpha{}
        selected.Run()
    case <-ch:
        selected.Run()
        selected := &Beta{}
        selected.Run()
    }
}
""")
    handle = next(function for function in result.module.functions if function.qualname == "Handle")
    assert handle.calls.count("Alpha.Run") == 1
    assert handle.calls.count("Beta.Run") == 1
    assert "local.Run" in handle.calls
    assert "selected.Run" in handle.calls


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_custom_parameter_types_ending_in_request_or_context_are_kept():
    result = analyze("""package shop
type OrderRequest struct{}
type SessionContext struct{}
func Process(request OrderRequest, context SessionContext) {}
""")
    process = next(
        function for function in result.module.functions if function.qualname == "Process"
    )
    assert [(param.name, param.type) for param in process.params] == [
        ("request", "OrderRequest"),
        ("context", "SessionContext"),
    ]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_framework_package_aliases_do_not_hide_custom_context_or_request_types():
    gin_alias = analyze("""package shop
import gin "example.com/custom/gin"
func Handle(context gin.Context) {}
""")
    http_alias = analyze("""package shop
import http "example.com/custom/http"
func Handle(request http.Request, writer http.ResponseWriter) {}
""")
    assert [(param.name, param.type) for param in gin_alias.module.functions[0].params] == [
        ("context", "gin.Context")
    ]
    assert [(param.name, param.type) for param in http_alias.module.functions[0].params] == [
        ("request", "http.Request"),
        ("writer", "http.ResponseWriter"),
    ]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_actual_gin_and_net_http_plumbing_parameters_are_filtered():
    result = analyze("""package shop
import "github.com/gin-gonic/gin"
import "net/http"
func Handle(c *gin.Context, w http.ResponseWriter, r *http.Request, id string) {}
""")
    assert [(param.name, param.type) for param in result.module.functions[0].params] == [
        ("id", "string")
    ]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_gin_routes_normalize_params_and_parse_errors_are_isolated():
    result = analyze("""package shop
import "github.com/gin-gonic/gin"
func GetOrder(c *gin.Context) { c.Param("id") }
func routes(r *gin.Engine) { api := r.Group("/api"); orders := api.Group("/orders"); orders.GET("/:id", GetOrder) }
""")
    assert result.entry_points[0].path == "/api/orders/{id}"
    assert result.entry_points[0].params[0].name == "id"
    broken = analyze("package shop\nfunc broken( {\n", "shop/broken.go")
    good = analyze("package shop\nfunc fine() {}", "shop/good.go")
    assert broken.module.parse_error
    assert good.module.functions[0].qualname == "fine"


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_gin_constructor_receiver_registers_route():
    result = analyze("""package shop
import "github.com/gin-gonic/gin"
func Handle() {}
func routes() {
    router := gin.Default()
    router.GET("/items", Handle)
}
""")
    assert [(entry.framework, entry.path) for entry in result.entry_points] == [("gin", "/items")]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_gin_sibling_nested_and_root_paths_keep_independent_prefixes_and_middleware(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "routes.go").write_text("""package shop
import "github.com/gin-gonic/gin"
func globalAuth(c *gin.Context) {}
func apiAuth(c *gin.Context) {}
func Handle(c *gin.Context) {}
func routes(root *gin.Engine) {
    root.Use(globalAuth)
    api := root.Group("/api")
    api.Use(apiAuth)
    v1 := api.Group("/v1")
    admin := root.Group("/admin")
    v1.GET("/items", Handle)
    api.GET("/items", Handle)
    admin.GET("/users", Handle)
    root.GET("/health", Handle)
}
""")
    analysis = run_analysis(tmp_path)
    routes = {entry.name: entry for entry in analysis.entry_points}
    assert set(routes) == {"GET /api/v1/items", "GET /api/items", "GET /admin/users", "GET /health"}
    assert "globalAuth" in routes["GET /api/v1/items"].middleware
    assert "apiAuth" in routes["GET /api/v1/items"].middleware
    assert "apiAuth" in routes["GET /api/items"].middleware
    assert "apiAuth" not in routes["GET /admin/users"].middleware
    assert "globalAuth" in routes["GET /admin/users"].middleware
    assert "globalAuth" in routes["GET /health"].middleware


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_non_gin_methods_named_like_gin_inputs_do_not_create_http_params(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "routes.go").write_text("""package shop
import "github.com/gin-gonic/gin"
type ApplicationContext struct{}
func (c *ApplicationContext) Query(name string) string { return name }
func (c *ApplicationContext) Param(name string) string { return name }
func (c *ApplicationContext) ShouldBindJSON(value any) error { return nil }
func Handle() {
    c := &ApplicationContext{}
    c.Query("q")
    c.Param("id")
    c.ShouldBindJSON(nil)
}
func routes(root *gin.Engine) { root.GET("/items", Handle) }
""")
    analysis = run_analysis(tmp_path)
    route = next(entry for entry in analysis.entry_points if entry.name == "GET /items")
    assert route.params == []


def test_go_is_optional_and_walked():
    assert LANGUAGE_BY_EXT[".go"] == "go"
    assert available() == any(type(a).__name__ == "GoAnalyzer" for a in default_analyzers())


def test_go_is_unavailable_without_tree_sitter_go(monkeypatch):
    monkeypatch.setattr(go_analyzer, "tree_sitter_go", None)
    assert not go_analyzer.available()
    assert all(type(analyzer).__name__ != "GoAnalyzer" for analyzer in default_analyzers())


def test_non_gin_get_filters_body_and_form_params_in_shared_pipeline():
    entry = EntryPoint(
        "http_route",
        "net/http",
        "handlers.go::Get",
        "handlers.go",
        1,
        "GET /items",
        "GET",
        "/items",
        [
            Param("payload", location="body"),
            Param("upload", location="form"),
            Param("page", location="query"),
        ],
    )
    located = _locate_params(entry)
    assert [(param.name, param.location) for param in located.params] == [("page", "query")]


def test_locate_params_keeps_duplicate_non_gin_inputs():
    entry = EntryPoint(
        "http_route", "flask", "handlers.py::get_items", "handlers.py", 1,
        "GET /items", "GET", "/items",
        [Param("page", type="int", location="query"), Param("page", location="query")],
    )

    located = _locate_params(entry)

    assert [(param.name, param.type) for param in located.params] == [("page", "int"), ("page", None)]


def test_gin_locate_params_merges_duplicates_and_keeps_path_required():
    entry = EntryPoint(
        "http_route", "gin", "handlers.go::GetItem", "handlers.go", 1,
        "GET /items/{id}", "GET", "/items/{id}",
        [
            Param("id", type="string", required=False),
            Param("page", type="int", required=False, location="query"),
            Param("page", location="query"),
        ],
    )

    located = _locate_params(entry)

    assert [(param.name, param.type, param.required, param.location) for param in located.params] == [
        ("id", "string", True, "path"),
        ("page", "int", True, "query"),
    ]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_gin_get_keeps_handler_extracted_body_and_form_params(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "routes.go").write_text("""package shop
import "github.com/gin-gonic/gin"
func GetItems(c *gin.Context) { c.ShouldBindJSON(&struct{}{}); c.PostForm("upload") }
func routes(r *gin.Engine) { r.GET("/items", GetItems) }
""")
    analysis = run_analysis(tmp_path)
    route = next(entry for entry in analysis.entry_points if entry.name == "GET /items")
    assert {(param.name, param.location) for param in route.params} >= {
        ("body", "body"),
        ("upload", "form"),
    }


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_request_inputs_ignore_comments_and_unrelated_string_literals():
    result = analyze("""package shop
import "github.com/gin-gonic/gin"
func Handle(c *gin.Context) {
    _ = c.Query("page")
    _ = "c.Param(\\\"fake\\\")"
    // c.GetHeader("comment")
}
func routes(r *gin.Engine) { r.GET("/items", Handle) }
""")
    assert [(param.name, param.location) for param in result.entry_points[0].params] == [
        ("page", "query")
    ]


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_nested_gin_group_inherits_parent_auth_middleware(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "routes.go").write_text("""package shop
import "github.com/gin-gonic/gin"
func auth(c *gin.Context) {}
func List(c *gin.Context) {}
func routes(r *gin.Engine) {
    parent := r.Group("/api")
    parent.Use(auth)
    nested := parent.Group("/v1")
    nested.GET("/items", List)
}
""")
    analysis = run_analysis(tmp_path)
    route = next(entry for entry in analysis.entry_points if entry.name == "GET /api/v1/items")
    assert "auth" in route.middleware


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_gin_method_handler_resolves_typed_receiver_through_pipeline(tmp_path):
    (tmp_path / "go.mod").write_text("module shop\n\ngo 1.22\n")
    (tmp_path / "routes.go").write_text("""package shop
import "github.com/gin-gonic/gin"
type OrderHandler struct{}
func (h *OrderHandler) GetOrders(c *gin.Context) { c.Param("id"); h.Load() }
func (h *OrderHandler) Load() { db.Exec("write") }
func routes(r *gin.Engine) { h := &OrderHandler{}; r.GET("/orders/:id", h.GetOrders) }
""")
    analysis = run_analysis(tmp_path)
    route = next(e for e in analysis.entry_points if e.name == "GET /orders/{id}")
    assert route.handler.endswith("::OrderHandler.GetOrders")
    param = next(p for p in route.params if p.name == "id" and p.location == "path")
    assert param.required is True
    flow = next(f for f in analysis.flows if f.entry_name == route.name)
    assert any(step.function.endswith("::OrderHandler.Load") for step in flow.steps)


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
@pytest.mark.parametrize(
    ("declaration", "handler", "line"),
    [
        ("var root cobra.Command = cobra.Command{Use: `root`, RunE: Execute}", "Execute", 4),
        (
            "func setup() {\n root := &cobra.Command{Use: `root`, Run: Execute}\n _ = root\n}",
            "Execute",
            5,
        ),
    ],
)
def test_cobra_declaration_line_attribution(declaration, handler, line):
    result = analyze(f"""package shop
import "github.com/spf13/cobra"

{declaration}
func Execute(cmd *cobra.Command, args []string) {{}}
""")
    entry = next(
        e
        for e in result.entry_points
        if e.framework == "cobra" and e.handler.endswith(f"::{handler}")
    )
    assert entry.line == line


@pytest.mark.skipif(not available(), reason="tree-sitter-go extra is not installed")
def test_go_fixture_pipeline_routes_cobra_parameters_and_service_risk():
    root = Path(__file__).parents[2] / "fixtures" / "analyze" / "go_service"
    analysis = run_analysis(root)
    entries = {e.name: e for e in analysis.entry_points}
    refund = entries["POST /api/v1/orders/{id}/refund"]
    assert "auth" in refund.middleware
    assert {p.name for p in refund.params} >= {"id", "X-Request"}
    orders = entries["GET /api/v1/orders"]
    assert {(p.name, p.location) for p in orders.params} >= {
        ("page", "query"),
        ("limit", "query"),
        ("body", "body"),
    }
    update = entries["POST /open"]
    assert {p.location for p in update.params} >= {"form"}
    assert not update.middleware
    assert any(e.framework == "net/http" for e in analysis.entry_points)
    assert any(e.framework == "cobra" and e.name == "refund" for e in analysis.entry_points)
    assert "cobra" in analysis.summary.frameworks
    flow = next(f for f in analysis.flows if f.entry_name == refund.name)
    assert flow.risk == "high_risk"
    assert any("Refund" in step.function for step in flow.steps)
    open_flow = next(f for f in analysis.flows if f.entry_name == update.name)
    assert open_flow.authenticated is False
    assert open_flow.risk == "low_risk_write"
    assert any(m.path.endswith("broken.go") and m.parse_error for m in analysis.modules)
