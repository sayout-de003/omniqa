"""Scenarios from rules, techniques, forms and a model: what they claim, and what they do against a correct and a faulty application."""

import json

import pytest
from intelligence_fixtures import OPENAPI, button, discovery, field, form
from logic_fixtures import AUTH, PEOPLE, RULES, WAREHOUSE, Warehouse, lab
from omniqa.adapters.llm.base import strict_schema
from omniqa.agents.contracts import CONTRACTS
from omniqa.agents.routing import content_hash, tier
from omniqa.modules.scenarios.build import check, request, spec
from omniqa.modules.scenarios.generators import Facts, generate
from omniqa.modules.test_design.model import Api, Known
from omniqa.modules.test_design.review import always_passes, review, signature, sound
from omniqa.modules.test_design.rules import of_rule
from omniqa.modules.test_design.service import bounded, compose, in_order
from omniqa.modules.test_design.strategist import STRATEGIST, Strategies, Toolbox
from omniqa_contracts.discovery import DiscoveryBundle, ObservedRequest, PageState, Transition
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.expressions import parse_expression, plain_names, tolerant
from omniqa_contracts.outside import moves_money, sends_message
from omniqa_contracts.protocol import ExecuteScenarioInput
from omniqa_contracts.quality import LimitRule, StateChange, TransitionRule
from omniqa_contracts.scenario import Extract, ScenarioSpec, Step
from omniqa_worker.api_engine import ApiRunner


def rules(binding=True, **more):
    return [Known(f"r.{n}", d, binding, n) for n, d in {**RULES, **more}.items()]


def shop(base="http://app.test", **kw):
    return DiscoveryBundle(**{"base_url": base, "openapi": WAREHOUSE, "login_ok": dict.fromkeys(PEOPLE, True)} | kw)


def api(**kw):
    return Api(Facts(shop(), []), **kw)


def run(place, scenario):
    return ApiRunner(place.make(ExecuteScenarioInput(base_url=place.base, api_auth=AUTH, scenario=scenario, scenario_execution_id="e"))).run()


# ---------------------------------------------------------------- against a real application
def everything(base):
    return [*compose(shop(base), [], rules()), *[s for k in rules() for s in of_rule(Api(Facts(shop(base), [])), k)]]


def test_a_correct_application_passes_every_designed_scenario():
    with lab(Warehouse()) as place:
        results = {s.key: (r.status, r.summary) for s in everything(place.base) if (r := run(place, s))}
    assert {k: v for k, v in results.items() if v[0] == "failed"} == {}
    # A step with a precondition that nothing states, such as shipping a draft, blocks. It must stay the exception.
    assert sum(v[0] == "passed" for v in results.values()) > 20
    assert {k for k, v in results.items() if v[0] == "blocked"} <= {"design.order.ship.at_once"}


@pytest.mark.parametrize("fault", ["cancel_shipped", "oversell", "total", "owner", "cancel_twice", "crash"])
def test_every_logic_error_fails_at_least_one_designed_scenario(fault):
    with lab(Warehouse(fault)) as place:
        failed = [s.key for s in everything(place.base) if run(place, s).status == "failed"]
    assert failed


# ---------------------------------------------------------------- what a scenario claims
def test_only_a_binding_rule_may_confirm():
    made = {b: [a for k in rules(binding=b) for s in of_rule(api(), k) for step in s.steps for a in step.assertions] for b in (True, False)}
    assert any(a.oracle == "specified" for a in made[True])
    assert not any(a.oracle == "specified" for a in made[False])
    assert {a.kind for x in made.values() for a in x if a.oracle == "universal"} == {"no_server_error"}


def test_a_missing_arrow_is_forbidden_only_when_the_list_is_complete():
    def keys(complete):
        d = TransitionRule(entity="order", field="status", states=["draft", "confirmed", "shipped"], complete=complete,
                           allowed=[StateChange(source="draft", to="confirmed"), StateChange(source="confirmed", to="shipped")])
        return {s.key for s in of_rule(api(), Known("r", d, True)) if s.technique == "forbidden_transition"}

    assert keys(True) == {"design.r.not-draft-to-shipped", "design.r.not-shipped-to-confirmed"} and keys(False) == set()


def test_limits_are_tried_on_and_on_both_sides_of_the_edge():
    known = Known("r", LimitRule(entity="product", field="stock", minimum=0, maximum=9), True)
    assert {s.key.rsplit(".", 1)[1] for s in of_rule(api(), known)} == {
        "beyond_minimum", "on_minimum", "inside_minimum", "beyond_maximum", "on_maximum", "inside_maximum", "change"}
    assert of_rule(api(), Known("r", LimitRule(entity="planet", field="mass", minimum=0), True)) == []


def test_every_scenario_is_sound_marked_and_repeatable():
    found = compose(shop(), [], rules())
    assert [s.key for s in found] == [s.key for s in compose(shop(), [], rules())]
    for s in found:
        assert review(s) == [] and s.hypothesis and s.technique and s.mutates_state, s.key
        methods = {r.method for x in s.steps for r in ([x.do] if x.do.action == "http_request" else getattr(x.do, "requests", []))}
        assert s.destructive == ("DELETE" in methods), s.key
    kept = compose(shop(), [], rules(), may_delete=False)
    assert kept and not any(x.do.action == "http_request" and x.do.method == "DELETE" for s in kept for x in s.cleanup)


def test_nothing_is_designed_for_an_application_that_shows_no_records():
    assert compose(DiscoveryBundle(base_url="http://a.test"), [], rules()) == []


# ---------------------------------------------------------------- review
def one(*checks, **kw):
    return spec("k", "t", T.FUNCTIONAL, [request("GET", "/a", "Ask", *checks)], **{"adapter": "api"} | kw)


@pytest.mark.parametrize("a", [
    check("http_status", "", one_of=[200, 404, 500]), check("http_status", "", op="gte", number=100), check("count_success", "", op="gte", number=0),
    check("text_visible", "", value=" "), check("url_matches", "", value="^.*$"), check("json_schema", "", json_schema={}),
    check("expression", "", expression="a >= b or a < b"), check("element_count", "", op="gte", number=0)])
def test_a_check_that_always_passes_proves_nothing(a):
    assert always_passes(a) and review(one(a))


@pytest.mark.parametrize("a", [
    check("http_status", "", op="lt", number=400), check("http_status", "", one_of=[400, 422]), check("count_success", "", op="lte", number=1),
    check("json_path", "", expression="id", op="exists"), check("expression", "", expression="a + b + c + d + e == f")])
def test_a_check_that_can_fail_is_kept(a):
    assert not always_passes(a)


def note(var, path="n"):
    return Step(title=var, do=Extract(var=var, source="json", expression=path))


def test_review_names_the_reason():
    ok = check("http_status", "", op="lt", number=400)
    compare = Step(title="Compare", do=Extract(var="after", source="json", expression="n"), assertions=[check("expression", "", expression="after == before")])
    read = request("GET", "/a", "Read")

    def reasons(*steps, **kw):
        return " ".join(review(spec("k", "t", T.FUNCTIONAL, list(steps), adapter="api", **kw)))

    assert "checks nothing" in reasons(read)
    assert "prepared the situation" in reasons(read.model_copy(update={"assertions": [ok], "setup": True}), read)
    assert "nothing has captured" in reasons(request("GET", "/a/{{vars.x}}", "Read", ok))
    assert "no role" in reasons(request("GET", "/a/{{account.username}}", "Read", ok))
    assert "nothing happened between" in reasons(read, note("before"), compare)
    assert reasons(read, note("before"), request("POST", "/a", "Change"), read, compare) == ""
    assert "only looks for crashes" in reasons(request("GET", "/a", "Read", check("no_server_error", "")), rule_keys=["r"])
    assert "no request was sent" in reasons(Step(title="x", do=Extract(var="a", source="url"), assertions=[check("json_path", "", expression="a", value=1)]))


def test_duplicates_are_found_whatever_they_are_called():
    a, b = one(check("http_status", "x", op="lt", number=400)), one(check("http_status", "y", op="lt", number=400), objective="other")
    b = b.model_copy(update={"key": "k2", "title": "Another name"})
    assert signature(a) == signature(b)
    good, dropped = sound([a, b])
    assert good == [a] and "does the same" in dropped["k2"][0]
    assert sound([b], known=[a])[0] == []


def test_the_scenarios_that_existed_before_pass_the_review():
    bundle = discovery(openapi=OPENAPI)
    assert {s.key: r for s in generate(bundle, []) if (r := review(s))} == {}


# ---------------------------------------------------------------- order and number
def test_the_order_is_fair_and_keeps_simple_coverage():
    rows = [(1, "high", f"a{i:02}", "hot", False, f"a{i}") for i in range(20)] + [(1, "medium", "b", "cold", False, "b"), (2, "info", "c", "cold", True, "c")]
    scores = {"hot": 1.0, "cold": 0.1}
    assert in_order(rows, scores, 100)[-1] == "c"
    first = in_order(rows, scores, 6)
    assert len(first) == 6 and first[0] == "a0" and "b" in first and first[-1] == "c"
    assert in_order(rows, {}, 100) == in_order(list(reversed(rows)), {}, 100)


def test_one_technique_does_not_crowd_out_the_others():
    many = [one(technique="boundary", feature_key="area.a.create").model_copy(update={"key": f"b{i}"}) for i in range(30)]
    rare = one(technique="last_item", feature_key="area.a", priority=4).model_copy(update={"key": "rare"})
    kept = bounded([*many, rare], each=5)
    assert len(kept) == 5 and rare in kept


# ---------------------------------------------------------------- the browser
def crm(fetch=True, english=True):
    base = "https://shop.example.com"
    word = "Save" if english else "Lagre"
    fields = [field("name", required=True), field("remark")]
    pages = [
        PageState(key="list", url=f"{base}/clients", route="/clients", heading="Clients" if english else "Kunder", roles=["member"], status=200),
        PageState(key="new", url=f"{base}/clients/new", route="/clients/new", heading="Ny", roles=["member"], status=200, forms=[form("clients", "create", fields, word)]),
        PageState(key="one", url=f"{base}/clients/4", route="/clients/{id}", heading="4", roles=["member"], status=200, controls=[button("Log out"), button("Delete", destructive_hint=True)],
                  forms=[form("edit", "edit", fields, word)])]
    sent = [ObservedRequest(method="POST", url=f"{base}/api/clients", route="/api/clients", status=201, page_key="new", role="member", resource_type="fetch")] if fetch else []
    return DiscoveryBundle(base_url=base, pages=pages, requests=sent, login_ok={"member": True}, transitions=[
        Transition(from_key="list", to_key="new", action="Open", target=button("Add").target, role="member")])


def techniques(bundle):
    return {s.technique for s in compose(bundle, [], [])}


def test_a_form_is_tried_with_failures_old_tabs_and_going_back():
    found = compose(crm(), [], [])
    assert {"back_and_reload", "failure_while_saving", "retry_after_lost_answer", "offline_while_saving", "stale_tab", "edit_after_delete"} <= techniques(crm())
    assert all(a.oracle in ("heuristic", "universal") for s in found for x in s.steps for a in x.assertions)
    assert next(s for s in found if s.technique == "edit_after_delete").destructive
    lost = next(s for s in found if s.technique == "retry_after_lost_answer")
    assert next(x.do for x in lost.steps if x.do.action == "fault").url_pattern == "/api/clients"


def test_no_message_is_expected_from_a_browser_error_page_or_in_an_unknown_language():
    assert not {"failure_while_saving", "offline_while_saving"} & techniques(crm(fetch=False))
    assert "failure_while_saving" not in techniques(crm(english=False))


# ---------------------------------------------------------------- the strategist
def step(action, ref="", **kw):
    return {"title": action, "action": action, "ref": ref, "other_ref": "", "record": "", "values": "", "value": "", "variable": ""} | kw


def proposal(steps, checks, **kw):
    return {"slug": "x", "title": "X", "hypothesis": "h", "technique": "calculation", "category": "business_logic", "risk": "high", "role": "ann",
            "rules": ["r1", "r99"], "steps": steps, "checks": [{"after_step": 0, "ref": "", "field": "", "value": ""} | c for c in checks]} | kw


def box(**kw):
    return Toolbox(api(), rules(), **kw)


def op(b, name):
    return next(k for k, o in b.ops.items() if o.name == name)


def stock_story(b, expression="after == before - 2", record="o"):
    p, o = op(b, "POST /products"), op(b, "POST /orders")
    return proposal([
        step("create_record", p, record="p", values='{"stock": 5}'), step("remember", record="p", value="stock", variable="before"),
        step("create_record", o, record=record, values='{"quantity": 2}'), step("remember", record="p", value="stock", variable="after")],
        [{"kind": "compare", "after_step": 3, "value": expression}])


def test_a_proposal_becomes_a_scenario_that_runs():
    b = box()
    [s] = b.strategies(Strategies.model_validate({"scenarios": [stock_story(b)]}))
    assert review(s) == [] and s.adapter == "api" and s.mutates_state and s.rule_keys == ["r.states"]
    assert {a.oracle for x in s.steps for a in x.assertions} <= {"heuristic", "universal"}
    with lab(Warehouse()) as place:
        out = run(place, s)
        assert out.status == "passed", out.summary
        [wrong] = b.strategies(Strategies.model_validate({"scenarios": [stock_story(b, "after == before")]}))
        assert run(place, wrong).status == "failed"


@pytest.mark.parametrize("change", [
    {"role": "nobody"}, {"steps": [step("call_api", "a99", record="p")]}, {"steps": [step("call_api", "a1", record="ghost")]},
    {"steps": [step("open_page", "p77")]}, {"steps": [step("create_record", "a1", record="p", values='{"unknown": 1}')]},
    {"steps": [step("create_record", "a1", record="p", values="not json")]}, {"checks": [{"after_step": 9, "kind": "accepted", "ref": "", "field": "", "value": ""}]},
    {"checks": [{"after_step": 0, "kind": "compare", "ref": "", "field": "", "value": "ghost == 1"}]}])
def test_what_does_not_exist_is_dropped(change):
    b = box()
    harmless = {"checks": [{"after_step": 0, "kind": "no_server_error", "ref": "", "field": "", "value": ""}]} if "steps" in change else {}
    assert b.strategies(Strategies.model_validate({"scenarios": [stock_story(b) | harmless | change]})) == []


def test_the_model_is_not_offered_money_messages_or_forbidden_deletes():
    paths = {**WAREHOUSE["paths"], "/orders/{id}/pay": {"post": {"responses": {}}}, "/orders/{id}/remind": {"post": {"responses": {}}}}
    b = Toolbox(Api(Facts(shop(openapi={**WAREHOUSE, "paths": paths}), []), may_delete=False), [])
    names = {o.name for o in b.ops.values()}
    assert "POST /orders" in names and not any("pay" in n or "remind" in n or n.startswith("DELETE") for n in names)
    assert box(areas={"area.product"}).ops.keys() and not any("order" in o.path for o in box(areas={"area.product"}).ops.values())


def test_the_contract_is_closed_and_the_hash_follows_the_content():
    text = json.dumps(strict_schema(STRATEGIST.output.model_json_schema()))
    assert '"additionalProperties": false' in text and "maxLength" not in text
    small, large = tier(STRATEGIST, hard=False), tier(STRATEGIST, hard=True)
    assert (small.model_class, large.model_class) == ("small", "reasoning") and STRATEGIST.name not in CONTRACTS
    assert content_hash(small, {"a": 1, "b": 2}) == content_hash(small, {"b": 2, "a": 1}) != content_hash(large, {"a": 1, "b": 2})


# ---------------------------------------------------------------- contracts
@pytest.mark.parametrize(("path", "money", "message"), [
    ("/orders/{id}/refund", True, False), ("/api/payments", True, False), ("/users/invite", False, True), ("/sendEmail", False, True),
    ("/orders/{id}/cancel", False, False), ("/messages", False, True), ("/payloads", False, False), ("/shipments", False, False)])
def test_requests_that_reach_outside(path, money, message):
    assert (moves_money("POST", path), sends_message("POST", path)) == (money, message)
    assert not moves_money("GET", path) and not sends_message("GET", path)


def test_dotted_names_and_rounded_amounts():
    e = parse_expression(tolerant(plain_names("order.total == order.net * 1.19")))
    assert e.names == {"order__total", "order__net"}
    assert e.evaluate({"order__total": "11.90", "order__net": "9.999"}) and not e.evaluate({"order__total": "11.95", "order__net": "10"})


@pytest.mark.parametrize(("setup", "status"), [(True, "blocked"), (False, "failed")])
def test_a_failed_preparation_blocks_and_is_no_defect(setup, status):
    read = request("GET", "/products/999", "Read", check("http_status", "", op="lt", number=400), auth_role="ann")
    s = spec("k", "t", T.FUNCTIONAL, [read.model_copy(update={"setup": setup})], adapter="api")
    with lab(Warehouse()) as place:
        assert run(place, ScenarioSpec.model_validate(s.model_dump(mode="json"))).status == status
