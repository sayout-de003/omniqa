"""Fixture repositories are written to tmp_path. Nothing in them is ever executed."""

import textwrap

import pytest
from omniqa_worker.repo.analyze import analyze_tree


@pytest.fixture
def repo(tmp_path):
    def make(files: dict[str, str]):
        for path, text in files.items():
            p = tmp_path / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(textwrap.dedent(text).lstrip("\n"))
        return analyze_tree(tmp_path)

    return make


def routes(bundle, kind="backend"):
    return {(r.method, r.path): r for r in bundle.routes if r.kind == kind}


def rules(bundle):
    return {(i.rule, i.ref.path) for i in bundle.static_issues}


def test_fastapi_prefixes_guards_and_handlers_across_files(repo):
    b = repo({
        "requirements.txt": "fastapi==0.115.0\n# comment\nuvicorn[standard]>=0.30\n",
        "app/__init__.py": "",
        "app/deps.py": """
            from typing import Annotated
            from fastapi import Depends
            def get_db(): ...
            def get_current_user(): ...
            def require_admin(): ...
            CurrentUser = Annotated[dict, Depends(get_current_user)]
        """,
        "app/items.py": """
            from fastapi import APIRouter, Depends, HTTPException
            from .deps import CurrentUser, get_db, require_admin
            from . import store
            router = APIRouter(prefix="/items")
            @router.get("/{item_id:int}")
            def read(item_id: int, db=Depends(get_db)):
                return store.load(item_id)
            @router.post("")
            def create(user: CurrentUser): ...
            @router.delete("/{item_id}", dependencies=[Depends(require_admin)])
            def remove(item_id: int): ...
            @router.put("/{item_id}")
            def update(item_id: int):
                if not allowed():
                    raise HTTPException(status_code=403)
        """,
        "app/store.py": "def load(item_id):\n    return item_id\n",
        "app/main.py": """
            from fastapi import FastAPI
            from app.items import router as items_router
            app = FastAPI()
            app.include_router(items_router, prefix="/api")
            @app.get("/health")
            def health(): ...
        """,
    })
    r = routes(b)
    assert set(r) == {("GET", "/api/items/{item_id}"), ("POST", "/api/items"), ("DELETE", "/api/items/{item_id}"),
                      ("PUT", "/api/items/{item_id}"), ("GET", "/health")}
    assert r["GET", "/api/items/{item_id}"].auth == []  # get_db is not a guard
    assert r["POST", "/api/items"].auth == ["get_current_user"]
    assert r["DELETE", "/api/items/{item_id}"].auth == ["require_admin"]
    assert r["PUT", "/api/items/{item_id}"].auth == ["inline:403"]
    assert r["POST", "/api/items"].handler == "app/items.py::create"
    read = next(s for s in b.symbols if s.id == "app/items.py::read")
    assert "app/store.py::load" in read.calls
    assert ("app/items.py", "app/store.py") in b.imports
    assert "FastAPI" in b.frameworks
    assert {"name": "uvicorn", "version": ">=0.30", "ecosystem": "pypi", "manifest": "requirements.txt"} in b.dependencies


def test_router_that_is_never_included_is_disclosed(repo):
    b = repo({"a.py": "from fastapi import APIRouter\nr = APIRouter()\n@r.get('/x')\ndef x(): ...\n"})
    assert ("GET", "/x") in routes(b)
    assert any("never included" in u for u in b.unresolved)


def test_flask_blueprints_and_login_redirect(repo):
    b = repo({
        "app.py": """
            from flask import Flask, redirect, session
            from admin import bp
            def create_app():
                app = Flask(__name__)
                app.register_blueprint(bp, url_prefix="/admin")
                @app.route("/profile/<int:user_id>", methods=["GET", "POST"])
                def profile(user_id):
                    if "user" not in session:
                        return redirect("/login")
                @app.get("/logout")
                def logout():
                    return redirect("/login")
                return app
        """,
        "admin.py": """
            from flask import Blueprint
            from flask_login import login_required
            bp = Blueprint("admin", __name__)
            @bp.route("/users")
            @login_required
            def users(): ...
            @bp.post("/purge")
            def purge(): ...
        """,
    })
    r = routes(b)
    assert r["POST", "/profile/{user_id}"].auth == ["inline:redirect_to_login"]
    assert r["GET", "/logout"].auth == []
    assert r["GET", "/admin/users"].auth == ["login_required"]
    issue = next(i for i in b.static_issues if i.rule == "missing-auth-guard")
    assert "/admin/purge" in issue.title and issue.confidence == "medium"


def test_django_includes_views_and_rest_framework(repo):
    b = repo({
        "site/urls.py": """
            from django.contrib import admin
            from django.urls import include, path
            from shop import views
            from rest_framework.routers import DefaultRouter
            router = DefaultRouter()
            router.register("orders", views.OrderViewSet)
            urlpatterns = [path("admin/", admin.site.urls), path("shop/", include("shop.urls")),
                           path("api/", include(router.urls))]
        """,
        "shop/__init__.py": "",
        "shop/urls.py": """
            from django.urls import path
            from . import views
            urlpatterns = [path("<int:pk>/", views.detail), path("new/", views.Create.as_view())]
        """,
        "shop/views.py": """
            from django.contrib.auth.decorators import login_required
            from django.contrib.auth.mixins import LoginRequiredMixin
            from rest_framework import viewsets
            from rest_framework.permissions import IsAuthenticated
            @login_required
            def detail(request, pk): ...
            class Create(LoginRequiredMixin, View):
                def get(self, request): ...
                def post(self, request): ...
            class OrderViewSet(viewsets.ModelViewSet):
                permission_classes = [IsAuthenticated]
        """,
        "shop/models.py": """
            from django.db import models
            class Order(models.Model):
                email = models.EmailField(unique=True)
                owner = models.ForeignKey("User", on_delete=models.CASCADE)
        """,
    })
    r = routes(b)
    assert r[None, "/shop/{pk}"].auth == ["login_required"]
    assert r["POST", "/shop/new"].auth == ["LoginRequiredMixin"]
    assert r["DELETE", "/api/orders/{id}"].auth == ["IsAuthenticated"]
    order = next(m for m in b.models if m.name == "Order")
    assert order.relationships == ["User"] and order.fields[0]["unique"] is True
    assert any("Django admin" in u for u in b.unresolved)


def test_express_mounts_route_chains_and_middleware_order(repo):
    b = repo({
        "package.json": '{"dependencies": {"express": "^4.19.0"}, "devDependencies": {"jest": "^29.0.0"}}',
        "src/app.js": """
            const express = require("express");
            const users = require("./users");
            const { requireAdmin } = require("./auth");
            const app = express();
            app.get("/open", (req, res) => res.send("ok"));
            app.use("/users", users);
            app.use("/admin", requireAdmin);
            app.get("/admin/stats", stats);
            function stats(req, res) {}
            module.exports = app;
        """,
        "src/users.js": """
            const router = require("express").Router();
            const express = require("express");
            const r = express.Router();
            const { requireRole } = require("./auth");
            r.route("/:id").get(show).delete(requireRole("admin"), remove);
            function show(req, res) {}
            function remove(req, res) {}
            module.exports = r;
        """,
        "src/auth.js": "exports.requireAdmin = (q, s, n) => n();\n",
        "src/app.test.js": """
            const request = require("supertest");
            const app = require("./app");
            it("shows a user", async () => { await request(app).get("/users/1").expect(200); });
        """,
    })
    r = routes(b)
    assert r["GET", "/open"].auth == []
    assert r["GET", "/admin/stats"].auth == ["requireAdmin"]
    assert r["GET", "/admin/stats"].handler == "src/app.js::stats"
    assert r["DELETE", "/users/{id}"].auth == ["requireRole(admin)"]
    assert r["GET", "/users/{id}"].auth == []
    assert [(t.name, t.kind, t.covers) for t in b.tests] == [("shows a user", "integration", ["GET /users/1"])]


def test_next_and_react_router(repo):
    b = repo({
        "web/package.json": '{"dependencies": {"next": "15.0.0", "react": "19.0.0"}}',
        "web/app/(shop)/items/[id]/page.tsx": "export default function Page() { return <main>Hi</main>; }\n",
        "web/app/api/items/route.ts": "export async function POST(req: Request) { await getServerSession(); }\n",
        "spa/App.tsx": """
            import { Routes, Route } from "react-router-dom";
            import { Home } from "./Home";
            export function App() {
              return <Routes>
                <Route path="/" element={<Home />} />
                <Route path="/team" element={<RequireAuth />}><Route path=":id" element={<Home />} /></Route>
              </Routes>;
            }
        """,
        "spa/Home.tsx": """
            export const Home = () => { fetch(`/api/items/${itemId}`, { method: "DELETE" }); return <p>Hi</p>; };
        """,
    })
    front = routes(b, "frontend")
    assert {p for _, p in front} == {"/items/{id}", "/", "/team/{id}"}
    assert front[None, "/team/{id}"].auth == ["RequireAuth"]
    assert front[None, "/"].handler == "spa/Home.tsx::Home"
    assert routes(b)["POST", "/api/items"].auth == ["getServerSession"]
    assert [(c.method, c.path) for c in b.api_calls] == [("DELETE", "/api/items/{itemId}")]
    assert "Home" in {c.name for c in b.components}


@pytest.mark.parametrize(("path", "source", "symbol", "call"), [
    ("A.java", "class A { void run() { helper(); } void helper() {} }", "A.java::A.run", "helper"),
    ("a.go", "package a\nfunc (s *Shop) Run() { help() }\nfunc help() {}\n", "a.go::Shop.Run", "a.go::help"),
    ("a.rs", "struct S;\nimpl S { fn run(&self) { help(); } }\nfn help() {}\n", "a.rs::S.run", "a.rs::help"),
    ("a.php", "<?php class A { function run() { help(); } } function help() {}", "a.php::A.run", "a.php::help"),
    ("A.cs", "class A { void Run() { Help(); } void Help() {} }", "A.cs::A.Run", "Help"),
    ("a.ts", "export class A { run() { this.help(); } help() {} }", "a.ts::A.run", "a.ts::A.help"),
])
def test_symbols_and_calls_in_every_supported_language(repo, path, source, symbol, call):
    b = repo({path: source})
    found = {s.id: s for s in b.symbols}
    assert symbol in found and call in found[symbol].calls


def test_unsupported_depth_is_disclosed(repo):
    b = repo({"b.rb": "def x; end\n", "c.py": "import importlib\nimportlib.import_module(name)\n",
              "d.py": "def broken(:\n"})
    text = "\n".join(b.unresolved)
    for expected in ("ruby files were counted", "dynamic import", "d.py is not valid"):
        assert expected in text


def test_models_from_sqlalchemy_sql_prisma_and_mongoose(repo):
    b = repo({
        "m.py": """
            class User(Base):
                __tablename__ = "users"
                id: Mapped[int] = mapped_column(primary_key=True)
                team_id = Column(Integer, ForeignKey("teams.id"), nullable=False)
        """,
        "schema.sql": "CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, price NUMERIC(10, 2) NOT NULL,\n"
                      " user_id INT REFERENCES users(id), UNIQUE (id, user_id));",
        "schema.prisma": "model Post {\n  id Int @id\n  author User\n  title String?\n}\nmodel User {\n  id Int @id\n}\n",
        "pet.js": "const mongoose = require('mongoose');\nconst s = new mongoose.Schema({ name: { type: String, required: true } });\n"
                  "mongoose.model('Pet', s);\n",
    })
    by = {(m.ref.path, m.name): m for m in b.models}
    assert by["m.py", "User"].relationships == ["teams.id"]
    orders = {f["name"]: f for f in by["schema.sql", "orders"].fields}
    assert set(orders) == {"id", "price", "user_id"}
    assert orders["price"]["nullable"] is False and orders["user_id"]["foreign_key"] == "users.id"
    assert by["schema.prisma", "Post"].relationships == ["User"]
    assert by["pet.js", "Pet"].fields == [{"name": "name", "type": "String", "nullable": False, "unique": False}]


def test_issues_have_source_refs_and_safe_code_is_quiet(repo):
    b = repo({
        "bad.py": """
            def find(db, q):
                sql = f"SELECT * FROM users WHERE name = '{q}'"
                return db.execute(sql)
        """,
        "good.py": """
            def find(db, q):
                return db.execute("SELECT * FROM users WHERE name = ?", (q,))
        """,
        "bad.js": "function f(q) { db.query(`SELECT * FROM t WHERE id = ${q}`); el.innerHTML = q; }\n",
        "good.js": "function f(q) { db.query('SELECT * FROM t WHERE id = $1', [q]); el.innerHTML = '<b>x</b>'; }\n",
    })
    assert rules(b) == {("sql-string-building", "bad.py"), ("sql-string-building", "bad.js"), ("inner-html", "bad.js")}
    issue = next(i for i in b.static_issues if i.ref.path == "bad.py")
    assert issue.ref.line_start == 3 and "execute" in issue.ref.excerpt


def test_secrets_are_reported_but_never_leave_the_worker(repo):
    key = "AKIA" + "QWERTYUIOPASDFGH"
    b = repo({
        "conf.py": f'def connect():\n    aws = "{key}"\n    db_password = "tr0ub4dor&3xyz"\n',
        ".env": "STRIPE_KEY=sk_live_doNotLeakThisValue123\n", "use.js": "const u = process.env.API_URL;\n",
    })
    dumped = b.model_dump_json()
    for secret in (key, "tr0ub4dor", "doNotLeakThis"):
        assert secret not in dumped
    assert {"secret-aws_access_key", "secret-hardcoded_credential"} <= {i.rule for i in b.static_issues}
    assert {"STRIPE_KEY", "API_URL"} <= set(b.config_keys)


def test_links_large_and_ignored_files_are_not_read(repo, tmp_path):
    outside = tmp_path.parent / "outside-secret.py"
    outside.write_text("SECRET_MARKER = 1\n")
    (tmp_path / "link.py").symlink_to(outside)
    b = repo({"ok.py": "x = 1\n", "node_modules/p/i.js": "function hidden() {}\n", "big.py": "x = 1\n" * 200_000})
    assert [f["path"] for f in b.files] == ["ok.py"]
    assert any("big.py was skipped" in u for u in b.unresolved)


def test_controls_are_found_in_templates_and_components(repo):
    b = repo({"web/list.html": """
        <h1>Items</h1>
        <button id="export"
                class="{% if x > 1 %}big{% endif %}">Export</button>
        <a href="/x">{{ name }}</a>
        """, "src/Save.jsx": "export const Save = () => <button onClick={() => save()} aria-label=\"Save it\">Save</button>;\n",
        "bad.html": "<button " + "{% " * 5000})
    found = {(e.path, e.text or e.attributes.get("id")): e for e in b.elements}
    export = found["web/list.html", "Export"]
    assert (export.line_start, export.line_end, export.attributes) == (2, 3, {"id": "export"})
    assert found["src/Save.jsx", "Save"].attributes == {"aria-label": "Save it"} and len(b.elements) == 2
