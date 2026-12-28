import pytest
from omniqa.core.errors import Invalid
from omniqa.modules.regression.maintenance import _replace, candidate, missing_step
from omniqa.modules.regression.ownership import Subject, owner_of, parse
from omniqa_contracts.discovery import ControlInfo, DiscoveryBundle, PageState
from omniqa_contracts.scenario import Target


def control(kind, name, **kw):
    return ControlInfo(kind=kind, name=name, target=Target(**(kw or {"role": "button", "name": name})))


def bundle(*controls):
    return DiscoveryBundle(base_url="https://x.example.com", pages=[PageState(key="p", url="https://x.example.com/items/4", route="/items/{id}", controls=list(controls))])


OLD = Target(role="button", name="Save order")


def test_a_renamed_element_is_found():
    b = bundle(control("button", "Save the order"), control("button", "Cancel"), control("link", "Orders"))
    new, score, why = candidate(b, "/items/{}", "click", OLD, [])
    assert new.name == "Save the order" and score > 0.8 and "Save the order" in why


@pytest.mark.parametrize(("controls", "action", "others", "word"), [
    ([control("button", "Delete")], "click", [], "similar enough"),
    ([control("button", "Save order 1"), control("button", "Save order 2")], "click", [], "Several"),
    ([control("button", "Save order")], "click", [], "still saw"),
    ([control("input", "Save order now")], "click", [], "similar enough"),
    ([control("button", "Save orders")], "click", [Target(role="button", name="Save orders")], "similar enough"),
])
def test_nothing_is_proposed_when_it_would_be_a_guess(controls, action, others, word):
    new, _, why = candidate(bundle(*controls), "/items/{}", action, OLD, others)
    assert new is None and word in why


def test_a_page_that_was_not_reached_gives_no_proposal():
    assert candidate(bundle(control("button", "Save order!")), "/other", "click", OLD, [])[0] is None


def test_a_stable_test_id_counts():
    b = bundle(control("button", "Go", test_id="save-order"), control("button", "Stop", test_id="cancel"))
    assert candidate(b, "/items/{}", "click", Target(test_id="saveOrder"), [])[0].test_id == "save-order"


def test_only_a_missing_element_counts():
    step = {"index": 2, "status": "blocked", "error": "No element matches button “Save”"}
    assert missing_step({"steps": [{"index": 1, "status": "passed"}, step]}) == step
    assert missing_step({"steps": [{**step, "error": "The page did not load"}]}) is None
    assert missing_step({"steps": [{**step, "status": "skipped"}]}) is None


def test_the_old_locator_is_replaced_everywhere():
    old, new = {"role": "button", "name": "A"}, {"role": "button", "name": "B"}
    assert _replace({"steps": [{"do": {"target": old}}, {"assertions": [{"target": old}], "title": "A"}]}, old, new) == {
        "steps": [{"do": {"target": new}}, {"assertions": [{"target": new}], "title": "A"}]}


RULES = parse("""
# default
*                 @everyone
/shop/billing/    @acme/payments pay@example.com   # money
docs/*            @writers
*.sql             @data
feature:auth.*    @identity
route:/admin/**   @admins
/shop/free/
""")


@pytest.mark.parametrize(("subject", "owners"), [
    ({"path": {"shop/billing/card.py"}}, ["@acme/payments", "pay@example.com"]), ({"path": {"shop/billing.py"}}, ["@everyone"]),
    ({"path": {"docs/a.md"}}, ["@writers"]), ({"path": {"docs/x/a.md"}}, ["@everyone"]), ({"path": {"a/b/c.sql"}}, ["@data"]),
    ({"feature": {"auth.login"}, "path": {"shop/a.py"}}, ["@identity"]), ({"route": {"/admin/users/{}"}}, ["@admins"]),
    ({"route": {"/admin"}}, ["@admins"]), ({"route": {"/administrators"}}, []), ({"path": {"shop/free/x.py"}}, []), ({}, []),
])
def test_the_last_matching_rule_decides(subject, owners):
    assert owner_of(Subject(**subject), RULES).owners == owners


@pytest.mark.parametrize("text", ["/shop somebody", "feature: @a", "/ @a"])
def test_bad_rules_are_named_by_line(text):
    with pytest.raises(Invalid, match="Line 2"):
        parse("* @a\n" + text)
