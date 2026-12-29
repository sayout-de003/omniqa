"""The second look: when our own test is the more likely culprit, and when somebody says that the behaviour is right."""

from types import SimpleNamespace as NS

import pytest
from omniqa.modules.defect_intelligence import classify, counting, verify
from omniqa.modules.defect_intelligence.verify import Attempt, Check
from omniqa_contracts.protocol import ScenarioResult
from omniqa_contracts.scenario import ScenarioSpec


def spec(*steps, **kw):
    return ScenarioSpec.model_validate({"key": "k", "title": "T", "category": "functional", "adapter": "browser",
                                        "steps": list(steps) or [step("navigate", url="/orders")]} | kw)


def step(action, asserts=(), **kw):
    return {"title": action, "do": {"action": action, **kw}, "assertions": list(asserts)}


def result(kind="text_visible", oracle="specified", actual="nothing", at=0, url="https://a.test/orders", requests=(), steps=None, **assertion):
    return ScenarioResult.model_validate({
        "status": "failed", "requests": list(requests), "failed_requests": [x for x in requests if x["status"] >= 400],
        "steps": steps or [{"index": at, "title": "s", "status": "failed", "url": url}],
        "assertions": [{"step_index": at, "passed": False, "expected": "x", "actual": actual, "assertion": {"kind": kind, "oracle": oracle} | assertion}]})


def lead(r):
    return classify.lead_assertion(classify.failed_assertions(r))


def req(route, status, method="GET"):
    return {"method": method, "route": route, "url": f"https://a.test{route}", "status": status}


def finding(**kw):
    return NS(**{"id": "f1", "key": "scenario:k", "status": "open", "classification": "confirmed_bug", "severity": "high", "confidence": "high",
                 "verification": {}, "root_cause": {}, "source_refs": [], "feature_id": "feat", "title": "Total is wrong", "expected": "", "actual": "",
                 "description": "", "page_url": "", "scenario_id": None} | kw)


# ---------------------------------------------------------------- one answer, many failures
def refused(route, status=401):
    return result("http_status", actual=str(status), number=200, requests=[req(route, status)])


def test_one_broken_sign_in_is_one_cause():
    failed = [refused(f"/{x}") for x in ("orders", "users", "invoices", "reports")]
    common = verify.common_answers(failed, [*failed, *(result(requests=[req(f"/p{i}", 200)]) for i in range(50))])
    assert common == {401: (4, 4)}
    c = verify.common_cause(failed[0], common)
    assert c.passed is False and c.effect == "doubt" and c.group == "status:401" and "sign-in" in c.detail


def test_a_few_server_errors_are_separate_defects():
    failed = [refused(f"/{x}", 500) for x in ("orders", "users", "invoices", "reports", "carts")]
    healthy = [result(requests=[req(f"/p{i}", 200)]) for i in range(20)]
    assert verify.common_answers(failed, [*failed, *healthy]) == {}
    assert verify.common_answers(failed, failed) == {500: (5, 5)}  # nothing else worked: one outage


def test_the_same_operation_many_times_is_not_an_unrelated_group():
    failed = [refused("/orders") for _ in range(9)]
    assert verify.common_answers(failed, failed) == {}


def test_401_for_a_signed_in_request_is_doubtful():
    r = refused("/api/orders")
    s = spec(step("http_request", method="GET", url="/api/orders", auth_role="member"), adapter="api", user_role="member")
    c = verify.session(s, [Attempt(r), Attempt(r)], lead(r))
    assert c.passed is False and c.effect == "doubt" and c.leaves == "low"
    guest = spec(step("http_request", method="GET", url="/api/orders"), adapter="api")
    assert verify.session(guest, [Attempt(r)], lead(r)).passed is not False


def test_landing_on_the_sign_in_page_is_doubtful_unless_that_is_the_subject():
    r = result(url="https://a.test/login")
    assert verify.session(spec(user_role="member"), [Attempt(r)], lead(r)).passed is False
    assert verify.session(spec(user_role="member", category="authorization"), [Attempt(r)], lead(r)).passed is None


# ---------------------------------------------------------------- the recorded values
@pytest.mark.parametrize(("kind", "actual", "check", "passed"), [
    ("http_status", "200", {"one_of": [200, 201]}, False), ("http_status", "500", {"one_of": [200]}, True),
    ("element_count", "3", {"op": "eq", "number": 3}, False), ("response_time_ms", "900 ms", {"op": "lt", "number": 500}, True),
    ("text_visible", "nothing", {"value": "x"}, None), ("text_visible", "not evaluated: gone", {}, False)])
def test_the_comparison_is_repeated(kind, actual, check, passed):
    c = verify.compared(lead(result(kind, actual=actual, **check)))
    assert c.passed is passed and (passed is not False or c.effect == "reject")


def test_reproduction_must_be_the_same_failure():
    a = lead(result("http_status", actual="403", number=200))
    assert verify.repeated(a, [result("http_status", actual="403", number=200)], 1).passed is True
    assert verify.repeated(a, [result("http_status", actual="503", number=200)], 1).passed is False
    assert verify.repeated(a, [], 0).effect == "doubt"


# ---------------------------------------------------------------- our own test
def test_an_injected_error_is_not_a_server_error():
    fault = step("fault", url_pattern="/api/orders*", answer="error_500")
    s = spec(fault, step("navigate", url="/orders"))
    mine = result("no_server_error", "universal", at=1, requests=[req("/api/orders", 500)])
    assert verify.own_fault(s, mine, lead(mine)).effect == "reject"
    other = result("no_server_error", "universal", at=1, requests=[req("/api/orders", 500), req("/api/users", 500)])
    assert verify.own_fault(s, other, lead(other)).passed is True
    reaction = result("text_visible", at=1, requests=[req("/api/orders", 500)])
    assert verify.own_fault(s, reaction, lead(reaction)).passed is True
    assert verify.own_fault(spec(), mine, lead(mine)) is None


def test_a_skipped_own_step_raises_a_doubt():
    s = spec(step("fill", target={"label": "Name"}, value="x"), step("navigate", url="/orders"))
    steps = [{"index": 0, "title": "Fill", "status": "skipped", "error": "not found"}, {"index": 1, "title": "Open", "status": "failed"}]
    r = result(at=1, steps=steps)
    assert verify.own_steps(s, r, lead(r)).passed is False
    always_wrong = result("no_server_error", "universal", at=1, steps=steps)
    assert verify.own_steps(s, always_wrong, lead(always_wrong)).passed is True


def test_leftover_data_of_another_scenario():
    look = {"kind": "text_absent", "value": "Blue lamp", "oracle": "specified"}
    s = spec(step("navigate", [look], url="/orders"))
    rival = spec(step("fill", target={"label": "Name"}, value="Blue lamp"), mutates_state=True)
    r = result("text_absent", value="Blue lamp")
    assert verify.leftovers(s, lead(r), [rival]).passed is False
    assert verify.leftovers(s, lead(r), []).passed is True
    own = spec(step("navigate", [look | {"value": "Lamp {{unique}}"}], url="/orders"))
    assert verify.leftovers(own, lead(r), [rival]).passed is True


def test_consent_dialogs_and_slow_pages():
    r = result(steps=[{"index": 0, "title": "s", "status": "failed", "error": "div#cookie-banner intercepts the click", "duration_ms": 20_000}])
    assert verify.consent(spec(), r, lead(r)).passed is False
    assert verify.slow([Attempt(r), Attempt(r)], lead(r)).passed is False
    assert verify.slow([Attempt(r), Attempt(result())], lead(r)).passed is True


def test_an_outage_is_rejected_only_when_the_same_address_worked_later():
    down = Attempt(result(), [req(f"/{x}", 502) for x in "abcd"])
    assert verify.outage([down, down], recovered=True).becomes == "environment_failure"
    assert verify.outage([down, down], recovered=False).effect == "doubt"
    assert verify.outage([Attempt(result(), [req("/a", 500), *(req(f"/{x}", 200) for x in "bcd")])], False).passed is True
    assert verify.outage([Attempt(result(), [req("/a", 500)])], False).passed is None


# ---------------------------------------------------------------- somebody says that it is right
def note(**kw):
    return NS(**{"finding_id": None, "feature_id": None, "text": ""} | kw)


def test_intended_behaviour():
    f = finding(title="Discount is applied after shipping costs")
    assert verify.intended(f, [note(finding_id="f1", text="By design")]).becomes == "expected_behavior"
    assert verify.intended(f, [note(feature_id="feat", text="Discount applied after shipping")]).effect == "doubt"
    assert verify.intended(f, [note(feature_id="feat", text="Guests may browse the catalogue")]).passed is True
    assert verify.intended(f, [note(finding_id="other", text="By design")]).passed is True


def rule(**kw):
    return NS(**{"key": "r", "kind": "statement", "statement": "S", "status": "proposed", "provenance": "inferred", "definition": {}, "conflicts": []} | kw)


def test_a_confirmed_rule_can_allow_what_was_reported():
    s = spec(step("navigate", url="/reports/7"), user_role="support", category="authorization")
    r = result("url_not_matches")
    allow = {"kind": "permission", "definition": {"operation": "GET /reports/{id}", "roles": ["support"]}}
    assert verify.allowed_by_rule(s, lead(r), [rule(**allow, status="confirmed")]).effect == "reject"
    assert verify.allowed_by_rule(s, lead(r), [rule(**allow)]).passed is True  # nobody confirmed it
    assert verify.allowed_by_rule(s, lead(r), [rule(kind="permission", status="confirmed", definition=allow["definition"] | {"roles": ["admin"]})]).passed is True


def test_requests_of_one_moment_are_judged_as_themselves():
    def send(url, role="ann"):
        return {"action": "http_request", "method": "POST", "url": url, "auth_role": role}

    s = spec(step("http_request", method="POST", url="/orders", auth_role="admin"), step("together", requests=[send("/seats")] * 2),
             step("together", requests=[send("/seats"), send("/rooms")]), adapter="api")
    assert verify._request(s, 1).url == "/seats" and verify.role_at(s, 1) == "ann"
    assert verify._request(s, 2) is None  # it is not known which of the two the check is about


@pytest.mark.parametrize(("definition", "allowed"), [
    ({"field": "quantity", "maximum": 100}, True), ({"field": "quantity", "maximum": 50}, False), ({"field": "price", "maximum": 100}, False),
    ({"field": "quantity", "maximum": 100, "of": "length"}, False), ({"field": "quantity", "maximum": 99, "exclusive": True}, False)])
def test_a_confirmed_limit_can_allow_the_value(definition, allowed):
    target = {"label": "Quantity"}
    s = spec(step("fill", target=target, value="99"), category="boundary")
    r = result("field_invalid", "heuristic", target=target)
    c = verify.allowed_by_rule(s, lead(r), [rule(kind="limit", status="confirmed", definition=definition)])
    assert (c.passed is False) is allowed


def test_only_a_binding_origin_supports_a_confirmed_defect():
    def ask(oracle="specified", author="generated", **r):
        x = result(oracle=oracle)
        return verify.origin(spec(rule_keys=["r"] if r else []), lead(x), {"r": rule(**r)} if r else {}, author)

    assert ask("universal").passed is True and ask().passed is True
    assert ask(author="llm").effect == "doubt"
    assert ask(provenance="inferred").effect == "doubt" and ask(provenance="source_derived").passed is True
    assert ask(provenance="inferred", status="confirmed").passed is True
    assert ask(status="rejected").effect == "reject" and ask(provenance="source_derived", conflicts=["x"]).effect == "doubt"


def test_a_documented_refusal_is_no_surprise():
    s = spec(step("http_request", method="GET", url="/api/orders/1"), adapter="api")
    api = {"paths": {"/api/orders/{id}": {"get": {"responses": {"200": {}, "404": {}}}}}}
    r = result("http_status", "heuristic", actual="404", number=200)
    assert verify.documented(s, lead(r), api).effect == "doubt"
    assert verify.documented(s, lead(result("http_status", "heuristic", actual="409", number=200)), api).passed is True
    assert verify.documented(s, lead(result("http_status", "heuristic", actual="201", number=400)), api) is None


# ---------------------------------------------------------------- the decision
def test_it_lowers_and_never_raises():
    f = finding()
    f.verification = verify.decide(f, [Check("x", False, "why", "doubt")], "run1")
    assert (f.classification, f.confidence, f.verification["verdict"]) == ("potential_bug", "medium", "doubtful")
    again = verify.decide(f, [Check("x", False, "why", "doubt")], "run1")
    assert again["before"] == {"classification": "confirmed_bug", "confidence": "high"}
    assert (f.classification, f.confidence) == ("potential_bug", "medium")  # a second call changes nothing
    weak = finding(classification="unverified", confidence="low")
    assert verify.decide(weak, [Check("x", True, "fine")], "run1")["verdict"] == "upheld"
    assert (weak.classification, weak.confidence) == ("unverified", "low")


def test_a_rejected_finding_says_why_and_does_not_count():
    f = finding()
    f.verification = verify.decide(f, [Check("intended", False, "By design.", "reject", "expected_behavior")], "run1")
    assert f.classification == "expected_behavior" and "By design." in f.verification["reason"] and not counting.counts(f)


def test_the_conditions_of_one_run_do_not_undo_an_earlier_result():
    old = {"verdict": "upheld", "run_id": "run1", "checks": []}
    f = finding(verification=old)
    assert verify.decide(f, [Check("server_available", False, "down", "doubt", transient=True)], "run2")["verdict"] == "upheld"
    assert f.classification == "confirmed_bug"
    assert verify.decide(finding(verification=old), [Check("intended", False, "x", "reject")], "run2")["verdict"] == "rejected"


def test_a_person_who_accepted_a_finding_is_not_overruled():
    f = finding(status="triaged")
    assert verify.decide(f, [Check("comparison", False, "x", "reject")], "r")["verdict"] == "doubtful"
    assert f.classification == "confirmed_bug"


# ---------------------------------------------------------------- repeated causes
def test_findings_of_one_group_are_linked_to_one():
    v = {"verdict": "doubtful", "group": "status:401"}
    rows = [finding(id=f"f{i}", key=f"scenario:{i}", classification="potential_bug", verification=v) for i in range(5)]
    links = counting._plan([*rows, finding(id="other")], {})
    assert len(links) == 4 and len(set(links.values())) == 1 and "other" not in links


def test_a_stronger_finding_is_never_hidden_behind_a_weaker_one():
    request = "server_error:POST /orders"
    weak = finding(id="a", key=request, severity="medium")
    strong = finding(id="b", key="scenario:save", scenario_id="s", severity="critical", classification="potential_bug")
    results = {"s": result(requests=[req("/orders", 500, "POST")])}
    assert counting._plan([weak, strong], results) == {}
    strong.severity = "medium"
    assert counting._plan([weak, strong], results) == {"b": "a"}
    unrelated = {"s": result(requests=[req("/orders", 500)], url="https://a.test/profile")}
    assert counting._plan([finding(id="a", key="server_error:GET /orders"), strong], unrelated) == {}


def test_the_same_element_on_many_pages_is_one_cause():
    def axe(i, html):
        return finding(id=i, key=f"obs:axe_violation:/{i}:label", description=f"1 element(s), for example {html}. Fix it")

    assert len(counting._plan([axe("a", '<input id="q">'), axe("b", '<input id="q">')], {})) == 1
    assert counting._plan([axe("a", "<input>"), axe("b", "<input>")], {}) == {}


# ---------------------------------------------------------------- classification
@pytest.mark.parametrize(("given", "expected"), [
    ({"category": "boundary"}, "functional"), ({"category": "boundary", "rule_keys": ["r"]}, "business_logic"),
    ({"category": "authorization", "rule_keys": ["r"]}, "security"), ({"category": "api"}, "integration"), ({"category": "resilience"}, "reliability"),
    ({"kind": "axe_violation"}, "accessibility"), ({"kind": "ux_no_feedback"}, "ux"), ({"kind": "missing_header"}, "security"),
    ({"kind": "new_kind", "claimed": "data_integrity"}, "data_integrity"), ({"kind": "new_kind", "claimed": "nonsense"}, "functional"),
    ({"classification": "visual_defect"}, "visual")])
def test_everything_has_one_dimension(given, expected):
    assert classify.dimension(**given) == expected


def test_advice_and_usability_concerns_are_not_bugs():
    assert classify.judge_observation("ux_contrast", "medium", "deterministic").classification == "ux_concern"
    v = classify.judge_observation("anything", "critical", "ai_interpretation", claimed="improvement")
    assert (v.classification, v.severity, v.confidence) == ("improvement", "low", "low")
    assert classify.judge_observation("anything", "high", "runtime", claimed="confirmed_bug").classification == "potential_bug"
    assert classify.judge_observation("ux_contrast", "high", "ai_interpretation").classification == "unverified"


def test_symptom_and_cause_are_kept_apart():
    found = {"text": "KeyError at a.py:3", "evidence_level": "runtime", "confidence": "high", "basis": ["trace"], "hypothesis": {"text": "h"}}
    about = {"expected": "5", "actual": "7", "title": "t"}
    seen = classify.causes(found, **about, reproduced=True)
    assert seen["symptom"] == "Expected 5, but got 7." and seen["confirmed_cause"]["text"] == "KeyError at a.py:3" and seen["possible_causes"] == []
    assert classify.causes(seen, **about, reproduced=True) == seen and seen["hypothesis"] == {"text": "h"}
    once = classify.causes(found, **about, reproduced=False)
    assert once["confirmed_cause"] is None and len(once["possible_causes"]) == 1


def test_impact_says_only_what_is_known():
    assert classify.impact(severity="critical", classification="confirmed_bug") == ""
    text = classify.impact(severity="high", classification="confirmed_bug", feature="Checkout", feature_risk="critical",
                           rules=[("A refund is never more than the payment", "inferred", "confirmed")])
    assert "a person confirmed" in text and "Checkout, an area of critical risk" in text
    assert "not confirmed" in classify.impact(severity="low", classification="potential_bug", rules=[("X", "inferred", "proposed")])
