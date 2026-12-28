import sys
from pathlib import Path

import pytest
from omniqa_contracts.scenario import FindRecord, Target

sys.path.insert(0, str(Path(__file__).parent))
from intelligence_fixtures import OPENAPI, button, discovery, field, form  # noqa: E402
from omniqa.modules.knowledge_graph.capabilities import (  # noqa: E402
    of_control,
    of_endpoint,
    of_form,
    of_label,
    single_object,
)
from omniqa.modules.scenarios.api_auth import api_auth  # noqa: E402
from omniqa.modules.scenarios.generators import generate  # noqa: E402
from omniqa_contracts.discovery import PageState  # noqa: E402
from omniqa_contracts.protocol import ApiAuth  # noqa: E402


@pytest.mark.parametrize(("method", "path", "key", "name"), [
    ("POST", "/api/v1/invoices", "area.invoice.create", "Create invoice"), ("PATCH", "/invoices/{id}", "area.invoice.edit", "Edit invoice"),
    ("DELETE", "/invoices/7", "area.invoice.delete", "Delete invoice"), ("GET", "/reports/export", "area.report.export", "Export reports"),
    ("POST", "/payments/{id}/refund", "area.payment.refund", "Refund payment"), ("POST", "/orders/{id}/mark-paid", "area.order.mark-paid", "Mark paid order"),
    ("POST", "/tickets/{id}/comments", "area.ticket.create-comment", "Create comment on ticket"),
    ("POST", "/admin/users", "area.admin/user.create", "Create admin user"), ("POST", "/settings", "area.setting.edit", "Edit settings"),
    ("GET", "/invoices/new", "area.invoice.create", "Create invoice"), ("GET", "/search", "home.search", "Search")])
def test_endpoints(method, path, key, name):
    found = of_endpoint(method, path)
    assert (found.key, found.name) == (key, name)


@pytest.mark.parametrize(("method", "path"), [("GET", "/invoices"), ("GET", "/invoices/{id}"), ("GET", "/tickets/{id}/comments"),
                                              ("POST", "/login"), ("GET", "/"), ("POST", "/")])
def test_reading_is_the_area_itself(method, path):
    assert of_endpoint(method, path) is None


@pytest.mark.parametrize(("text", "key"), [
    ("Export CSV", "area.report.export"), ("Approve", "area.report.approve"), ("Cancel report", "area.report.cancel"),
    ("Cancel", None), ("Save", None), ("Submit", None), ("Add comment", "area.report.create-comment"), ("New report", "area.report.create"),
    ("Add to cart", "area.report.add-to-cart"), ("Sign out", "auth.logout"), ("Reports", None)])
def test_buttons(text, key):
    found = of_label(text, "/reports")
    assert (found.key if found else None) == key


def test_links_and_forms():
    link = button("Edit", kind="link", href="https://a.test/invoices/5/edit")
    assert of_control(link, "/dashboard").key == "area.invoice.edit"
    assert of_control(button("Download", kind="link", href="https://a.test/files/a.csv"), "/reports").key == "area.report.export"
    assert of_control(button("Invoices", kind="link", href="https://a.test/invoices"), "/reports") is None
    assert of_form(form("invoices", "create", [field("name")]), "/invoices/new").key == "area.invoice.create"
    assert of_form(form("profile", "create", [field("name")]), "/profile").name == "Edit profile"
    assert of_form(form("x", "register", []), "/join").key == "auth.register"


def test_single_objects():
    assert all(map(single_object, ("/profile", "/users/me/edit", "/admin/settings")))
    assert not any(map(single_object, ("/invoices", "/settings/api-keys", "/account/{id}", "/")))


def by_key(b):
    return {s.key: s for s in generate(b)}


def test_scenarios_point_to_what_they_test():
    found = by_key(discovery(openapi=OPENAPI))
    keys = {k: s.feature_key for k, s in found.items()}
    prefix = "form./gadgets/new.create."
    assert keys[prefix + "persists"] == "area.gadget.create" and keys[prefix + "search_finds"] == "area.gadget.search"
    assert keys["api./notes.create_read"] == "area.note.create" and keys["page./gadgets.loads"] == "area.gadget"


def test_record_scenarios_first_ask_whether_the_form_was_accepted():
    prefix = "form./gadgets/new.create."
    found = by_key(discovery())
    for case in ("persists", "search_finds", "unicode"):
        steps = found[prefix + case].steps
        accepted = next(i for i, s in enumerate(steps) if any(a.kind == "submit_accepted" for a in s.assertions))
        look = next(i for i, s in enumerate(steps) if isinstance(s.do, FindRecord))
        assert accepted < look and steps[look].do.field_name == "name" and steps[look].do.search == Target(label="Q")
    double = found[prefix + "double_submit"]
    assert [a.kind for a in double.steps[-1].assertions] == ["record_count"]


def test_a_profile_is_read_back_instead_of_searched_in_a_list():
    b = discovery()
    b.pages.append(PageState(key="p", url="https://shop.example.com/profile", route="/profile", heading="Profile", roles=["member"], status=200,
                             forms=[form("profile", "create", [field("display_name"), field("city")])]))
    found = {k: s for k, s in by_key(b).items() if k.startswith("form./profile")}
    assert "form./profile.profile.persists" not in found and "form./profile.profile.double_submit" not in found
    last = found["form./profile.profile.keeps_value"].steps[-1]
    assert last.assertions[0].kind == "field_value" and found["form./profile.profile.keeps_value"].destructive
    assert not any(isinstance(s.do, FindRecord) for x in found.values() for s in x.steps)


def doc(schemes, paths=None, **kw):
    return discovery(openapi={"openapi": "3.0.0", "components": {"securitySchemes": schemes}, "paths": paths or {}, **kw})


def login_operation(required=("email", "password"), **extra):
    props = {n: {"type": "string"} for n in ("email", "password", *extra)}
    token = {"type": "object", "properties": {"data": {"type": "object", "properties": {"accessToken": {"type": "string"}}}}}
    return {"post": {"requestBody": {"content": {"application/json": {"schema": {"type": "object", "required": list(required), "properties": props}}}},
                     "responses": {"200": {"content": {"application/json": {"schema": token}}}}}}


def test_api_sign_in_from_the_document():
    oauth = {"o": {"type": "oauth2", "flows": {"password": {"tokenUrl": "auth/token"}}}}
    found = api_auth(doc(oauth, {"/auth/token": {}}, servers=[{"url": "/api"}]))
    assert (found.token_url, found.body, found.username_field) == ("/api/auth/token", "form", "username")
    bearer = {"b": {"type": "http", "scheme": "bearer"}}
    found = api_auth(doc(bearer, {"/register": login_operation(), "/sessions": login_operation()}))
    assert (found.token_url, found.username_field, found.token_path) == ("/sessions", "email", "data.accessToken")


def test_api_sign_in_is_not_guessed():
    key = {"k": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}
    assert api_auth(doc(key, {"/sessions": login_operation()})) is None
    bearer = {"b": {"type": "http", "scheme": "bearer"}}
    assert api_auth(doc(bearer, {"/sessions": login_operation(("email", "password", "otp"), otp=1)})) is None
    seen = ApiAuth(token_url="/api/login")
    assert api_auth(discovery(api_auth=seen)) == seen and api_auth(None) is None
