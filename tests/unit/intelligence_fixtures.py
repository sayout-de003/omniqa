"""A small invented shop, described the way the workers describe an application."""

from omniqa_contracts.discovery import (
    AnalysisBundle,
    ControlInfo,
    DiscoveryBundle,
    FormInfo,
    ModelInfo,
    Observation,
    ObservedRequest,
    PageState,
    RouteInfo,
    SourceRef,
    SymbolInfo,
    TestInfo,
)
from omniqa_contracts.scenario import Target


def field(name, **kw):
    kw.setdefault("kind", "input")
    kw.setdefault("input_type", "text")
    return ControlInfo(name=name.capitalize(), field_name=name, target=Target(label=name.capitalize()), **kw)


def button(name, kind="button", **kw):
    return ControlInfo(kind=kind, name=name, target=Target(role="button", name=name), **kw)


def form(key, purpose, fields, submit="Save"):
    return FormInfo(key=key, purpose=purpose, method="post", action=f"/{key}", fields=fields, submit=button(submit))


def discovery(**kw) -> DiscoveryBundle:
    base = "https://shop.example.com"
    pages = [
        PageState(key="login", url=f"{base}/login", route="/login", heading="Sign in", roles=["guest"], status=200, forms=[
            form("login", "login", [field("username", required=True), field("password", input_type="password", required=True)], "Sign in")]),
        PageState(key="gadgets", url=f"{base}/gadgets", route="/gadgets", heading="Gadgets", roles=["member", "admin"], status=200,
                  controls=[button("Log out")], forms=[form("search", "search", [field("q")], "Search")]),
        PageState(key="new", url=f"{base}/gadgets/new", route="/gadgets/new", heading="New gadget", roles=["member", "admin"], status=200, forms=[
            form("create", "create", [field("name", required=True), field("price", input_type="number", required=True, attributes={"min": "0"}),
                                      field("quantity", input_type="number"), field("email", input_type="email")])]),
        PageState(key="admin", url=f"{base}/admin/users", route="/admin/users", heading="All users", roles=["admin"], status=200),
    ]
    requests = [ObservedRequest(method="GET", url=f"{base}/api/gadgets", route="/api/gadgets", status=200, page_key="gadgets", role="member", resource_type="fetch")]
    return DiscoveryBundle(**{"base_url": base, "pages": pages, "requests": requests, "login_ok": {"member": True, "admin": True}} | kw)


def analysis() -> AnalysisBundle:
    def ref(path, a, b, **kw):
        return SourceRef(path=path, line_start=a, line_end=b, **kw)

    return AnalysisBundle(
        commit_sha="a" * 40, languages={"python": 3}, files=[{"path": p} for p in ("shop/gadgets.py", "shop/admin.py", "shop/store.py", "tests/test_gadgets.py")],
        symbols=[
            SymbolInfo(id="shop/gadgets.py::list_gadgets", name="list_gadgets", kind="function", ref=ref("shop/gadgets.py", 10, 20, excerpt="def list_gadgets(): ..."), calls=["shop/store.py::load"]),
            SymbolInfo(id="shop/admin.py::users", name="users", kind="function", ref=ref("shop/admin.py", 5, 9)),
            SymbolInfo(id="shop/store.py::load", name="load", kind="function", ref=ref("shop/store.py", 1, 8), calls=["Gadget.all"]),
        ],
        imports=[("shop/gadgets.py", "shop/store.py")],
        routes=[
            RouteInfo(kind="backend", method="GET", path="/api/gadgets", handler="shop/gadgets.py::list_gadgets", ref=ref("shop/gadgets.py", 9, 20), auth=["require_user"]),
            RouteInfo(kind="backend", method="GET", path="/admin/users", handler="shop/admin.py::users", ref=ref("shop/admin.py", 4, 9)),
            RouteInfo(kind="backend", method="GET", path="/admin/audit", ref=ref("shop/admin.py", 12, 15), auth=["require_admin"]),
            RouteInfo(kind="backend", method="POST", path="/exports", ref=ref("shop/admin.py", 20, 25)),
        ],
        models=[ModelInfo(name="Gadget", table="gadgets", ref=ref("shop/store.py", 10, 15))],
        tests=[TestInfo(name="test_list", ref=ref("tests/test_gadgets.py", 1, 4), covers=["shop/gadgets.py::list_gadgets"])],
    )


OPENAPI = {
    "openapi": "3.1.0", "servers": [{"url": "/api"}], "security": [{"bearer": []}],
    "paths": {
        "/notes": {
            "get": {"parameters": [{"name": "limit", "in": "query", "schema": {"type": "integer"}}],
                    "responses": {"200": {"content": {"application/json": {"schema": {"type": "array", "items": {"$ref": "#/components/schemas/Note"}}}}}}},
            "post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/NewNote"}}}},
                     "responses": {"201": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Note"}}}}}},
        },
        "/notes/{id}": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Note"}}}}}},
                        "delete": {"responses": {"204": {}}}},
        "/health": {"get": {"security": [], "responses": {"200": {}}}},
    },
    "components": {"schemas": {
        "NewNote": {"type": "object", "required": ["title"], "properties": {"title": {"type": "string", "maxLength": 80}, "amount": {"type": "integer", "minimum": 1}}},
        "Note": {"type": "object", "properties": {"id": {"type": "integer"}, "title": {"type": "string"}, "parent": {"$ref": "#/components/schemas/Note"}}},
    }},
}


def observation(**kw) -> Observation:
    return Observation(**{"key": "o1", "kind": "broken_link", "title": "Broken link", "page_url": "https://shop.example.com/gadgets",
                          "data": {"url": "https://shop.example.com/help", "status": 404}} | kw)
