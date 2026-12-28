"""Routes, guards, models and tests in Java, Go, Rust, PHP and C#. The fixtures are parsed, never compiled or run."""

import textwrap

import pytest
from omniqa_worker.repo.analyze import analyze_tree

pytest.importorskip("tree_sitter_java")


@pytest.fixture
def repo(tmp_path):
    def make(files: dict[str, str]):
        for path, text in files.items():
            p = tmp_path / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(textwrap.dedent(text).lstrip("\n"))
        return analyze_tree(tmp_path)

    return make


def routes(bundle):
    return {(r.method, r.path): r for r in bundle.routes}


def models(bundle):
    return {m.name: m for m in bundle.models}


def fields(model):
    return {f["name"]: f for f in model.fields}


def noted(bundle, text):
    return any(text in u for u in bundle.unresolved)


# ---------------------------------------------------------------- Java
JAVA = "src/main/java/shop/"


def test_spring_routes_constants_and_method_security(repo):
    b = repo({
        "pom.xml": "<project><dependencies><dependency><groupId>org.springframework.boot</groupId>"
                   "<artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>",
        "src/main/resources/application.properties": "server.servlet.context-path=/shop\n",
        JAVA + "Paths.java": 'package shop;\nclass Paths { static final String ITEMS = "/items"; static final String V = "/v1" + ITEMS; }\n',
        JAVA + "ItemController.java": """
            package shop;
            import org.springframework.web.bind.annotation.*;
            @RestController
            @RequestMapping(Paths.V)
            @PreAuthorize("isAuthenticated()")
            public class ItemController {
                @GetMapping("/{id:\\\\d+}")
                public Item read(@PathVariable long id) { return service.load(id); }
                @GetMapping
                @PermitAll
                public List<Item> all() { return null; }
                @RequestMapping(value = {"/a", "/b"}, method = {RequestMethod.POST, RequestMethod.PUT})
                @Secured("ROLE_ADMIN")
                public void save(@RequestBody Item item) {}
                @DeleteMapping(prefix() + "/x")
                public void dynamic() {}
            }
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/shop/v1/items/{id}"), ("GET", "/shop/v1/items"), ("POST", "/shop/v1/items/a"),
                      ("PUT", "/shop/v1/items/a"), ("POST", "/shop/v1/items/b"), ("PUT", "/shop/v1/items/b")}
    assert r["GET", "/shop/v1/items/{id}"].auth == ["PreAuthorize(isAuthenticated())"]
    assert r["GET", "/shop/v1/items"].auth == [] and r["PUT", "/shop/v1/items/b"].auth == ["Secured(ROLE_ADMIN)"]
    assert r["GET", "/shop/v1/items/{id}"].handler == JAVA + "ItemController.java::ItemController.read"
    assert noted(b, "computed at run time") and "Spring MVC" in b.frameworks


def test_spring_interfaces_and_security_rules_in_order(repo):
    files = {
        JAVA + "Api.java": "interface Api {\n  @PostMapping(\"/orders\")\n  void order(@RequestBody Order o);\n}\n",
        JAVA + "Orders.java": """
            @RestController
            class Orders implements Api {
                public void order(Order o) {}
                @GetMapping("/admin/orders") public void list() {}
                @GetMapping("/public/menu") public void menu() {}
            }
        """,
        JAVA + "Security.java": """
            class Security {
                @Bean SecurityFilterChain chain(HttpSecurity http) {
                    return http.authorizeHttpRequests(a -> a
                        .requestMatchers("/public/**").permitAll()
                        .requestMatchers(HttpMethod.GET, "/admin/**").hasRole("ADMIN")
                        .anyRequest().authenticated()).build();
                }
            }
        """,
    }
    r = routes(repo(files))
    assert r["POST", "/orders"].auth == ["security:authenticated"]
    assert r["POST", "/orders"].handler == JAVA + "Orders.java::Orders.order"
    assert r["GET", "/admin/orders"].auth == ["security:hasRole(ADMIN)"] and r["GET", "/public/menu"].auth == []
    files[JAVA + "Second.java"] = files[JAVA + "Security.java"].replace("class Security ", "class Second ")
    b = repo(files)
    assert routes(b)["GET", "/admin/orders"].auth == [] and noted(b, "filter chains")


def test_jpa_entities_and_junit(repo):
    b = repo({
        JAVA + "Base.java": "@MappedSuperclass\nclass Base { @Id Long id; }\n",
        JAVA + "Order.java": """
            @Entity
            @Table(name = "orders")
            class Order extends Base {
                @Column(name = "order_no", nullable = false, unique = true, length = 20) String number;
                @ManyToOne @JoinColumn(name = "buyer_id") User buyer;
                @OneToMany(mappedBy = "order") List<Line> lines;
                @Transient int cached;
            }
        """,
        "src/test/java/shop/OrderTest.java": """
            import org.junit.jupiter.api.Test;
            class OrderTest {
                @Autowired MockMvc mvc;
                @Test void reads() throws Exception { mvc.perform(get("/orders/1?x=1")).andExpect(status().isOk()); }
                void helper() {}
            }
        """,
    })
    m = models(b)["Order"]
    f = fields(m)
    assert m.table == "orders" and m.relationships == ["Line", "User"] and set(f) == {"id", "order_no", "buyer_id"}
    assert f["order_no"] == {"name": "order_no", "type": "String", "nullable": False, "unique": True, "max_length": 20}
    assert f["id"]["primary_key"] and f["buyer_id"]["foreign_key"] == "User"
    assert [(t.name, t.kind, t.covers) for t in b.tests] == [("OrderTest.reads", "integration", ["GET /orders/1"])]


# ---------------------------------------------------------------- Go
def test_gin_groups_across_packages(repo):
    b = repo({
        "go.mod": "module example.com/shop\n\nrequire github.com/gin-gonic/gin v1.10.0\n",
        "main.go": """
            package main
            import ("github.com/gin-gonic/gin"; "example.com/shop/items"; "example.com/shop/users")
            const base = "/api"
            func main() {
                r := gin.Default()
                r.GET("/health", func(c *gin.Context) { c.Status(200) })
                api := r.Group(base + "/v1")
                items.Register(api)
                admin := api.Group("/admin", RequireRole("admin"))
                h := users.NewHandler()
                h.Register(admin)
                r.POST(pathFromEnv(), nil)
            }
        """,
        "items/routes.go": """
            package items
            import "github.com/gin-gonic/gin"
            func Register(g *gin.RouterGroup) {
                g.GET("/items/:id", get)
                g.Use(AuthRequired())
                g.POST("/items", create)
            }
            func get(c *gin.Context) { load() }
            func create(c *gin.Context) {}
        """,
        "users/h.go": """
            package users
            import "github.com/gin-gonic/gin"
            type Handler struct{}
            func NewHandler() *Handler { return &Handler{} }
            func (h *Handler) Register(g *gin.RouterGroup) { g.DELETE("/users/:id", h.remove) }
            func (h *Handler) remove(c *gin.Context) {}
        """,
        "lost/l.go": """
            package lost
            import "github.com/gin-gonic/gin"
            func Attach(g *gin.RouterGroup) { g.GET("/lost", nil) }
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/health"), ("GET", "/api/v1/items/{id}"), ("POST", "/api/v1/items"),
                      ("DELETE", "/api/v1/admin/users/{id}"), ("GET", "/lost")}
    assert r["GET", "/api/v1/items/{id}"].auth == [] and r["POST", "/api/v1/items"].auth == ["AuthRequired"]
    assert r["DELETE", "/api/v1/admin/users/{id}"].auth == ["AuthRequired", "RequireRole(admin)"]
    assert r["GET", "/api/v1/items/{id}"].handler == "items/routes.go::get"
    assert r["DELETE", "/api/v1/admin/users/{id}"].handler == "users/h.go::Handler.remove"
    assert noted(b, "Attach()") and noted(b, "computed at run time") and "Gin" in b.frameworks


def test_chi_echo_and_net_http(repo):
    b = repo({
        "chi.go": """
            package a
            import ("net/http"; "github.com/go-chi/chi/v5")
            type Server struct { router chi.Router }
            func New() *Server { s := &Server{router: chi.NewRouter()}; s.routes(); return s }
            func (s *Server) routes() {
                s.router.Route("/orders", func(r chi.Router) {
                    r.Use(requireLogin)
                    r.Get("/{id:[0-9]+}", s.order)
                    r.With(requireAdmin).Delete("/{id}", s.order)
                })
                s.router.Mount("/reports", reports())
            }
            func reports() http.Handler { r := chi.NewRouter(); r.Get("/", list); return r }
            func (s *Server) order(w http.ResponseWriter, r *http.Request) {}
            func list(w http.ResponseWriter, r *http.Request) {
                if r.Header.Get("X") == "" { http.Error(w, "no", http.StatusForbidden); return }
            }
        """,
        "e/echo.go": """
            package e
            import "github.com/labstack/echo/v4"
            func Start() {
                e := echo.New()
                g := e.Group("/v2")
                g.GET("/x/:id", show, verifyToken)
                g.Use(jwtAuth())
            }
            func show(c echo.Context) error { return nil }
        """,
        "std/std.go": """
            package std
            import "net/http"
            func Run() {
                api := http.NewServeMux()
                api.HandleFunc("GET /things/{id}", thing)
                mux := http.NewServeMux()
                mux.Handle("/api/", http.StripPrefix("/api", api))
                mux.Handle("/secret", requireAuth(http.HandlerFunc(thing)))
                http.HandleFunc("/ping", thing)
            }
            func thing(w http.ResponseWriter, r *http.Request) {}
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/orders/{id}"), ("DELETE", "/orders/{id}"), ("GET", "/reports"), ("GET", "/v2/x/{id}"),
                      ("GET", "/api/things/{id}"), (None, "/secret"), (None, "/ping")}
    assert r["DELETE", "/orders/{id}"].auth == ["requireLogin", "requireAdmin"]
    assert r["GET", "/orders/{id}"].handler == "chi.go::Server.order"
    assert r["GET", "/reports"].auth == ["inline:403"]
    assert r["GET", "/v2/x/{id}"].auth == ["jwtAuth", "verifyToken"]
    assert r[None, "/secret"].auth == ["requireAuth"] and r[None, "/secret"].handler == "std/std.go::thing"


def test_gorm_models_and_go_tests(repo):
    b = repo({
        "m/m.go": """
            package m
            import "gorm.io/gorm"
            type Order struct {
                gorm.Model
                Number string `gorm:"column:order_no;not null;uniqueIndex;size:20" json:"n"`
                UserID uint
                User   User
                Cache  int `gorm:"-"`
            }
            type User struct { Name string `gorm:"not null"`; Orders []Order }
            type Plain struct { X int }
            func (Order) TableName() string { return "shop_orders" }
            func Total(o Order) int { return 0 }
        """,
        "m/m_test.go": """
            package m
            import ("testing"; "net/http/httptest")
            func TestTotal(t *testing.T) { Total(Order{}); httptest.NewRequest("GET", "/orders?x=1", nil) }
            func Testing(t *testing.T) {}
            func helper(t *testing.T) {}
        """,
    })
    m = models(b)
    assert set(m) == {"Order", "User"} and m["Order"].table == "shop_orders" and m["Order"].relationships == ["User"]
    assert fields(m["Order"])["order_no"] == {"name": "order_no", "type": "string", "nullable": False, "unique": True, "max_length": 20}
    assert "Cache" not in fields(m["Order"]) and m["User"].relationships == ["Order"]
    assert [(t.name, t.covers) for t in b.tests] == [("TestTotal", ["GET /orders", "m/m.go::Total"])]


# ---------------------------------------------------------------- Rust
def test_axum_nesting_layers_and_extractors(repo):
    b = repo({
        "Cargo.toml": '[package]\nname = "shop"\n[dependencies]\naxum = "0.8"\n',
        "src/main.rs": """
            mod users;
            use axum::{Router, routing::{get, post}, middleware};
            #[tokio::main]
            async fn main() {
                let api = Router::new()
                    .route("/items/{id}", get(show).delete(remove))
                    .route_layer(middleware::from_fn(require_auth))
                    .route("/items", post(create));
                let app = Router::new().nest("/api", api).nest("/users", users::routes()).route(PATH, get(show));
                axum::serve(listener, app.with_state(state)).await.unwrap();
            }
            async fn show(Path(id): Path<u32>) -> Json<Item> { todo!() }
            async fn remove(user: AuthUser, State(cfg): State<AuthConfig>) {}
            async fn create(Json(b): Json<AuthBody>) -> StatusCode { if b.bad { return StatusCode::FORBIDDEN; } StatusCode::OK }
        """,
        "src/users.rs": """
            use axum::{Router, routing::get};
            pub fn routes() -> Router { Router::new().route("/:id", get(one)) }
            async fn one() {}
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/api/items/{id}"), ("DELETE", "/api/items/{id}"), ("POST", "/api/items"), ("GET", "/users/{id}")}
    assert r["GET", "/api/items/{id}"].auth == ["require_auth"]
    assert r["DELETE", "/api/items/{id}"].auth == ["require_auth", "extractor:AuthUser"]
    assert r["POST", "/api/items"].auth == ["inline:403"]
    assert r["GET", "/users/{id}"].handler == "src/users.rs::one" and noted(b, "computed at run time")


def test_actix_scopes_macros_and_configuration(repo):
    b = repo({
        "Cargo.toml": '[package]\nname = "shop"\n[dependencies]\nactix-web = "4"\n',
        "src/main.rs": """
            use actix_web::{get, web, App, HttpServer};
            #[get("/ping")]
            async fn ping() -> &'static str { "pong" }
            #[get("/orphan")]
            async fn orphan() -> &'static str { "x" }
            #[actix_web::main]
            async fn main() -> std::io::Result<()> {
                HttpServer::new(move || {
                    App::new().service(ping)
                        .service(web::scope("/admin").route("/stats", web::get().to(stats)).wrap(HttpAuthentication::bearer(check)))
                        .configure(orders)
                }).bind(("0.0.0.0", 80))?.run().await
            }
            async fn stats() {}
            fn orders(cfg: &mut web::ServiceConfig) {
                cfg.service(web::resource("/orders/{id}").route(web::get().to(stats)).route(web::put().to(stats)));
            }
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/ping"), ("GET", "/orphan"), ("GET", "/admin/stats"), ("GET", "/orders/{id}"), ("PUT", "/orders/{id}")}
    assert r["GET", "/admin/stats"].auth == ["HttpAuthentication"] and r["GET", "/ping"].handler == "src/main.rs::ping"
    assert noted(b, "orphan() is never registered")


def test_diesel_sea_orm_and_rust_tests(repo):
    b = repo({
        "src/schema.rs": """
            diesel::table! {
                posts (id) {
                    id -> Int4,
                    #[max_length = 20]
                    title -> Nullable<Varchar>,
                    user_id -> Int4,
                }
            }
            diesel::joinable!(posts -> users (user_id));
        """,
        "src/entity/cake.rs": """
            #[derive(Clone, DeriveEntityModel)]
            #[sea_orm(table_name = "cakes")]
            pub struct Model {
                #[sea_orm(primary_key)]
                pub id: i32,
                #[sea_orm(unique)]
                pub name: Option<String>,
            }
            pub enum Relation {
                #[sea_orm(has_many = "super::fruit::Entity")]
                Fruit,
            }
        """,
        "src/lib.rs": """
            pub fn add(a: i32) -> i32 { a }
            #[cfg(test)]
            mod tests {
                #[test]
                fn adds() { assert_eq!(super::add(1), 1); let r = add(2); }
                #[tokio::test]
                async fn asks() { let q = Request::builder().method("POST").uri("/x?y=1").body(()); }
                fn helper() {}
            }
        """,
    })
    m = models(b)
    assert fields(m["posts"])["title"] == {"name": "title", "type": "Nullable<Varchar>", "nullable": True}
    assert fields(m["posts"])["user_id"]["foreign_key"] == "users" and m["posts"].relationships == ["users"]
    assert m["cake"].table == "cakes" and m["cake"].relationships == ["fruit"] and fields(m["cake"])["name"]["unique"]
    assert {(t.name, tuple(t.covers)) for t in b.tests} == {("adds", ("src/lib.rs::add",)), ("asks", ("POST /x",))}


# ---------------------------------------------------------------- PHP
def test_laravel_groups_resources_and_controllers(repo):
    b = repo({
        "composer.json": '{"require": {"laravel/framework": "^11.0"}}',
        "routes/api.php": """
            <?php
            use App\\Http\\Controllers\\OrderController;
            Route::middleware('auth:sanctum')->prefix('v1')->group(function () {
                Route::get('/orders/{order?}', [OrderController::class, 'show'])->middleware('can:view,order');
                Route::apiResource('order-items', ItemController::class)->only(['index', 'update']);
                Route::post('/open', 'OrderController@open')->withoutMiddleware('auth:sanctum');
            });
            Route::group(['prefix' => 'admin', 'middleware' => ['auth', 'throttle:5']], function () {
                Route::match(['get', 'post'], '/x', fn () => 1);
                Route::get($dynamic, fn () => 1);
            });
        """,
        "routes/web.php": "<?php\nrequire __DIR__.'/shop.php';\nRoute::get('/secret', function () { abort_unless(ok(), 403); });\n",
        "routes/shop.php": "<?php\nRoute::controller(OrderController::class)->group(function () { Route::get('/mine', 'mine'); });\n",
        "routes/extra.php": "<?php\nRoute::get('/lost', fn () => 1);\n",
        "app/Http/Controllers/OrderController.php": """
            <?php
            namespace App\\Http\\Controllers;
            class OrderController extends Controller {
                public function __construct() { $this->middleware('auth')->only(['mine']); }
                public function show() {}
                public function open() {}
                public function mine() { $this->authorize('view'); }
            }
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/api/v1/orders/{order}"), ("GET", "/api/v1/order-items"), ("PUT", "/api/v1/order-items/{order_item}"),
                      ("PATCH", "/api/v1/order-items/{order_item}"), ("POST", "/api/v1/open"), ("GET", "/api/admin/x"),
                      ("POST", "/api/admin/x"), ("GET", "/mine"), ("GET", "/secret"), ("GET", "/lost")}
    assert r["GET", "/api/v1/orders/{order}"].auth == ["auth:sanctum", "can:view,order"]
    assert r["GET", "/api/v1/orders/{order}"].handler == "app/Http/Controllers/OrderController.php::OrderController.show"
    assert r["POST", "/api/v1/open"].auth == [] and r["GET", "/api/admin/x"].auth == ["auth"]
    assert r["GET", "/mine"].auth == ["auth", "authorize(view)"] and r["GET", "/secret"].auth == ["inline:403"]
    assert noted(b, "routes/extra.php") and noted(b, "computed at run time") and "Laravel" in b.frameworks


def test_symfony_attributes_docblocks_and_access_control(repo):
    b = repo({
        "composer.json": '{"require": {"symfony/framework-bundle": "7.1"}}',
        "config/packages/security.yaml": """
            security:
              access_control:
                - { path: ^/admin/login, roles: PUBLIC_ACCESS }
                - { path: ^/admin, roles: ROLE_ADMIN }
        """,
        "src/Controller/A.php": """
            <?php
            use Symfony\\Component\\Routing\\Attribute\\Route;
            #[Route('/admin')]
            #[IsGranted('ROLE_USER')]
            class A extends AbstractController {
                #[Route('/users/{id<\\d+>}', name: 'u', methods: ['GET', 'DELETE'])]
                public function users(int $id): Response { $this->denyAccessUnlessGranted('EDIT', $id); }
            }
        """,
        "src/Controller/B.php": """
            <?php
            use Symfony\\Component\\Routing\\Annotation\\Route;
            class B {
                /**
                 * @Route("/admin/login", methods={"POST"})
                 */
                public function login() {}
            }
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/admin/users/{id}"), ("DELETE", "/admin/users/{id}"), ("POST", "/admin/login")}
    assert r["GET", "/admin/users/{id}"].auth == ["IsGranted(ROLE_USER)", "denyAccessUnlessGranted(EDIT)", "access_control(ROLE_ADMIN)"]
    assert r["POST", "/admin/login"].auth == []


def test_eloquent_doctrine_and_php_tests(repo):
    b = repo({
        "database/migrations/2024_create.php": """
            <?php
            return new class extends Migration {
                public function up(): void {
                    Schema::create('orders', function (Blueprint $table) {
                        $table->id();
                        $table->string('number', 20)->unique();
                        $table->foreignId('user_id')->nullable()->constrained();
                        $table->timestamps();
                    });
                    Schema::create('audit', function (Blueprint $table) { $table->text('body'); });
                }
                public function down(): void { Schema::dropIfExists('orders'); }
            };
        """,
        "app/Models/Order.php": """
            <?php
            use Illuminate\\Database\\Eloquent\\Model;
            class Order extends Model {
                public function user() { return $this->belongsTo(User::class); }
            }
        """,
        "src/Entity/Product.php": """
            <?php
            use Doctrine\\ORM\\Mapping as ORM;
            #[ORM\\Entity]
            #[ORM\\Table(name: 'products')]
            class Product {
                #[ORM\\Id]
                #[ORM\\Column]
                private ?int $id = null;
                #[ORM\\Column(length: 50, nullable: true)]
                private ?string $title;
                #[ORM\\ManyToOne(targetEntity: Category::class)]
                private $category;
            }
        """,
        "tests/Feature/OrderTest.php": """
            <?php
            class OrderTest extends TestCase {
                public function test_lists() { $this->getJson('/api/orders?x=1')->assertOk(); }
                #[Test]
                public function stores() { $this->json('POST', '/api/orders', []); }
                public function helper() {}
            }
        """,
        "tests/PestTest.php": "<?php\nit('adds', function () { expect(1)->toBe(1); });\n",
    })
    m = models(b)
    f = fields(m["Order"])
    assert m["Order"].table == "orders" and m["Order"].relationships == ["User"]
    assert f["number"] == {"name": "number", "type": "string", "nullable": False, "unique": True, "max_length": 20}
    assert f["user_id"]["foreign_key"] == "users" and f["id"]["primary_key"] and "created_at" in f
    assert m["audit"].fields[0]["name"] == "body"
    assert m["Product"].table == "products" and m["Product"].relationships == ["Category"]
    assert fields(m["Product"])["title"] == {"name": "title", "type": "string", "nullable": True, "max_length": 50}
    assert {(t.name, tuple(t.covers)) for t in b.tests} == {
        ("OrderTest.test_lists", ("GET /api/orders",)), ("OrderTest.stores", ("POST /api/orders",)), ("adds", ())}


# ---------------------------------------------------------------- C#
def test_aspnet_controllers(repo):
    b = repo({
        "Shop.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web"><ItemGroup><PackageReference Include="xunit" Version="2.9" /></ItemGroup></Project>',
        "Program.cs": 'app.MapControllerRoute(name: "default", pattern: "{controller=Home}/{action=Index}/{id?}");\n',
        "Controllers/ItemsController.cs": """
            [ApiController]
            [Route("api/[controller]")]
            [Authorize]
            public class ItemsController : ControllerBase {
                [HttpGet("{id:int}")]
                [AllowAnonymous]
                public IActionResult Get(int id) => Ok();
                [HttpPost, Authorize(Roles = "Admin")]
                public IActionResult Create(Item i) { if (i.Bad) return Forbid(); return Ok(); }
                [HttpDelete("/raw/{*path}")]
                public IActionResult Raw(string path) => Ok();
                [HttpGet(Dynamic())]
                public IActionResult Lost() => Ok();
                [NonAction]
                public void Helper() {}
                private void Hidden() {}
            }
        """,
        "Controllers/HomeController.cs": """
            public class HomeController : Controller {
                public IActionResult About(int id) => View();
            }
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/api/Items/{id}"), ("POST", "/api/Items"), ("DELETE", "/raw/{path}"), (None, "/Home/About/{id}")}
    assert r["GET", "/api/Items/{id}"].auth == [] and r["POST", "/api/Items"].auth == ["Authorize", "Authorize(Admin)", "inline:403"]
    assert r["POST", "/api/Items"].handler == "Controllers/ItemsController.cs::ItemsController.Create"
    assert noted(b, "computed at run time") and {"ASP.NET Core", "xUnit"} <= set(b.frameworks)


def test_minimal_apis_across_files(repo):
    b = repo({
        "Program.cs": """
            var builder = WebApplication.CreateBuilder(args);
            var app = builder.Build();
            app.MapGet("/ping", () => "pong");
            var admin = app.MapGroup("/admin").RequireAuthorization("AdminOnly");
            admin.MapDelete("/users/{id:guid}", Users.Remove);
            admin.MapGet("/open", () => 1).AllowAnonymous();
            app.MapGroup("/orders").MapOrders();
            app.MapMethods("/m", new[] { "GET", "PUT" }, () => 1).RequireAuthorization();
            app.Run();
        """,
        "Orders.cs": """
            public static class Orders {
                public static RouteGroupBuilder MapOrders(this RouteGroupBuilder group) {
                    group.MapPost("/", (Order o) => 1).RequireAuthorization();
                    return group;
                }
                public static void MapLost(this IEndpointRouteBuilder e) { e.MapGet("/lost", () => 1); }
            }
        """,
        "Users.cs": "public class Users { public static IResult Remove(Guid id) { return null; } }\n",
    })
    r = routes(b)
    assert set(r) == {("GET", "/ping"), ("DELETE", "/admin/users/{id}"), ("GET", "/admin/open"), ("POST", "/orders"),
                      ("GET", "/m"), ("PUT", "/m"), ("GET", "/lost")}
    assert r["DELETE", "/admin/users/{id}"].auth == ["RequireAuthorization(AdminOnly)"]
    assert r["DELETE", "/admin/users/{id}"].handler == "Users.cs::Users.Remove"
    assert r["GET", "/admin/open"].auth == [] and r["POST", "/orders"].auth == ["RequireAuthorization"] == r["PUT", "/m"].auth
    assert noted(b, "MapLost()")


def test_ef_core_and_dotnet_tests(repo):
    b = repo({
        "Data.cs": """
            public class ShopContext : DbContext {
                public DbSet<Order> Orders { get; set; }
                public DbSet<Customer> Customers { get; set; }
                protected override void OnModelCreating(ModelBuilder m) { m.Entity<Customer>().ToTable("crm_customers"); }
            }
            public class Order {
                public int Id { get; set; }
                [Required, MaxLength(20)] public string? Number { get; set; }
                public int CustomerId { get; set; }
                public Customer Customer { get; set; }
                [NotMapped] public int Cached { get; set; }
            }
            public class Customer { public Guid Id { get; set; } public List<Order> Orders { get; set; } }
            public class Money { public static int Add(int a) => a; }
        """,
        "Tests/OrderTests.cs": """
            using Xunit;
            public class OrderTests {
                [Fact] public async Task Reads() { await client.GetAsync("/api/orders?x=1"); Money.Add(1); }
                [Theory, InlineData(1)] public void Many(int x) {}
                public void Helper() {}
            }
        """,
    })
    m = models(b)
    f = fields(m["Order"])
    assert m["Order"].table == "Orders" and m["Customer"].table == "crm_customers" and set(m) == {"Order", "Customer"}
    assert f["Number"] == {"name": "Number", "type": "string?", "nullable": False, "max_length": 20}
    assert f["CustomerId"]["foreign_key"] == "Customer" and "Cached" not in f and m["Customer"].relationships == ["Order"]
    assert {(t.name, tuple(t.covers)) for t in b.tests} == {
        ("OrderTests.Reads", ("Data.cs::Money.Add", "GET /api/orders")), ("OrderTests.Many", ())}


def test_a_changed_or_empty_source_file_never_breaks_the_analysis(repo):
    b = repo({"A.java": "class {{{", "a.go": "func (", "a.rs": "fn x( {", "a.php": "<?php Route::", "a.cs": "class X : {", "empty.go": ""})
    assert b.routes == [] and noted(b, "could not read")
