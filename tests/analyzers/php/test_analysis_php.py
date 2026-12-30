from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers.php import analyzer as php
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT

pytestmark = pytest.mark.skipif(not php.available(), reason="tree-sitter-php optional dependency is not installed")

FIXTURES = Path(__file__).parents[2] / "fixtures" / "analyze"

ORDER = r"""<?php
namespace App;
use Illuminate\Database\Eloquent\Model;
class Order extends Model {
    public function items() { return $this->hasMany(Item::class); }
    public function scopeOpen($query) { return $query->where('status', 'open'); }
    public function scopePurge($query) { return $query->delete(); }
}
class Item extends Model {}
"""
SERVICE = r"""<?php
namespace App;
interface Runs { public function run(); }
class Service implements Runs {
    public function run() { Order::find(1)->delete(); }
    public function look() { return Order::all(); }
    public static function wipe() { Order::truncate(); }
}
abstract class Template {
    public function start() { return $this->step(); }
    abstract protected function step();
}
class Real extends Template { protected function step() { Order::query()->delete(); } }
"""
USES = r"""<?php
use App\{Order, Service, Runs, Template, Real};
use Illuminate\Http\Request;
use Illuminate\Support\Facades\{Artisan, Auth, Bus, Cache, DB, Hash, Http, Mail, Queue, Route, Storage};
"""


def analyze(tmp_path: Path, files: dict[str, str]):
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return run_analysis(tmp_path)


def route(tmp_path: Path, body: str):
    """The flow of one GET route whose closure runs `body`."""
    text = f"{USES}Route::get('/x', function (Request $request, Service $service, Runs $runs, $unknown) {{\n{body}\n}});"
    analysis = analyze(tmp_path, {"app/Order.php": ORDER, "app/Service.php": SERVICE, "routes/web.php": text})
    [flow] = [f for f in analysis.flows if f.entry_name == "GET /x"]
    return flow


def routes(analysis) -> dict[str, str]:
    return {e.name: e.handler for e in analysis.entry_points if e.kind == "http_route"}


def effects(analysis) -> set[tuple[str, str, str, str]]:
    return {(e.kind, e.op, e.detail, e.verb) for m in analysis.modules for f in m.functions for e in f.side_effects}


def test_php_extension_is_walked():
    assert LANGUAGE_BY_EXT[".php"] == "php"
    assert isinstance(php.available(), bool)


# -- Laravel routes -------------------------------------------------------------

CONTROLLER = r"""<?php
namespace App\Http\Controllers;
use Illuminate\Routing\Controller;
class PhotoController extends Controller {
    public function __construct() { $this->middleware('auth')->except(['index', 'show']); }
    public function index() {} public function create() {} public function store() {} public function show() {}
    public function edit() {} public function update() {} public function destroy() {}
    public function __invoke() {}
}
"""


def test_laravel_handler_forms_resolve_to_the_same_method(tmp_path: Path):
    analysis = analyze(tmp_path, {"app/PhotoController.php": CONTROLLER, "routes/web.php": r"""<?php
use App\Http\Controllers\PhotoController;
use Illuminate\Support\Facades\Route;
Route::get('/array', [PhotoController::class, 'index']);
Route::post('/string', 'PhotoController@index');
Route::put('/uses', ['uses' => 'PhotoController@index', 'middleware' => 'auth']);
Route::patch('/invoke', PhotoController::class);
Route::match(['get', 'post'], '/match', fn () => 1);
Route::any('/any', fn () => 1);
"""})
    index = "app/PhotoController.php::PhotoController.index"
    assert routes(analysis) == {
        "GET /array": index, "POST /string": index, "PUT /uses": index,
        "PATCH /invoke": "app/PhotoController.php::PhotoController.__invoke",
        "GET /match": "routes/web.php::<GET /match>", "POST /match": "routes/web.php::<GET /match>",
        "ANY /any": "routes/web.php::<ANY /any>",
    }


def test_groups_add_prefix_and_middleware(tmp_path: Path):
    analysis = analyze(tmp_path, {"routes/web.php": r"""<?php
use Illuminate\Support\Facades\Route;
Route::prefix('admin')->middleware(['auth', 'throttle:login'])->group(function () {
    Route::get('/a', fn () => 1);
    Route::group(['prefix' => 'deep', 'middleware' => 'verified'], function () {
        Route::get('/b/{post:slug}', fn () => 1)->withoutMiddleware('auth');
    });
});
Route::get('/c', fn () => 1)->middleware('auth:sanctum');
Route::get('/d', fn () => 1)->middleware('throttle:login');
Route::get("/e/$tenant", fn () => 1);
"""})
    found = {f.entry_name: (f.middleware, f.authenticated) for f in analysis.flows}
    assert found == {
        "GET /admin/a": (["auth", "throttle"], True),
        "GET /admin/deep/b/{post}": (["throttle", "verified"], False),
        "GET /c": (["auth:sanctum"], True),
        "GET /d": (["throttle"], False),  # `throttle:login` limits requests; it checks nobody
        "GET /e/<dynamic>": ([], False),
    }
    assert not next(t for t in analysis.tools if "<dynamic>" in t.path).exposable


def test_resource_expands_to_the_standard_actions(tmp_path: Path):
    analysis = analyze(tmp_path, {"app/PhotoController.php": CONTROLLER, "routes/web.php": r"""<?php
use App\Http\Controllers\PhotoController;
use Illuminate\Support\Facades\Route;
Route::resource('photos', PhotoController::class);
Route::apiResource('categories', PhotoController::class);
Route::resource('photos.comments', PhotoController::class)->only(['index']);
"""})
    actions = {name: handler.rpartition(".")[2] for name, handler in routes(analysis).items()}
    assert actions == {
        "GET /photos": "index", "GET /photos/create": "create", "POST /photos": "store",
        "GET /photos/{photo}": "show", "GET /photos/{photo}/edit": "edit", "PUT /photos/{photo}": "update",
        "DELETE /photos/{photo}": "destroy",
        "GET /categories": "index", "POST /categories": "store", "GET /categories/{category}": "show",
        "PUT /categories/{category}": "update", "DELETE /categories/{category}": "destroy",
        "GET /photos/{photo}/comments": "index",
    }
    # `$this->middleware('auth')->except(['index', 'show'])` in the constructor
    signed_in = {f.entry_name: f.authenticated for f in analysis.flows}
    assert signed_in["GET /photos"] is False and signed_in["GET /photos/{photo}"] is False
    assert signed_in["POST /photos"] is True and signed_in["DELETE /photos/{photo}"] is True


@pytest.mark.parametrize("loader", [
    {"app/Providers/RouteServiceProvider.php": r"""<?php
namespace App\Providers;
use Illuminate\Support\Facades\Route;
class RouteServiceProvider {
    public function map() {
        Route::prefix('api')->middleware(['api', 'auth:api'])->group(base_path('routes/api.php'));
    }
}"""},
    {"routes/web.php": r"""<?php
use Illuminate\Support\Facades\Route;
Route::middleware('auth')->prefix('api')->group(function () { require __DIR__.'/api.php'; });"""},
])
def test_route_file_loaded_in_a_group_gets_its_prefix_and_middleware(tmp_path: Path, loader):
    text = "<?php\nuse Illuminate\\Support\\Facades\\Route;\nRoute::get('/x', fn () => 1);"
    [flow] = analyze(tmp_path, {**loader, "routes/api.php": text}).flows
    assert (flow.entry_name, flow.authenticated) == ("GET /api/x", True)


def test_commands_and_the_scheduler(tmp_path: Path):
    analysis = analyze(tmp_path, {
        "app/Purge.php": r"""<?php
namespace App;
use Illuminate\Console\Command;
use Illuminate\Support\Facades\DB;
class Purge extends Command {
    protected $signature = 'orders:purge {store} {tag?} {--days=30 : How old}';
    public function handle() { DB::delete('DELETE FROM orders'); }
}""",
        "app/Sync.php": r"""<?php
namespace App;
class Sync { public function handle() { file_get_contents('https://stock.example.com/all'); } }""",
        "app/Console/Kernel.php": r"""<?php
namespace App\Console;
use App\Sync;
use Illuminate\Console\Scheduling\Schedule;
class Kernel {
    protected function schedule(Schedule $schedule) {
        $schedule->command('orders:purge --days=9')->dailyAt('02:00');
        $schedule->job(new Sync)->hourly();
        $schedule->command('missing:command');
    }
}"""})
    found = {f.entry_name: (f.entry_kind, f.handler, f.risk) for f in analysis.flows}
    purge = "app/Purge.php::Purge.handle"
    assert found == {
        "artisan orders:purge": ("cli_command", purge, "high_risk"),
        "job orders:purge --days=9 (dailyAt 02:00)": ("scheduled_job", purge, "high_risk"),
        "job Sync (hourly)": ("scheduled_job", "app/Sync.php::Sync.handle", "read_only"),
        "job missing:command": ("scheduled_job", "missing:command", "low_risk_write"),
    }
    [command] = [e for e in analysis.entry_points if e.kind == "cli_command"]
    assert [(p.name, p.required) for p in command.params] == [("store", True), ("tag", False), ("--days", False)]


# -- Symfony ----------------------------------------------------------------------


def test_symfony_attributes(tmp_path: Path):
    analysis = analyze(tmp_path, {"src/OrderController.php": r"""<?php
namespace App\Controller;
use App\Entity\Order;
use Doctrine\ORM\EntityManagerInterface;
use Symfony\Bundle\FrameworkBundle\Controller\AbstractController;
use Symfony\Component\HttpFoundation\Request;
use Symfony\Component\Routing\Attribute\Route;
use Symfony\Component\Security\Http\Attribute\IsGranted;

#[Route('/orders', name: 'order_')]
class OrderController extends AbstractController {
    public function __construct(private EntityManagerInterface $em) {}

    #[Route('/', methods: ['GET'])]
    public function list(Request $request) {
        $page = $request->query->get('page');
        return $this->json($this->em->getRepository(Order::class)->findBy([], null, 10, $page));
    }

    #[Route('/{id<\d+>}', methods: 'DELETE')]
    #[IsGranted('ROLE_ADMIN')]
    public function remove(Order $order) { $this->em->remove($order); $this->em->flush(); }

    #[Route(path: '/{id}/name', methods: [Request::METHOD_POST])]
    #[IsGranted('PUBLIC_ACCESS')]
    public function rename() { $this->em->flush(); }

    #[Route('/any')]
    public function any() { return $this->render('x.html.twig'); }
}
"""})
    found = {f.entry_name: (f.risk, f.authenticated) for f in analysis.flows}
    assert found == {
        "GET /orders": ("read_only", False),
        "DELETE /orders/{id}": ("high_risk", True),
        "POST /orders/{id}/name": ("low_risk_write", False),
        "ANY /orders/any": ("read_only", False),
    }
    listing = next(e for e in analysis.entry_points if e.name == "GET /orders")
    assert [(p.name, p.location) for p in listing.params] == [("page", "query")]
    assert ("db", "write", "Order", "remove") in effects(analysis)


def test_symfony_annotations_and_invokable_controller(tmp_path: Path):
    analysis = analyze(tmp_path, {"src/Old.php": r"""<?php
namespace App\Controller;
use Symfony\Component\Routing\Annotation\Route;
/** @Route("/old") */
class Old {
    /**
     * Send the report.
     * @Route("/send/{id}", name="send", methods={"POST"})
     * @IsGranted("ROLE_ADMIN")
     */
    public function send() { mail('a@example.com', 'b', 'c'); }
}
""", "src/Ping.php": r"""<?php
namespace App\Controller;
use Symfony\Component\Routing\Attribute\Route;
#[Route('/ping', methods: ['GET'])]
class Ping { public function __invoke() { return 1; } }
"""})
    send, ping = sorted(analysis.flows, key=lambda f: f.entry_name, reverse=True)
    assert (send.entry_name, send.name, send.risk, send.authenticated) == \
        ("POST /old/send/{id}", "Send the report", "high_risk", True)
    assert (ping.entry_name, ping.handler, ping.risk) == ("GET /ping", "src/Ping.php::Ping.__invoke", "read_only")
    assert next(e.line for e in analysis.entry_points if e.name == send.entry_name) == 8


# -- plain pages --------------------------------------------------------------------


def test_plain_pages(tmp_path: Path):
    analysis = analyze(tmp_path, {
        "admin/list.php": "<h1>x</h1><?php $id = $_GET['id']; $q = $_GET['q'] ?? ''; ?>",
        "save.php": "<?php if (isset($_POST['name'])) { $n = $_POST['name']; } echo $_GET['tab'];",
        "either.php": "<?php echo $_REQUEST['a'];",
        "filter.php": "<?php $e = filter_input(INPUT_POST, 'email');",
        "library.php": "<?php function field() { return $_POST['x']; } class Form { function get() { return $_GET['y']; } }",
        "view.blade.php": "<?php echo $_GET['q']; ?>",
        "none.php": "<?php echo 1;",
    })
    found = {e.name: [(p.name, p.location, p.required) for p in e.params] for e in analysis.entry_points}
    assert found == {
        "GET /admin/list.php": [("id", "query", True), ("q", "query", False)],
        "POST /save.php": [("name", "form", False), ("tab", "query", True)],
        "GET /either.php": [("a", "query", True)],
        "POST /filter.php": [("email", "form", False)],
    }


def test_included_file_is_not_followed_so_the_page_is_unverified(tmp_path: Path):
    analysis = analyze(tmp_path, {
        "a.php": "<?php\nrequire 'db.php';\necho $_GET['a'];",
        "b.php": "<?php\nrequire __DIR__ . '/vendor/autoload.php';\necho $_GET['a'];",
    })
    a, b = analysis.flows
    assert (a.risk, a.reasons[0].text, a.reasons[0].where) == \
        ("low_risk_write", "includes db.php, which is not followed; its effects are unverified", "a.php:2")
    assert b.risk == "read_only"


# -- side effects -------------------------------------------------------------------


@pytest.mark.parametrize("code, expected", [
    ("$p = new PDO('x'); $p->query('SELECT * FROM orders');", ("db", "read", "orders", "SELECT")),
    ("$p = new PDO('x'); $p->prepare(\"DELETE FROM orders WHERE id = $id\")->execute();", ("db", "write", "orders", "DELETE")),
    ("$m = new mysqli('x'); $m->query('INSERT INTO logs VALUES (1)');", ("db", "write", "logs", "INSERT")),
    ("mysqli_query($c, 'UPDATE users SET a = 1');", ("db", "write", "users", "UPDATE")),
    ("mysql_query('SELECT * FROM users');", ("db", "read", "users", "SELECT")),
    ("mysql_query($sql);", ("db", "unknown", "", "mysql_query")),
    ("$sql = 'SELECT * FROM a'; if ($x) { $sql = 'DELETE FROM b'; } mysql_query($sql);", ("db", "write", "b", "DELETE")),
    ("$sql = 'UPDATE a'; $sql .= ' SET b = 1'; mysql_query($sql);", ("db", "write", "a", "UPDATE")),
    ("mysql_query(sprintf('DELETE FROM %s', $t));", ("db", "write", "DELETE", "DELETE")),
    ("Order::create([]);", ("db", "write", "Order", "create")),
    ("$o = new Order; $o->save();", ("db", "write", "Order", "save")),
    ("Order::where('a', 1)->get();", ("db", "read", "Order", "get")),
    ("Order::find(1)->forceDelete();", ("db", "write", "Order", "delete")),
    ("DB::table('orders')->where('a', 1)->update([]);", ("db", "write", "orders", "update")),
    ("DB::statement('TRUNCATE orders');", ("db", "write", "TRUNCATE", "TRUNCATE")),
    ("Cache::forget('a');", ("db", "write", "cache", "write")),
    ("(new \\GuzzleHttp\\Client)->get('https://a.example/x');", ("http_out", "read", "https://a.example/x", "get")),
    ("(new \\GuzzleHttp\\Client(['base_uri' => 'https://a.example']))->post('/x');", ("http_out", "write", "https://a.example", "post")),
    ("(new \\GuzzleHttp\\Client)->request($m, 'https://a.example');", ("http_out", "unknown", "https://a.example", "request")),
    ("Http::withToken('t')->post('https://a.example/x');", ("http_out", "write", "https://a.example/x", "post")),
    ("$c = curl_init('https://a.example'); curl_exec($c);", ("http_out", "read", "https://a.example", "curl_exec")),
    ("$c = curl_init(); curl_setopt($c, CURLOPT_URL, 'https://a.example'); curl_setopt($c, CURLOPT_POSTFIELDS, $b); curl_exec($c);",
     ("http_out", "write", "https://a.example", "curl_exec")),
    ("curl_exec($handle);", ("http_out", "unknown", "", "curl_exec")),
    ("file_get_contents('https://a.example/x');", ("http_out", "read", "https://a.example/x", "file_get_contents")),
    ("mail('a', 'b', 'c');", ("email", "write", "", "mail")),
    ("Mail::to($u)->send($m);", ("email", "write", "", "send")),
    ("$m = new \\PHPMailer\\PHPMailer\\PHPMailer(true); $m->addAddress('a'); $m->send();", ("email", "write", "", "send")),
    ("\\Stripe\\Charge::create([]);", ("payment", "write", "stripe", "create")),
    ("$s = new \\Stripe\\StripeClient('k'); $s->refunds->create([]);", ("payment", "write", "stripe", "create")),
    ("\\Stripe\\Charge::retrieve('x');", ("payment", "read", "stripe", "retrieve")),
    ("$p = new \\PayPalCheckoutSdk\\Core\\PayPalHttpClient($e); $p->execute($r);", ("payment", "write", "paypal", "execute")),
    ("dispatch($job);", ("queue", "write", "", "dispatch")),
    ("Queue::push($job);", ("queue", "write", "", "push")),
    ("$channel->basic_publish($m, '', 'orders');", ("queue", "write", "", "basic_publish")),
    ("file_put_contents('a.txt', 'b');", ("file", "write", "a.txt", "file_put_contents")),
    ("$f = fopen('a.txt', 'w'); fwrite($f, 'x');", ("file", "write", "", "fwrite")),
    ("move_uploaded_file($a, 'up/x');", ("file", "write", "up/x", "move_uploaded_file")),
    ("unlink('a.txt');", ("file", "write", "a.txt", "unlink")),
    ("Storage::disk('s3')->delete('a.txt');", ("file", "write", "a.txt", "delete")),
    ("exec('ls -l', $out);", ("process", "write", "ls -l", "exec")),
    ("\\system('ls');", ("process", "write", "ls", "system")),
    ("shell_exec(command: 'ls');", ("process", "write", "ls", "shell_exec")),
    ("proc_open(['ls', '-l'], [], $pipes);", ("process", "write", "ls -l", "proc_open")),
    ("pcntl_exec('/bin/ls', ['-l']);", ("process", "write", "/bin/ls -l", "pcntl_exec")),
    ("`ls -l`;", ("process", "write", "ls -l", "shell command")),
    ("passthru($command);", ("process", "write", "", "dynamic")),
    ("popen(\"tar -cf $name\", 'r');", ("process", "write", "", "dynamic")),
    ("system('ls ' . escapeshellarg($dir));", ("process", "write", "", "dynamic")),
    ("exec(...$command);", ("process", "write", "", "dynamic")),
    ("proc_open(cwd: '/tmp', command: $command);", ("process", "write", "", "dynamic")),
    ("proc_open(['ls', ...$flags], [], $pipes);", ("process", "write", "", "dynamic")),
    ("pcntl_exec('/bin/ls', [$dir]);", ("process", "write", "", "dynamic")),
    ("`ls $dir`;", ("process", "write", "", "dynamic")),
    ("array_map('shell_exec', $commands);", ("process", "write", "", "dynamic")),
    ("password_hash($p, PASSWORD_DEFAULT);", ("auth", "write", "", "password_hash")),
    ("Auth::login($u);", ("auth", "write", "", "login")),
    ("Hash::make($p);", ("auth", "write", "", "make")),
    ("session_regenerate_id(true);", ("auth", "write", "", "session_regenerate_id")),
])
def test_side_effects(tmp_path: Path, code: str, expected: tuple[str, str, str, str]):
    analysis = analyze(tmp_path, {"app/Order.php": ORDER, "x.php": f"{USES}{code}"})
    assert expected in effects(analysis)


@pytest.mark.parametrize("code, risk", [
    ("system('uptime');", "low_risk_write"),
    ("echo `uptime`;", "low_risk_write"),
    ("system('ping ' . $_GET['host']);", "high_risk"),
    ("$host = escapeshellarg($_GET['host']); echo `ping $host`;", "high_risk"),
])
def test_running_a_program_is_high_risk_unless_the_command_is_fixed(tmp_path: Path, code: str, risk: str):
    [flow] = analyze(tmp_path, {"ping.php": f"<?php\n$_GET['host'];\n{code}"}).flows
    assert (flow.risk, flow.reasons[0].text, flow.reasons[0].where) == \
        (risk, "runs a program outside the analyzed code; verify its effects", "ping.php:3")
    assert not any("could not be resolved" in r.text for r in flow.reasons)


def test_a_function_or_method_named_like_a_process_call_is_not_one(tmp_path: Path):
    analysis = analyze(tmp_path, {"a.php": """<?php
namespace App;
function system($x) { return $x; }
class Tool { function exec() { return 1; } }
system($_GET['a']); (new Tool)->exec();"""})
    assert effects(analysis) == set() and analysis.flows[0].risk == "read_only"


def test_writing_to_the_response_is_not_a_file_write(tmp_path: Path):
    analysis = analyze(tmp_path, {"x.php": "<?php $o = fopen('php://output', 'w'); fputcsv($o, [$_GET['a']]);"})
    assert analysis.flows[0].risk == "read_only"


# -- call resolution ------------------------------------------------------------------


@pytest.mark.parametrize("member", [
    "public function __construct(private Service $service) {}",
    "private Service $service;",
    "private $service; public function __construct(Service $service) { $this->service = $service; }",
    "private $service; public function __construct() { $this->service = new Service(); }",
])
def test_service_property_is_followed(tmp_path: Path, member: str):
    analysis = analyze(tmp_path, {"app/Order.php": ORDER, "app/Service.php": SERVICE, "app/C.php": f"""<?php
namespace App;
class C {{ {member}
    public function go() {{ $this->service->run(); }} }}""", "routes/web.php": r"""<?php
use Illuminate\Support\Facades\Route;
Route::get('/x', [App\C::class, 'go']);"""})
    [flow] = analysis.flows
    assert flow.risk == "high_risk"
    assert ("deletes Order records", "app/Service.php:5") in {(r.text, r.where) for r in flow.reasons}


def test_queued_job_is_followed_as_background_work(tmp_path: Path):
    analysis = analyze(tmp_path, {"app/Pay.php": r"""<?php
namespace App;
use Illuminate\Foundation\Bus\Dispatchable;
class Pay { use Dispatchable; public function handle() { \Stripe\Charge::create([]); } }""",
                                  "routes/web.php": f"{USES}Route::get('/x', function () {{ \\App\\Pay::dispatch(); }});"})
    [flow] = analysis.flows
    assert flow.risk == "high_risk"
    assert "async" in {s.kind for s in flow.steps}


def test_controller_constructor_is_part_of_the_flow(tmp_path: Path):
    analysis = analyze(tmp_path, {"app/C.php": r"""<?php
namespace App;
class Base { public function index() { return 1; } }
class C extends Base { public function __construct() { unlink('x'); } }""", "routes/web.php": r"""<?php
use Illuminate\Support\Facades\Route;
Route::get('/x', [App\C::class, 'index']);"""})
    assert analysis.flows[0].risk == "low_risk_write"


# -- never read-only without knowing ------------------------------------------------------


@pytest.mark.parametrize("body", [
    # calls that reach a write
    "$service->run();", "(new Service)->run();", "Service::wipe();", "app(Service::class)->run();", "$runs->run();",
    "app(Template::class)->start();", "$f = $service->run(...); $f();", "Order::purge();", "Order::open()->delete();",
    "Order::find(1)->items()->delete();", "Order::all()->each->delete();", "Order::all()->each(fn ($o) => $o->delete());",
    "foreach (Order::all() as $o) { $o->delete(); }", "array_map([$service, 'run'], [1]);",
    "call_user_func([Service::class, 'wipe']);", "call_user_func('App\\Service::wipe');",
    "DB::transaction(function () { Order::truncate(); });", "(function () { Order::truncate(); })();",
    "$x = new class { function k() { Order::truncate(); } }; $x->k();", "DB::select('SELECT 1; DELETE FROM a');",
    "Cache::remember('a', 1, fn () => Order::truncate());", "return $unknown ?: Order::truncate();",
    # calls that can't be resolved
    "$unknown->go();", "$unknown();", "$service->missing();", "Service::missing();", "missing_function();",
    "$m = 'run'; $service->$m();", "$c = 'App\\Service'; new $c;", "$c::wipe();", "new \\Vendor\\Thing;",
    "\\Vendor\\Thing::go();", "$x = $unknown ? new Service : $unknown; $x->look();", "($unknown->callback)();",
    "event(new \\App\\Happened);", "eval($unknown);", "`rm x`;", "exec('rm x');", "include 'x.php';",
    "DB::select($unknown);", "\"{$unknown->go()}\";", "view('x', ['a' => $unknown->go()]);",
    # unknown code handed to something that runs it
    "array_map($unknown, [1]);", "array_map('missing_function', [1]);", "usort($a, $unknown);",
    "Order::all()->each($unknown);", "Order::all()->sum($unknown);", "Order::when(true, $unknown)->get();",
    "Order::where($unknown)->get();", "Order::with(['items' => $unknown])->get();", "DB::transaction($unknown);",
    "Cache::remember('a', 1, $unknown);", "value($unknown);", "response()->stream($unknown);",
])
def test_flow_that_may_write_is_never_read_only(tmp_path: Path, body: str):
    flow = route(tmp_path, body)
    assert flow.risk != "read_only"
    assert all(re.fullmatch(r"[\w./]+\.php:\d+", r.where) for r in flow.reasons)


@pytest.mark.parametrize("body", [
    "return Order::all();", "return $service->look();", "return Order::open()->with('items')->paginate(5);",
    "return Order::find(1)->items()->count();", "return response()->json(Order::where('a', $request->input('b'))->first());",
    "return DB::table('a')->where(function ($q) { $q->where('a', 1)->orWhere('b', 2); })->get();",
    "return Order::all()->map(fn ($o) => $o->toArray())->values();", "$f = fn ($x) => $x + 1; return $f(1);",
    "$q = 'SELECT * FROM a'; if ($request->input('b')) { $q .= ' WHERE b = 1'; } return DB::select($q);",
    "return Cache::remember('a', 1, fn () => Order::all());", "usort($a, fn ($x, $y) => $x <=> $y);",
])
def test_ordinary_reads_stay_read_only(tmp_path: Path, body: str):
    assert route(tmp_path, body).risk == "read_only"


@pytest.mark.parametrize("handler", [
    "$handler", "[App\\Missing::class, 'a']", "[App\\Service::class, 'missing']", "'Missing@a'",
    "[App\\Service::class, $method]", "App\\Service::class", "make_handler()",
])
def test_unresolved_get_handler_is_never_read_only(tmp_path: Path, handler: str):
    analysis = analyze(tmp_path, {"app/Service.php": SERVICE, "routes/web.php": f"{USES}Route::get('/x', {handler});"})
    [flow], [tool] = analysis.flows, analysis.tools
    assert (flow.risk, flow.reasons[-1].where) == ("low_risk_write", "routes/web.php:5")
    assert not tool.safe and not tool.include


def test_name_declared_twice_is_not_guessed(tmp_path: Path):
    analysis = analyze(tmp_path, {
        "a.php": "<?php function dup() {}", "b.php": "<?php function dup() { unlink('x'); }",
        "page.php": "<?php echo $_GET['a']; dup();",
        "own.php": "<?php function dup() { return 1; } echo $_GET['a']; dup();",  # its own one is the one it calls
    })
    assert {f.path: f.risk for f in analysis.flows} == {"/page.php": "low_risk_write", "/own.php": "read_only"}


def test_flow_too_long_to_follow_is_not_read_only(tmp_path: Path):
    chain = "".join(f"function f{i}() {{ return f{i + 1}(); }}\n" for i in range(12))
    [flow] = analyze(tmp_path, {"p.php": f"<?php\n{chain}function f12() {{ unlink('x'); }}\necho $_GET['a']; f0();"}).flows
    assert flow.truncated and flow.risk == "low_risk_write"


# -- robustness ------------------------------------------------------------------------------


def test_parse_failure_is_recorded_not_fatal(tmp_path: Path):
    analysis = analyze(tmp_path, {
        "bad.php": "<?php\necho $_GET['a'];\nfunction broken( { nope(; }",
        "good.php": "<?php echo $_GET['a'];",
    })
    assert {m.path: bool(m.parse_error) for m in analysis.modules} == {"bad.php": True, "good.php": False}
    bad, good = analysis.flows
    assert (bad.risk, bad.reasons[0].text) == \
        ("low_risk_write", "contains code that could not be parsed; its effects are unverified")
    assert good.risk == "read_only"


def test_deep_and_cyclic_code_does_not_crash(tmp_path: Path):
    joined = " . ".join(["'a'"] * 5000)
    analyze(tmp_path, {
        "deep.php": f"<?php $s = {joined}; mysql_query($s); $x{'->a()' * 1000}; $y = {'[' * 800}{']' * 800};",
        "cycle.php": "<?php $a = $b; $b = $a; $a->x(); $a .= $b; mysql_query($a);"
                     " class A extends B { function m() { $this->n(); } } class B extends A {} trait T { use T; }",
    })


@pytest.mark.parametrize("project", ["laravel_shop", "plain_php_admin"])
def test_nothing_is_executed(project: str, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the analyzer started a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert run_analysis(FIXTURES / project).flows


def test_fixture_flows_meet_the_issue(tmp_path: Path):
    shop = {f.entry_name: f for f in run_analysis(FIXTURES / "laravel_shop").flows}
    refund = shop["POST /api/admin/orders/{order}/refund"]
    assert refund.risk == "high_risk"
    assert any("stripe" in r.text and r.where.startswith("app/Services/OrderService.php:") for r in refund.reasons)
    assert any("no authentication" in r.text for r in shop["POST /api/orders"].reasons)
    for unresolved in ("GET /api/reports/legacy", "GET /api/reports/exchange"):
        assert shop[unresolved].risk == "low_risk_write"
    admin = {f.entry_name: f for f in run_analysis(FIXTURES / "plain_php_admin").flows}
    assert admin["POST /admin/delete_user.php"].risk == "high_risk"
    assert admin["GET /admin/orders.php"].risk == "read_only"


@pytest.mark.parametrize("project", ["laravel_shop", "plain_php_admin"])
def test_every_reason_points_at_a_line_of_the_app(project: str):
    for flow in run_analysis(FIXTURES / project).flows:
        for reason in flow.reasons:
            file, _, line = reason.where.rpartition(":")
            assert 1 <= int(line) <= len((FIXTURES / project / file).read_text(encoding="utf-8").splitlines())
