import io
import json
import zipfile

import pytest
from omniqa_contracts.discovery import ControlInfo
from omniqa_contracts.scenario import Target
from omniqa_worker.browser.audit import compare_images
from omniqa_worker.browser.explore import DESTRUCTIVE, LOGOUT, purpose_of, sample_value
from omniqa_worker.common import MISSING, Placeholders, compare, json_path, route_of
from omniqa_worker.errors import TestDefect
from omniqa_worker.redact import MASK, Redactor
from PIL import Image


@pytest.mark.parametrize(("url", "route"), [
    ("https://a.test", "/"), ("https://a.test/items/42/edit?x=1", "/items/{id}/edit"), ("/items/", "/items"),
    ("/u/3f2504e0-4f89-11d3-9a0c-0305e82c3301", "/u/{id}"), ("/app#/users/7", "/app#/users/{id}"),
    ("/docs#intro", "/docs"), ("/orders/ord_01jabcdefghijk", "/orders/{id}"), ("/about-us", "/about-us"),
    ("/api/v1/users", "/api/v1/users"),
])
def test_routes(url, route):
    assert route_of(url) == route


def test_json_path_and_compare():
    doc = {"data": {"items": [{"id": 1}, {"id": 2}]}, "none": None}
    assert json_path(doc, "$.data.items[1].id") == 2 and json_path(doc, "data.items.length") == 2
    assert json_path(doc, "data.missing") is MISSING and json_path(doc, "none") is None
    assert compare("exists", None, None) and not compare("exists", MISSING, None)
    assert compare("eq", 200, 200.0) and compare("eq", "5", 5) and not compare("eq", None, "None")
    assert compare("contains", "Hello World", "world") and not compare("gt", "x", 1)


def test_placeholders():
    p = Placeholders(unique="abc", vars={"id": "7"})
    assert p.resolve({"a": ["x-{{unique}}", "{{ vars.id }}"]}) == {"a": ["x-abc", "7"]}
    for bad in ("{{account.password}}", "{{vars.nope}}"):
        with pytest.raises(TestDefect):
            p.resolve(bad)


def test_redaction():
    r = Redactor(["S3cret!pw"], ["ana@example.com"])
    out = r.text("u=ana@example.com p=S3cret!pw enc=S3cret%21pw Authorization: Bearer abcdef123456 token=zzz&x=1")
    for leak in ("ana@", "S3cret", "abcdef123456", "zzz"):
        assert leak not in out
    assert "x=1" in out
    body = r.value({"field_name": "password", "raw": '{"password": "other", "name": "x"}'})
    assert body["field_name"] == "password" and "other" not in body["raw"] and '"name": "x"' in body["raw"]
    assert r.headers({"Cookie": "a=b", "Accept": "x"}) == {"Cookie": MASK, "Accept": "x"}


def test_a_common_word_as_password_keeps_the_structure_but_not_in_traces():
    r = Redactor(["admin"])
    assert r.text("/admin/users") == "/admin/users"
    assert "admin" not in r.text("password=admin")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("0.trace", json.dumps({"method": "fill", "params": {"value": "admin"}}))
        z.writestr("a.png", b"\x89PNG\xff\xfe")
    with zipfile.ZipFile(io.BytesIO(r.zip(buf.getvalue()))) as z:
        assert b"admin" not in z.read("0.trace") and z.read("a.png") == b"\x89PNG\xff\xfe"


def control(kind="input", **kw):
    return ControlInfo(kind=kind, target=Target(css="x"), **kw)


def test_form_purposes_and_sample_values():
    pw, mail = control(input_type="password", field_name="password"), control(input_type="email", field_name="email")
    assert purpose_of([mail, pw], "Sign in /login") == "login"
    assert purpose_of([mail, pw], "Create account /signup") == "register"
    assert purpose_of([control(field_name="q")], "Go /items") == "search"
    assert purpose_of([control(field_name="title")], "Save /items/new") == "create"
    assert purpose_of([], "Delete") == "delete"
    assert sample_value(control(input_type="number", attributes={"min": "10", "max": "20"}), "ab") == "10"
    assert sample_value(control(field_name="title", attributes={"maxlength": "4"}), "abcd") == "QA a"
    assert "@" in sample_value(mail, "ab")


def test_control_words():
    for name in ("Delete", "Remove item", "Place order", "Send"):
        assert DESTRUCTIVE.search(name)
    for name in ("Details", "Save", "Add product", "Close"):
        assert not DESTRUCTIVE.search(name)
    assert LOGOUT.search("Log out") and not LOGOUT.search("Login")


def png(color, box=None):
    im = Image.new("RGB", (400, 300), "white")
    if box:
        im.paste(color, box)
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def test_visual_comparison_finds_a_block_and_ignores_a_pixel():
    share, regions, _ = compare_images(png("white"), png("black", (50, 50, 150, 100)))
    assert 0.03 < share < 0.05 and regions == [[50, 50, 150, 100]]
    assert compare_images(png("white"), png("black", (50, 50, 51, 51)))[0] == 0
