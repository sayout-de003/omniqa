import pytest
from intelligence_fixtures import OPENAPI, discovery, field, form
from omniqa.core.errors import Invalid
from omniqa.modules.business_rules import definitions as d
from omniqa.modules.business_rules import observed
from omniqa_contracts.discovery import DiscoveryBundle, PageState
from omniqa_contracts.quality import (
    FormulaRule,
    LimitRule,
    PermissionRule,
    RequiredRule,
    StatementRule,
    TransitionRule,
    UniqueRule,
)


def limit(**kw):
    return LimitRule(**{"entity": "ticket", "field": "seats"} | kw)


def moves(*pairs, complete=False, states=("open", "paid", "void")):
    return TransitionRule(entity="ticket", field="status", states=list(states), allowed=[{"source": a, "to": b} for a, b in pairs], complete=complete)


@pytest.mark.parametrize(("a", "b"), [
    (limit(minimum=5), limit(maximum=4)),
    (limit(minimum=5, exclusive=True), limit(maximum=5)),
    (limit(maximum=4), limit(maximum=8)),
    (limit(minimum=1), LimitRule(entity="Tickets", field="Seats", minimum=2)),
    (moves(("open", "paid"), complete=True), moves(("paid", "void"))),
    (PermissionRule(operation="POST /tickets/{id}/void", roles=["admin"]), PermissionRule(operation="post /tickets/{ticket_id}/void", roles=["clerk"])),
    (FormulaRule(entity="ticket", expression="total == price * seats"), FormulaRule(entity="ticket", expression="total == price * seats - rebate")),
])
def test_contradictions(a, b):
    assert d.contradict(a, b) and d.contradict(b, a)


@pytest.mark.parametrize(("a", "b"), [
    (limit(minimum=1), limit(maximum=8)),
    (limit(minimum=0, exclusive=True), limit(minimum=1)),  # the same for whole numbers
    (limit(maximum=4), limit(maximum=80, of="length")),
    (limit(maximum=80, of="length"), limit(maximum=255, of="length")),  # a form and its column
    (limit(maximum=4), LimitRule(entity="ticket", field="price", maximum=8)),
    (moves(("open", "paid")), moves(("paid", "void"))),  # neither says that it is all
    (moves(("open", "paid"), complete=True), moves(("open", "archived"), states=("open", "archived"))),  # a state that the table does not know
    (FormulaRule(entity="ticket", expression="total == price * seats"), FormulaRule(entity="ticket", expression="total == round(price*seats, 2)")),
    (RequiredRule(entity="ticket", field="seats"), limit(minimum=1)),
])
def test_no_contradictions(a, b):
    assert d.contradict(a, b) is None and d.contradict(b, a) is None


@pytest.mark.parametrize("rule", [
    limit(), limit(minimum=5, maximum=4), limit(minimum=float("nan")), limit(maximum=1.5, of="length"), limit(max_expression="__import__('os').system('x')"),
    limit(max_expression="1) or (2"), FormulaRule(entity="ticket", expression="price * seats"), FormulaRule(entity="ticket", expression="open('/etc/passwd') == 1"),
    moves(("open", "gone")), moves(complete=True), PermissionRule(operation="/tickets", roles=["admin"]), PermissionRule(operation="GET /tickets", roles=[]),
    RequiredRule(entity="", field="seats"), StatementRule(),
])
def test_what_a_person_may_not_enter(rule):
    with pytest.raises(Invalid):
        d.validate(rule, "")


@pytest.mark.parametrize("rule", [
    limit(minimum=1, maximum=8), limit(max_expression="event.capacity - event.sold"), FormulaRule(entity="ticket", expression="ticket.total == ticket.price * 2"),
    moves(("open", "paid"), complete=True), PermissionRule(operation="POST /tickets/{id}/void", roles=["admin"]), UniqueRule(entity="ticket", fields=["code"]),
])
def test_what_a_person_may_enter(rule):
    d.validate(rule, "")
    assert d.describe(rule).endswith(".")


def test_equal_rules_have_one_canonical_form():
    assert d.canonical(limit(minimum=1)) == d.canonical(LimitRule(entity="Tickets", field="Seats", minimum=1))
    assert d.canonical(limit(minimum=1)) != d.canonical(limit(minimum=1, of="length"))


def seen(bundle):
    return {x.key: x.definition for x in observed.all_seen(bundle)}


def test_rules_seen_in_forms():
    found = seen(discovery())
    assert found["observed:limit:gadget.price:/gadgets/new"].minimum == 0
    assert "observed:required:gadget.name:/gadgets/new" in found and "observed:required:gadget.quantity:/gadgets/new" not in found
    assert not any("password" in k or "search" in k for k in found)


def test_controls_that_state_no_rule():
    fields = [field("day", input_type="date", attributes={"min": "2026-01-01"}), field("csrf_token", required=True), field("weight", input_type="number", attributes={"min": "any"}),
              field("country_state", kind="select", input_type=None, options=["Choose a state"])]
    page = PageState(key="p", url="https://a.example.com/parcels/new", route="/parcels/new", forms=[form("c", "create", fields)])
    assert seen(DiscoveryBundle(base_url="https://a.example.com", pages=[page])) == {}


def test_rules_in_an_openapi_description():
    found = {x.key: x.definition for x in observed.of_openapi(OPENAPI)}
    assert found["observed:limit.length:note.title:POST /notes"].maximum == 80
    assert found["observed:limit:note.amount:POST /notes"].minimum == 1
    assert set(k for k in found if "required" in k) == {"observed:required:note.title:POST /notes"}


def body(schema):
    return {"paths": {"/parcels": {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}}}


def test_openapi_ends_that_are_excluded_and_null():
    found = [x.definition for x in observed.of_openapi(body({"properties": {
        "fee": {"type": "number", "exclusiveMinimum": 0, "maximum": 9}, "old": {"type": "number", "minimum": 0, "exclusiveMinimum": True},
        "count": {"anyOf": [{"type": "integer", "exclusiveMinimum": 0}, {"type": "null"}]}, "status": {"enum": ["open", "sent"]}, "colour": {"enum": ["red", "blue"]}}}))]
    ends = {(x.field, x.minimum, x.maximum, x.exclusive) for x in found if x.type == "limit"}
    assert ends == {("fee", 0, None, True), ("fee", None, 9, False), ("old", 0, None, True), ("count", 1, None, False)}
    assert [x.field for x in found if x.type == "transitions"] == ["status"]


@pytest.mark.parametrize("document", [None, {}, {"paths": []}, {"paths": {"/a": None}}, body({"$ref": "#/nowhere"}), body({"$ref": "https://other.example.com/x"}),
                                      body({"properties": {"a": {"$ref": "#/paths"}}}), {"paths": {"/a": {"post": {"requestBody": []}}}}])
def test_a_strange_document_is_no_error(document):
    assert list(observed.of_openapi(document)) == []
