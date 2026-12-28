import pytest
from omniqa.core.errors import Invalid
from omniqa.modules.test_data import refuse
from omniqa.modules.test_data.schemas import Content, DatasetCreate
from omniqa.modules.test_data.service import references, rows, validate, with_steps
from omniqa_contracts.scenario import ScenarioSpec, Step
from omniqa_worker.common import Placeholders
from omniqa_worker.errors import TestDefect
from pydantic import ValidationError


def gen(kind, **kw):
    return {"generate": {"kind": kind, **kw}}


def template(count=3, **fields):
    return Content.model_validate({"fields": fields, "count": count})


def test_the_same_seed_gives_the_same_values_and_another_seed_others():
    c = template(name=gen("full_name"), mail=gen("email"), price=gen("decimal", min=1, max=5), day=gen("date"), id=gen("uuid"),
                 code=gen("pattern", pattern="??-###"), size=gen("choice", options=["S", "M"]), n=gen("row"), fixed="x")
    first = validate("template", "orders", c, 7)
    assert first == rows("template", "orders", c, 7) and len(first) == 3
    assert first != rows("template", "orders", c, 8) and first[0] != first[1]
    assert first[0]["name"].split()[0].lower() in first[0]["mail"] and first[0]["mail"].endswith("@example.com")
    assert all(1 <= r["price"] <= 5 and r["size"] in "SM" and r["fixed"] == "x" for r in first)
    assert [r["n"] for r in first] == [1, 2, 3]
    # Known values: a change of the generators would silently change everybody's test data.
    assert rows("template", "a", template(1, n=gen("integer", min=1, max=10**6)), 1) == rows("template", "a", template(9, n=gen("integer", min=1, max=10**6)), 1)[:1]


@pytest.mark.parametrize("bad", [{"kind": "choice"}, {"kind": "pattern"}, {"kind": "integer", "min": 5, "max": 1}, {"kind": "nope"}])
def test_incomplete_generators_are_refused(bad):
    with pytest.raises(ValidationError):
        template(x={"generate": bad})


@pytest.mark.parametrize("value", [
    "4539 1488 0343 6467", "5425233430109903", "sk_live_" + "a1b2c3d4e5", "ghp_" + "a" * 36, "AKIA" + "A" * 16, "-----BEGIN RSA PRIVATE KEY-----",
    "postgres://admin:hunter2@db.internal/shop", "Bearer " + "x" * 30, "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIx.abcdef"])
def test_real_looking_values_are_refused(value):
    with pytest.raises(Invalid) as e:
        validate("dataset", "d", Content.model_validate({"rows": [{"note": value}]}), 1)
    assert e.value.code == "looks_real" and value not in e.value.message


@pytest.mark.parametrize("value", ["4242 4242 4242 4242", "1234567890123456", "2026-01-01", "+1 202 555 0100", 12.5, True, None])
def test_ordinary_values_and_published_test_cards_are_accepted(value):
    assert validate("dataset", "d", Content.model_validate({"rows": [{"note": value}]}), 1)


def test_fixed_secrets_are_refused_by_the_name_of_the_field():
    for name in ("password", "apiKey", "client_secret", "access-token", "cvv"):
        assert refuse.secret_field(name), name
        with pytest.raises(Invalid):
            validate("dataset", "d", Content.model_validate({"rows": [{name: "hunter2"}]}), 1)
    assert not refuse.secret_field("shipping") and not refuse.secret_field("spinner")
    assert validate("template", "d", template(1, password=gen("password")), 1)[0]["password"].startswith("Test-")


def test_a_persona_cannot_have_a_real_address():
    ok = Content.model_validate({"fields": {"email": "ada@example.com", "age": 40}})
    assert validate("persona", "buyer", ok, 1)
    with pytest.raises(Invalid):
        validate("persona", "buyer", Content.model_validate({"fields": {"email": "ada@somebank.com"}}), 1)
    with pytest.raises(ValidationError):
        DatasetCreate(kind="persona", name="buyer", content=ok)
    with pytest.raises(ValidationError):
        DatasetCreate(kind="dataset", name="persona", content=ok)


def test_content_must_fit_the_kind():
    for kind, content in (("dataset", {"fields": {"a": 1}}), ("template", {"rows": [{"a": 1}]}), ("setup", {}), ("dataset", {"rows": [{"a": 1}], "steps": [STEP]})):
        with pytest.raises(Invalid):
            validate(kind, "x", Content.model_validate(content), 1)


STEP = {"title": "Create", "do": {"action": "http_request", "method": "POST", "url": "/api/orders", "json_body": {"name": "{{data.orders.name}}"}}}


def spec(**kw):
    return ScenarioSpec.model_validate({"key": "k", "title": "t", "category": "functional", "adapter": "browser",
                                        "steps": [{"title": "Open", "do": {"action": "navigate", "url": "/orders/{{data.orders.2.id}}"}}]} | kw)


def test_only_used_values_are_named():
    s = spec(steps=[STEP, {"title": "Open", "do": {"action": "navigate", "url": "/orders/{{ data.orders.2.id }}?u={{unique}}"}}])
    assert references(s) == ["orders.2.id", "orders.name"]
    p = Placeholders(data={"orders.name": "Lamp {{unique}}", "orders.2.id": "9"})
    done = p.model(s.steps[1].do)
    assert done.url.startswith("/orders/9?u=")
    assert p.resolve("{{data.orders.name}}") == f"Lamp {p.unique}"
    with pytest.raises(TestDefect):
        p.resolve("{{data.orders.price}}")


def test_setup_steps_are_copied_and_replaced_by_their_next_version():
    old, new = [Step.model_validate(STEP)], [Step.model_validate(STEP | {"title": "Create two"})]
    one, replaced = with_steps(spec(), "setup", old, [old])
    assert not replaced and [s.title for s in one.steps] == ["Create", "Open"] and one.mutates_state
    two, replaced = with_steps(one, "setup", new, [new, old])
    assert replaced and [s.title for s in two.steps] == ["Create two", "Open"]
    assert with_steps(two, "setup", new, [new, old])[0] == two
    assert [s.title for s in with_steps(spec(), "teardown", old, [old])[0].cleanup] == ["Create"]
