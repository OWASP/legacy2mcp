from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers.ruby import analyzer as ruby
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile

pytestmark = pytest.mark.skipif(
    not ruby.available(), reason="tree-sitter-ruby optional dependency is not installed"
)


def analyze(tmp_path: Path, rel: str, text: str):
    source = SourceFile(path=tmp_path / Path(rel).name, rel=rel, language="ruby")
    return ruby.RubyAnalyzer().analyze(source, text)


def routes(tmp_path: Path, text: str):
    result = analyze(tmp_path, "config/routes.rb", text)
    return {(e.method, e.path): e.handler for e in result.entry_points}


def test_ruby_extensions_are_walked():
    assert LANGUAGE_BY_EXT[".rb"] == LANGUAGE_BY_EXT[".rake"] == "ruby"


def test_availability_is_boolean():
    assert isinstance(ruby.available(), bool)


def test_resources_expand_to_the_standard_actions(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  resources :orders, only: [:index, :show, :create]
end
""",
    )
    assert found == {
        ("GET", "/orders"): "OrdersController.index",
        ("GET", "/orders/{id}"): "OrdersController.show",
        ("POST", "/orders"): "OrdersController.create",
    }


def test_resource_except_and_singular_resource(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  resources :orders, except: [:destroy]
  resource :profile, only: [:show, :update]
end
""",
    )
    assert ("DELETE", "/orders/{id}") not in found
    assert ("PATCH", "/orders/{id}") in found
    assert ("PUT", "/orders/{id}") in found
    assert found[("GET", "/profile")] == "ProfilesController.show"
    assert found[("PATCH", "/profile")] == "ProfilesController.update"


def test_namespace_scope_and_nested_resources(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  namespace :admin do
    resources :reports, only: [:index]
  end
  scope "/api" do
    resources :posts, only: [:index] do
      resources :comments, only: [:index, :create]
    end
  end
  get "/health", to: "health#check"
  get "/legacy" => "legacy#show"
end
""",
    )
    assert found[("GET", "/admin/reports")] == "Admin::ReportsController.index"
    assert found[("GET", "/api/posts")] == "PostsController.index"
    assert found[("GET", "/api/posts/{post_id}/comments")] == "CommentsController.index"
    assert found[("POST", "/api/posts/{post_id}/comments")] == "CommentsController.create"
    assert found[("GET", "/health")] == "HealthController.check"
    assert found[("GET", "/legacy")] == "LegacyController.show"


def test_member_and_collection_blocks(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  resources :orders, only: [] do
    member do
      post :refund
    end
    collection do
      get :search
    end
    get :preview, on: :member
  end
end
""",
    )
    assert found[("POST", "/orders/{id}/refund")] == "OrdersController.refund"
    assert found[("GET", "/orders/search")] == "OrdersController.search"
    assert found[("GET", "/orders/{id}/preview")] == "OrdersController.preview"


def test_redirect_routes_are_not_entry_points(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  get "/old", to: redirect("/new")
end
""",
    )
    assert found == {}


@pytest.mark.parametrize("table, expected", [
    # blocks that only say when their routes apply
    ('constraints(subdomain: "api") { get "/a", to: "a#b" }', {"GET /a": "AController.b"}),
    ('authenticate :user do\n defaults format: :json do\n get "/a", to: "a#b"\n end\n end', {"GET /a": "AController.b"}),
    ('get "/a", to: "a#b" if Rails.env.development?', {"GET /a": "AController.b"}),
    # scopes inside a resource
    ('resources :rooms, only: [] do\n scope module: "rooms" do\n resource :ban, only: :show\n end\n end',
     {"GET /rooms/{room_id}/ban": "Rooms::BansController.show"}),
    ('resources :rooms, only: [] do\n namespace :admin do\n resources :bans, only: :index\n end\n end',
     {"GET /rooms/{room_id}/admin/bans": "Admin::BansController.index"}),
    ('resources :rooms, only: [] do\n nested do\n scope path: ":key" do\n resources :bans, only: :index\n end\n end\n end',
     {"GET /rooms/{room_id}/{key}/bans": "BansController.index"}),
    ('resource :account, only: [] do\n scope module: "accounts" do\n resources :users, only: :show\n end\n end',
     {"GET /account/users/{id}": "Accounts::UsersController.show"}),
    ('resources :rooms, only: [] do\n constraints(id: /x/) { get :info, on: :member }\n end',
     {"GET /rooms/{id}/info": "RoomsController.info"}),
    # a verb straight inside `resources` gets `room_id`, not `id`
    ('resources :rooms, only: [] do\n patch :rename\n end', {"PATCH /rooms/{room_id}/rename": "RoomsController.rename"}),
    ('resource :room, only: [] do\n patch :rename\n end', {"PATCH /room/rename": "RoomsController.rename"}),
    ('resources :rooms, only: [], param: :slug do\n get :info, on: :member\n resources :bans, only: :index\n end',
     {"GET /rooms/{slug}/info": "RoomsController.info", "GET /rooms/{room_slug}/bans": "BansController.index"}),
    ('resources :rooms, only: [] do\n member do\n match "ban", via: [:get, :post]\n end\n end',
     {"GET /rooms/{id}/ban": "RoomsController.ban", "POST /rooms/{id}/ban": "RoomsController.ban"}),
    # options of `resources`
    ('resources :a, :b, only: :index', {"GET /a": "AController.index", "GET /b": "BController.index"}),
    ('resources :rooms, only: :index, module: "admin"', {"GET /rooms": "Admin::RoomsController.index"}),
    ('resources :rooms, only: :index, path: ""', {"GET /": "RoomsController.index"}),
    ('resources :rooms, only: [], controller: "x/halls" do\n get :info, on: :collection\n end',
     {"GET /rooms/info": "X::HallsController.info"}),
    # paths and modules of scopes
    ('namespace :api, path: nil do\n resources :a, only: :index\n end', {"GET /a": "Api::AController.index"}),
    ('namespace :api, path: "v1", module: "x" do\n resources :a, only: :index\n end', {"GET /v1/a": "X::AController.index"}),
    ('scope path: "bot" do\n get "a", to: "a#b"\n end', {"GET /bot/a": "AController.b"}),
    ('scope "x", controller: "halls" do\n get :info\n end', {"GET /x/info": "HallsController.info"}),
    ('controller :halls do\n get "info"\n end', {"GET /info": "HallsController.info"}),
    ('namespace :api do\n get "a", to: "/a#b"\n end', {"GET /api/a": "AController.b"}),
    ('namespace :admin do\n root to: "home#index"\n end', {"GET /admin": "Admin::HomeController.index"}),
    ('root "home#index"', {"GET /": "HomeController.index"}),
    ('root :to => "home#index"', {"GET /": "HomeController.index"}),
    ('namespace :api, path: ENV["P"] do\n get "a", to: "a#b"\n end', {"GET /api/a": "Api::AController.b"}),
    ('scope only: :index do\n resources :a\n resources :b, only: :show\n end',
     {"GET /a": "AController.index", "GET /b/{id}": "BController.show"}),
    ('namespace :x, except: %i[index create new edit update destroy] do\n resources :a\n end',
     {"GET /x/a/{id}": "X::AController.show"}),
    ('resources :rooms, only: [] do\n root to: "rooms#home"\n end', {"GET /rooms": "RoomsController.home"}),
    ('resources :rooms, only: [] do\n get :preview, on: :new\n new do\n post :check\n end\n end',
     {"GET /rooms/new/preview": "RoomsController.preview", "POST /rooms/new/check": "RoomsController.check"}),
    ('resources :rooms, only: [:new], path_names: { new: "build" } do\n get :preview, on: :new\n end',
     {"GET /rooms/build": "RoomsController.new", "GET /rooms/build/preview": "RoomsController.preview"}),
    ('scope path_names: { new: "make", edit: "change" } do\n'
     ' resources :rooms, only: :edit, path_names: { edit: "update" } do\n'
     ' resource :profile, only: [:new, :edit] do\n new do\n post :check\n end\n end\n end\n'
     ' resources :users, only: :edit\n end',
     {"GET /rooms/{id}/update": "RoomsController.edit", "GET /users/{id}/change": "UsersController.edit",
      "GET /rooms/{room_id}/profile/make": "ProfilesController.new",
      "GET /rooms/{room_id}/profile/update": "ProfilesController.edit",
      "POST /rooms/{room_id}/profile/make/check": "ProfilesController.check"}),
    ('resources :rooms, only: [:new, :edit], path_names: { new: prefix, edit: "#{verb}" }\n'
     'resource :profile, only: :new, path_names: names',
     {"GET /rooms/new": "RoomsController.new", "GET /rooms/{id}/edit": "RoomsController.edit",
      "GET /profile/new": "ProfilesController.new"}),
    ('resources :rooms, as: :halls, only: [] do\n resources :bans, only: :index\n end',
     {"GET /rooms/{hall_id}/bans": "BansController.index"}),
    ('controller :rooms do\n get "reports/all", action: :list\n end', {"GET /reports/all": "RoomsController.list"}),
    # routes with less written down
    ('controller :rooms do\n get "reports/list"\n get "recent", to: "index"\n get :last, to: :show\n end',
     {"GET /reports/list": "ReportsController.list", "GET /recent": "RoomsController.index", "GET /last": "RoomsController.show"}),
    ('get "about" => "pages#about", as: :about', {"GET /about": "PagesController.about"}),
    ('match "/404", to: "errors#gone", via: :all', {"ANY /404": "ErrorsController.gone"}),
    ('get "orders/sent-today"', {"GET /orders/sent-today": "OrdersController.sent_today"}),
    ('namespace :settings do\n get :account\n end', {"GET /settings/account": "SettingsController.account"}),
    ('get :info, controller: :halls, action: :show', {"GET /info": "HallsController.show"}),
    ('resources :rooms, only: [] do\n collection do\n get :sent, :read\n end\n end',
     {"GET /rooms/sent": "RoomsController.sent", "GET /rooms/read": "RoomsController.read"}),
    # what a block says for all its routes
    ('namespace :admin, path: :office do\n resources :a, only: :index\n end', {"GET /office/a": "Admin::AController.index"}),
    ('namespace :admin, module: nil do\n get "a", to: "a#b"\n end', {"GET /admin/a": "AController.b"}),
    ('scope path: :api do\n get "a", to: "a#b"\n end', {"GET /api/a": "AController.b"}),
    ('scope :api, :v1 do\n get "a", to: "a#b"\n end', {"GET /api/v1/a": "AController.b"}),
    ('scope "x", path: "y" do\n get "a", to: "a#b"\n end', {"GET /x/a": "AController.b"}),
    ('scope via: :post do\n match "a" => "a#b"\n match "c", to: "a#c", via: :put\n end',
     {"POST /a": "AController.b", "PUT /c": "AController.c"}),
    ('scope controller: "pages", action: :show do\n get "about"\n get "help", to: "help#index"\n end',
     {"GET /about": "PagesController.show", "GET /help": "HelpController.index"}),
    ('scope to: "pages#show" do\n get "about"\n post :help\n end',
     {"GET /about": "PagesController.show", "POST /help": "PagesController.show"}),
    ('controller :pages do\n get "about" => :show\n end', {"GET /about": "PagesController.show"}),
    ('root "home#index", via: [:get, :post]', {"GET /": "HomeController.index", "POST /": "HomeController.index"}),
    ('namespace :admin do\n root to: "home#index", via: :post\n end', {"POST /admin": "Admin::HomeController.index"}),
    # paths of a resource
    ('resources :a, path: "", only: [:new, :edit, :show]',
     {"GET /new": "AController.new", "GET /{id}/edit": "AController.edit", "GET /{id}": "AController.show"}),
    ('resources :a, only: [] do\n get :b, path: "b-c", on: :member\n get :d, path: ":v/d", on: :collection\n end',
     {"GET /a/{id}/b-c": "AController.b", "GET /a/{v}/d": "AController.d"}),
    ('resources :a, only: [] do\n get :show, on: :member\n get "show", on: :collection\n post :create, on: :collection\n'
     ' get :edit, on: :member\n get :index\n end',
     {"GET /a/{id}": "AController.show", "GET /a/show": "AController.show", "POST /a": "AController.create",
      "GET /a/{id}/edit": "AController.edit", "GET /a/{a_id}/index": "AController.index"}),
    ('resource :room, only: [] do\n get :show\n end', {"GET /room": "RoomsController.show"}),
    ('resources :a, only: [], path_names: { b: "c" } do\n get :b, on: :member\n get "b", on: :collection\n end',
     {"GET /a/{id}/c": "AController.b", "GET /a/b": "AController.b"}),
    ('get "photos/show(.:format)"', {"GET /photos/show": "PhotosController.show"}),
    # a target that several blocks have a part in
    ('scope to: "pages#show" do\n resources :a, only: [:index, :show]\n end',
     {"GET /a": "PagesController.show", "GET /a/{id}": "PagesController.show"}),
    ('scope controller: "pages", action: :show do\n resources :a, only: :index\n end', {"GET /a": "AController.show"}),
    ('scope to: "x#y" do\n controller :a do\n get "b" => :c\n get :d, to: :e\n end\n end',
     {"GET /b": "XController.y", "GET /d": "AController.e"}),
    ('scope controller: "pages", action: :show do\n get "about" => :about\n get "a", controller: "b", action: :c\n end',
     {"GET /about": "PagesController.show", "GET /a": "PagesController.show"}),
    ('namespace :admin do\n scope action: :show do\n get "a", controller: "b"\n get "c/d"\n end\n end',
     {"GET /admin/a": "Admin::BController.show", "GET /admin/c/d": "Admin::CController.d"}),
    ('resources :a, only: [], path_names: { "b" => "x", :c => "y", "d": "z" } do\n get :b, :c, :d, on: :member\n end',
     {"GET /a/{id}/b": "AController.b", "GET /a/{id}/y": "AController.c", "GET /a/{id}/z": "AController.d"}),
    ('scope via: :post do\n resources :a, only: :index do\n match :b, on: :member\n end\n end',
     {"GET /a": "AController.index", "POST /a/{id}/b": "AController.b"}),
    # `nil` clears what the block around it says
    ('scope to: "a#gone" do\n scope to: nil do\n resources :b, only: :index\n end\n end', {"GET /b": "BController.index"}),
    ('scope controller: "pages", action: :show do\n scope action: nil do\n get "help"\n end\n'
     ' scope controller: nil do\n get "reports/index"\n end\n end',
     {"GET /help": "PagesController.help", "GET /reports/index": "ReportsController.index"}),
    # lists of strings
    ('resources :a, only: %w[index show]', {"GET /a": "AController.index", "GET /a/{id}": "AController.show"}),
    ('resources :a, only: ["index"]', {"GET /a": "AController.index"}),
    ('resources :a, except: %w[index create new edit update destroy]', {"GET /a/{id}": "AController.show"}),
    ('scope only: :index, except: ["index"] do\n resources :a\n end', {"GET /a": "AController.index"}),
    ('scope except: ["show"] do\n resource :a, only: :show\n end', {"GET /a": "AsController.show"}),
    ('scope only: ACTIONS do\n resources :a, except: %i[create new edit update destroy show]\n end', {"GET /a": "AController.index"}),
    ('match "a", to: "a#b", via: %w[GET post]', {"GET /a": "AController.b", "POST /a": "AController.b"}),
    ('scope ["api", "v1"] do\n get "a" => "a#b"\n end', {"GET /api/v1/a": "AController.b"}),
    ('scope %w[api v2], module: :x do\n get "a" => "a#b"\n end', {"GET /api/v2/a": "X::AController.b"}),
    ('scope except: :index do\n namespace :x, except: nil do\n resources :a, only: :index\n resource :b, only: :show\n end\n end',
     {"GET /x/a": "X::AController.index", "GET /x/b": "X::BsController.show"}),
    ('scope only: :show do\n scope only: nil do\n resources :a, except: %i[create new edit update destroy show]\n end\n end',
     {"GET /a": "AController.index"}),
    ('scope controller: "pages" do\n root action: :home\n end', {"GET /": "PagesController.home"}),
    ('scope controller: "pages", action: :home do\n root as: :start\n end', {"GET /": "PagesController.home"}),
    # `controller:` alone is `controller: controller`
    ('scope(controller:, action:, to: nil, via:, path:, only:) do\n get "a", to: "a#b"\n end', {"GET /a": "AController.b"}),
    ('namespace(:x, module:, path_names:, except:) do\n get "a", to: "a#b", on:\n end', {"GET /x/a": "X::AController.b"}),
    ('resources(:a, only: :index, path:, controller:, param:, as:) { }', {"GET /a": "AController.index"}),
    # every branch
    ('if x\n get "a", to: "a#a"\n elsif y\n get "b", to: "a#b"\n elsif z\n get "c", to: "a#c"\n else\n get "d", to: "a#d"\n end',
     {f"GET /{x}": f"AController.{x}" for x in "abcd"}),
    ('case x\n when "a"\n get "a", to: "a#a"\n when "b"\n get "b", to: "a#b"\n else\n get "c", to: "a#c"\n end',
     {f"GET /{x}": f"AController.{x}" for x in "abc"}),
])
def test_routes_follow_rails(tmp_path: Path, table: str, expected: dict):
    found = routes(tmp_path, f"Rails.application.routes.draw do\n{table}\nend\n")
    assert {f"{method} {path}": handler for (method, path), handler in found.items()} == expected


@pytest.mark.parametrize("table", [
    'get "health"',
    'get :health, to: proc { |env| [200, {}, ["OK"]] }',
    'get "/", to: redirect(status: 302) { |params, request| get "x", to: "x#y" }',
    'mount Sidekiq::Web => "/sidekiq"',
    'mount Engine, at: "/x"',
    'concern :rated do\n post :rate, to: "rates#add"\n end',
    'resources :rooms, only: [] do\n get :old, to: redirect("/new")\n end',
    'direct :home do\n route_for :a\n end',
    'resources :a, only: [] do\n scope to: redirect("/b") do\n get "c", on: :collection\n end\n end',
    'scope only: ["index"] do\n resources :a\n end',
    'scope to: redirect("/b") do\n resources :a\n get :c, controller: :d\n end',
    'resources name, only: :index',
    'get path, to: "a#b"',
    'get "a/#{x}"',
    'namespace :api do\n get ":id"\n end',
    'get "/status", to: StatusApp',
    'get "status", to: "show"',
    'root to: "home"',
    'scope controller: "pages", action: :home do\n root to: redirect("/a")\n end',
    'resources',
    'scope',
    'root',
])
def test_no_route_is_made_up(tmp_path: Path, table: str):
    assert routes(tmp_path, f"Rails.application.routes.draw do\n{table}\nend\n") == {}


@pytest.mark.parametrize("name, param", [
    ("people", "person_id"), ("women", "woman_id"), ("children", "child_id"), ("courses", "course_id"),
    ("movies", "movie_id"), ("series", "series_id"), ("statuses", "status_id"), ("status", "status_id"),
    ("addresses", "address_id"), ("boxes", "box_id"), ("categories", "category_id"), ("news", "news_id"),
    ("matches", "match_id"), ("heroes", "hero_id"), ("analyses", "analysis_id"), ("media", "medium_id"),
    ("order_statuses", "order_status_id"), ("indices", "index_id"), ("databases", "database_id"), ("info", "info_id"),
])
def test_nested_parameters_use_the_singular_of_rails(tmp_path: Path, name: str, param: str):
    table = f"resources :{name}, only: [] do\n resources :photos, only: :index\n end"
    found = routes(tmp_path, f"Rails.application.routes.draw do\n{table}\nend\n")
    assert list(found) == [("GET", f"/{name}/{{{param}}}/photos")]


@pytest.mark.parametrize("name, controller", [
    ("person", "People"), ("status", "Statuses"), ("category", "Categories"), ("quiz", "Quizzes"), ("news", "News"),
    ("search", "Searches"), ("settings", "Settings"), ("day", "Days"), ("money", "Money"), ("analysis", "Analyses"),
])
def test_a_singular_resource_has_the_plural_controller_of_rails(tmp_path: Path, name: str, controller: str):
    found = routes(tmp_path, f"Rails.application.routes.draw do\nresource :{name}, only: :show\nend\n")
    assert found == {("GET", f"/{name}"): f"{controller}Controller.show"}


def test_deep_route_blocks_do_not_hide_later_routes(tmp_path: Path):
    table = "new do\n" * 1100 + "end\n" * 1100
    found = routes(tmp_path, f'Rails.application.routes.draw do\n{table}get "up", to: "health#show"\nend\n')
    assert found == {("GET", "/up"): "HealthController.show"}


def test_nested_resources_with_several_names_end(tmp_path: Path):
    table = "resources :a, :b, only: [] do\n" * 40 + "end\n" * 40
    assert routes(tmp_path, f"Rails.application.routes.draw do\n{table}end\n") == {}


def test_controller_records_filters_as_middleware(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/controllers/orders_controller.rb",
        """class OrdersController < ApplicationController
  before_action :authenticate_user!
  before_action :set_order, only: [:show]
  skip_before_action :authenticate_user!, only: [:create]

  def index
    Order.all
  end

  def show
    @order = Order.find(params[:id])
  end

  def create
    Order.create!(params[:order])
  end
end
""",
    )
    decorators = {f.qualname: f.decorators for f in result.module.functions}
    assert decorators["OrdersController.index"] == ["authenticate_user!"]
    assert decorators["OrdersController.show"] == ["authenticate_user!", "set_order"]
    assert decorators["OrdersController.create"] == []
    assert result.module.name == "OrdersController"
    assert result.module.exports["show"] == "OrdersController.show"


@pytest.mark.parametrize("filters, protected", [
    ("before_action :login", "index create"),
    ("before_action :login, only: %w[create]", "create"),
    ('before_action :login, except: ["create"]', "index"),
    ("before_action :load, :login, only: :index", "index"),
    ("before_action :login\nskip_before_action :csrf, :login, only: :create", "index"),
    ("before_action :login\nskip_before_action :login, only: %w[create]", "index"),
    ("before_action :login\nskip_before_action :login, if: :guest?", ""),
    ("before_action :login\nskip_before_action :login, only: :index, unless: :guest?", ""),
    ("before_action :login\nskip_before_action :login, only: :index, **OPTIONS", ""),
    ("before_action :login, except: %W[create #{X}]", ""),
    ('before_action :login, except: "#{X}"', ""),
    ("before_action :login, only:", ""),
    ("before_action :login\nskip_before_action :login, only: %W[create #{X}]", ""),
    ("before_action :login, OPTIONS", ""),
    ("before_action :login, Auth::OPTIONS", ""),
    ("before_action :login, options_for(:x)", ""),
    ("before_action :login, { only: :index }", "index"),
    ("before_action :login\nskip_before_action :csrf, OPTIONS", ""),
    ("before_action :login\nskip_before_action *PUBLIC", ""),
    ("before_action :login\nskip_before_action :csrf, **OPTIONS", "index create"),
    # declared again: the last one counts
    ("before_action :login, only: :index\nbefore_action :login, only: :create", "create"),
    ("before_action :login\nbefore_action :login, if: :guest?", ""),
    # may not run, or not for these actions
    ('before_action :login, unless: -> { action_name == "create" }', ""),
    ("before_action :login, if: :guest?", ""),
    ("before_action :login, except: PUBLIC", ""),
    ("before_action :login, except: [:index, *PUBLIC]", ""),
    ("before_action :login, only: PRIVATE", ""),
    ("before_action :login\nskip_before_action :login, only: PUBLIC", ""),
    ("before_action :login\nskip_before_action :login, only: [:index, *PUBLIC]", ""),
    ("before_action :login\nskip_before_action :login, except: PRIVATE", ""),
    ("before_action { login }", ""),
    ("before_action :load, :login, only: WRITES + [:create]", ""),
    ("before_action :login, **OPTIONS", ""),
    ("before_action :login if guests?", ""),
    ("before_action :login\nbefore_action :login, only: :index if guests?", ""),
    ("before_action :login\nskip_before_action :login, only: :index if Rails.env.test?", "create"),
    ("before_action :login\nif x\nputs 1\nelsif y\nskip_before_action :login, only: :index\nend", "create"),
    ("before_action :login\nskip_callback :process_action, :before, :login", ""),
    ("before_action :login\nskip_callback :process_action, :before, :login, only: :index", ""),
    ("before_action :login\nskip_before_action :login, only: [:index, :create], except: [:create]", ""),
    ("before_action :login\nskip_callback :save, :before, :login", "index create"),
])
def test_an_action_only_looks_protected_when_its_filter_runs(tmp_path: Path, filters: str, protected: str):
    result = analyze(tmp_path, "app/controllers/a_controller.rb",
                     f"class AController < ApplicationController\n{filters}\ndef index; end\ndef create; end\nend\n")
    found = {f.qualname.partition(".")[2] for f in result.module.functions if "login" in f.decorators}
    assert found == set(protected.split())


def test_side_effects_cover_the_documented_kinds(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/services/refund_service.rb",
        """class RefundService
  def refund(order)
    Stripe::Refund.create(payment_intent: order.payment_intent)
    order.update!(status: "refunded")
    OrderMailer.receipt(order).deliver_later
    RefundJob.perform_later(order.id)
    Net::HTTP.post(URI("https://hooks.example.com/x"), "{}")
    File.write("/tmp/refunds.log", "x")
    sign_in(order.user)
    AuditLog.create!(event: "refund")
  end
end
""",
    )
    effects = {(e.kind, e.op) for f in result.module.functions for e in f.side_effects}
    assert ("payment", "write") in effects
    assert ("email", "write") in effects
    assert ("queue", "write") in effects
    assert ("http_out", "write") in effects
    assert ("file", "write") in effects
    assert ("auth", "write") in effects
    assert ("db", "write") in effects


def test_raw_sql_keeps_the_table_and_verb(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/models/report.rb",
        """class Report < ApplicationRecord
  def self.purge
    connection.execute("DELETE FROM reports WHERE stale = 1")
  end
end
""",
    )
    effects = [e for f in result.module.functions for e in f.side_effects]
    assert [(e.kind, e.op, e.detail, e.verb) for e in effects] == [("db", "write", "reports", "DELETE")]


def test_constant_receiver_resolves_through_a_service_object(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/controllers/orders_controller.rb",
        """class OrdersController < ApplicationController
  def refund
    RefundService.new(@order).refund(params[:amount])
  end
end
""",
    )
    calls = {c for f in result.module.functions for c in f.calls}
    assert "RefundService.refund" in calls


def test_strong_params_and_plain_params(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/controllers/orders_controller.rb",
        """class OrdersController < ApplicationController
  def create
    Order.create!(params.require(:order).permit(:email, :amount_cents))
    AuditLog.create!(note: params[:note])
  end
end
""",
    )
    params = {p.name: p for p in result.module.functions[0].params}
    assert params["order"].required is True
    assert params["email"].location == "body"
    assert params["note"].location is None


def test_sinatra_routes_and_filters(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app.rb",
        """require "sinatra"

before do
  authenticate!
end

get "/items" do
  Item.all.to_json
end

post "/items/:id/refund" do
  Stripe::Refund.create(payment_intent: params[:intent])
end
""",
    )
    assert [e.name for e in result.entry_points] == ["GET /items", "POST /items/{id}/refund"]
    assert all(e.framework == "sinatra" for e in result.entry_points)
    assert result.entry_points[0].middleware == ["authenticate"]
    assert "sinatra" in result.frameworks
    handlers = {f.qualname: f for f in result.module.functions}
    assert handlers["<POST /items/{id}/refund>"].side_effects[0].kind == "payment"


def test_jobs_rake_tasks_and_schedules(tmp_path: Path):
    job = analyze(
        tmp_path,
        "app/jobs/nightly_sync_job.rb",
        """class NightlySyncJob < ApplicationJob
  def perform
    Order.where(synced: false).find_each { |order| InventorySync.new(order).call }
  end
end
""",
    )
    assert [(e.kind, e.framework, e.handler) for e in job.entry_points] == [
        ("message_handler", "activejob", "app/jobs/nightly_sync_job.rb::NightlySyncJob.perform"),
    ]

    sidekiq = analyze(
        tmp_path,
        "app/workers/hard_worker.rb",
        """class HardWorker
  include Sidekiq::Job

  def perform(id)
    SyncService.call(id)
  end
end
""",
    )
    assert sidekiq.entry_points[0].framework == "sidekiq"

    rake = analyze(
        tmp_path,
        "lib/tasks/maintenance.rake",
        """namespace :maintenance do
  task purge_carts: :environment do
    Cart.where("created_at < ?", 30.days.ago).delete_all
  end
end
""",
    )
    assert [(e.kind, e.name, e.handler) for e in rake.entry_points] == [
        ("cli_command", "rake maintenance:purge_carts", "lib/tasks/maintenance.rake::task maintenance:purge_carts"),
    ]
    assert rake.module.functions[0].side_effects[0].op == "write"

    schedule = analyze(
        tmp_path,
        "config/schedule.rb",
        """every 1.day, at: "3:00 am" do
  runner "Order.prune_abandoned"
end
""",
    )
    assert [(e.kind, e.framework, e.handler) for e in schedule.entry_points] == [
        ("scheduled_job", "whenever", "Order.prune_abandoned"),
    ]


def test_parse_failure_is_recorded_not_fatal(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/models/broken.rb",
        """class Broken < ApplicationRecord
  def total
    line_items.sum(
  end
end
""",
    )
    assert result.module.parse_error is not None
    assert result.module.language == "ruby"


def test_nothing_is_executed_and_the_pipeline_joins_the_service_object(tmp_path: Path):
    root = tmp_path / "shop"
    (root / "app" / "controllers").mkdir(parents=True)
    (root / "app" / "services").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "config" / "routes.rb").write_text(
        """Rails.application.routes.draw do
  resources :orders, only: [:index] do
    member do
      post :refund
    end
  end
end
"""
    )
    (root / "app" / "controllers" / "orders_controller.rb").write_text(
        """class OrdersController < ApplicationController
  before_action :authenticate_user!

  def index
    Order.all
  end

  def refund
    RefundService.new(Order.find(params[:id])).refund(params[:amount_cents])
  end
end
"""
    )
    (root / "app" / "services" / "refund_service.rb").write_text(
        """class RefundService
  def refund(amount_cents)
    Stripe::Refund.create(amount: amount_cents)
  end
end
"""
    )
    analysis = run_analysis(root)
    flows = {f.entry_name: f for f in analysis.flows}
    refund = flows["POST /orders/{id}/refund"]
    assert refund.risk == "high_risk"
    assert any("moves money" in reason.text for reason in refund.reasons)
    assert refund.authenticated is True
    assert any(step.kind == "call" and step.function.endswith("RefundService.refund") for step in refund.steps)
    assert flows["GET /orders"].risk == "read_only"
