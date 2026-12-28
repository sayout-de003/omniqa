"""The numbers of docs/architecture/QUALITY_INDEX.md, and the promises that go with them."""

import pytest
from omniqa.modules.quality.readiness import ReadinessFacts, ReadinessRules, evaluate
from omniqa.modules.quality.scoring import ENOUGH, WEIGHTS, Defect, Tally, coverage, judge, overall, score
from omniqa_contracts.quality import Dimension as D

SCORED = [d for d in D if d in WEIGHTS]


def tally(d, passed=0, failed=0, blocked=0, flaky=0, risk="medium", breadth=None, defects=()):
    t = Tally(d, breadth=breadth, defects=list(defects))
    for outcome, n in (("passed", passed), ("failed", failed), ("blocked", blocked), ("flaky", flaky)):
        for _ in range(n):
            t.add(outcome, risk, "The environment was down." if outcome == "blocked" else "")
    return t


def full(**replaced):
    out = {d: tally(d, passed=ENOUGH[d]) for d in D}
    return out | {D(k): v for k, v in replaced.items()}


def result(tallies, regression=(1.0, 100.0), weights=WEIGHTS):
    return overall(tallies, weights, regression)


def test_the_weights_are_the_documented_ones():
    assert sum(WEIGHTS.values()) == 100 and WEIGHTS["data_integrity"] + WEIGHTS["reliability"] == 12
    assert not {"exploratory", "product"} & set(WEIGHTS)
    assert result(full())["index"] == 100


@pytest.mark.parametrize(("blocked", "status"), [(0, "not_tested"), (4, "blocked")])
def test_nothing_tested_and_everything_blocked_give_no_number(blocked, status):
    tallies = {d: tally(d, blocked=blocked) for d in D}
    r = result(tallies, (0.0, None))
    assert r["index"] is None and r["coverage"] == 0 and r["scores"]["note"]
    assert all(r["scores"][k]["score"] is None for k in ("technical", "business", "user_experience"))
    for t in tallies.values():
        d = judge(t, 1)
        assert d["status"] == status and d["score"] is None and d["reasons"]
    if blocked:
        assert any("The environment was down." in x for x in d["reasons"])


def test_one_critical_defect_among_many_passes_is_not_averaged_away():
    f = tally(D.FUNCTIONAL, passed=39, defects=[Defect("Orders are charged twice", "critical", "high", True)])
    f.add("failed", "critical")
    assert score(f) == pytest.approx(40)
    r = result(full(functional=f))
    assert r["index"] == 50 and "critical" in r["scores"]["note"]
    assert r["scores"]["technical"]["score"] <= 50 and r["scores"]["user_experience"]["score"] == 100
    d = judge(f, 15)
    assert d["status"] == "issues_found" and "Orders are charged twice" in d["reasons"][0]


def test_the_documented_example_of_a_partly_tested_product():
    tallies = {d: tally(d) for d in D} | {
        D.FUNCTIONAL: tally(D.FUNCTIONAL, passed=12, blocked=8, breadth=0.6), D.SECURITY: tally(D.SECURITY, passed=5),
        D.ACCESSIBILITY: tally(D.ACCESSIBILITY, passed=4), D.PERFORMANCE: tally(D.PERFORMANCE, passed=4),
        D.VISUAL: tally(D.VISUAL, passed=4, blocked=4)}
    r = result(tallies, (0.0, None))
    assert (r["index"], r["coverage"]) == (39.4, 0.394)


@pytest.mark.parametrize("d", SCORED)
def test_leaving_something_out_never_gives_a_higher_index_than_passing_it(d):
    best = result(full())["index"]
    for worse in (tally(d), tally(d, blocked=3), tally(d, passed=ENOUGH[d], blocked=2), tally(d, passed=1), tally(d, passed=ENOUGH[d], flaky=1)):
        got = result(full(**{str(d): worse}))["index"]
        assert got is None or got < best


def test_without_a_functional_result_there_is_no_number():
    r = result(full(functional=tally(D.FUNCTIONAL, blocked=5)))
    assert r["index"] is None and "functional" in r["scores"]["note"]


def test_verified_needs_enough_checks_and_nothing_open():
    assert judge(tally(D.SECURITY, passed=5), 15)["status"] == "verified"
    possible = Defect("Maybe", "medium", "medium", False)
    for t in (tally(D.SECURITY, passed=4), tally(D.SECURITY, passed=5, failed=1), tally(D.SECURITY, passed=30, flaky=1),
              tally(D.SECURITY, passed=30, defects=[possible]), tally(D.SECURITY, passed=20, breadth=0.5)):
        assert judge(t, 15)["status"] == "partially_tested"
    t = tally(D.SECURITY, passed=50)
    t.add("blocked", "critical", "It may delete data.")
    assert judge(t, 15)["status"] == "partially_tested"


def test_defects_weigh_by_severity_and_confidence():
    def one(severity, confidence):
        return score(tally(D.UX, passed=3, defects=[Defect("x", severity, confidence, True)]))

    assert one("critical", "high") < one("high", "high") < one("high", "low") < one("low", "high") < one("info", "high") == 100
    assert coverage(tally(D.UX, passed=3)) == 1


def test_fit_for_purpose_is_never_verified():
    t = tally(D.PRODUCT, passed=10)
    t.for_people = True
    assert judge(t, 0)["status"] == "partially_tested"


# ---------------------------------------------------------------- readiness
def good(**kw):
    return ReadinessFacts(**{"rules_total": 2, "workflows_total": 3, "evaluated": 10, "with_evidence": 10, "regressions": [], "features_total": 4} | kw)


def ready(facts, policy=None, **statuses):
    dims = [judge(full()[d], 1) | ({"status": statuses[d]} if d in statuses else {}) for d in D]
    r = evaluate(policy or ReadinessRules(), facts, dims)
    return r["ready"], {x["key"]: x["result"] for x in r["rules"]}


def test_ready_only_when_every_rule_passes():
    assert ready(good())[0] is True


@pytest.mark.parametrize(("change", "statuses", "rule"), [
    ({"rules_total": 0}, {}, "critical_rules_tested"), ({"rules_for_people": ["Refunds need a second person"]}, {}, "critical_rules_tested"),
    ({"workflows_total": 0}, {}, "critical_workflows_covered"),
    ({"workflows_total": 1, "workflows_blocked": ["Delete account (not allowed)"]}, {}, "critical_workflows_covered"),
    ({"evaluated": 0, "with_evidence": 0}, {}, "min_evidence_percent"), ({"evaluated": 0}, {}, "no_confirmed_critical_defects"),
    ({"regressions": None}, {}, "max_regressions"), ({}, {"security": "not_tested"}, "no_open_critical_security"),
    ({}, {"performance": "blocked"}, "max_performance_defects"), ({}, {"accessibility": "not_tested"}, "max_accessibility_defects"),
    ({"features_total": 0}, {}, "untested_areas_disclosed")])
def test_unknown_is_never_a_pass(change, statuses, rule):
    verdict, rules = ready(good(**change), **statuses)
    assert verdict is None and rules[rule] == "unknown"


@pytest.mark.parametrize(("change", "rule"), [
    ({"critical_security": ["x"]}, "no_open_critical_security"), ({"critical_defects": ["x"]}, "no_confirmed_critical_defects"),
    ({"rules_untested": ["x"]}, "critical_rules_tested"), ({"rules_broken": ["x"]}, "critical_rules_tested"),
    ({"workflows_missing": ["x"]}, "critical_workflows_covered"), ({"workflows_failed": ["x"]}, "critical_workflows_covered"),
    ({"with_evidence": 5}, "min_evidence_percent"), ({"regressions": ["x"]}, "max_regressions"),
    ({"performance_defects": 1}, "max_performance_defects"), ({"accessibility_defects": 1}, "max_accessibility_defects")])
def test_a_broken_rule_wins_over_an_unknown_one(change, rule):
    verdict, rules = ready(good(**change), security="not_tested")
    assert verdict is False and rules[rule] == "fail"


def test_rules_can_be_switched_off_and_an_empty_policy_proves_nothing():
    off = {k: False if isinstance(v, bool) else None for k, v in ReadinessRules().model_dump().items()}
    assert ready(good(critical_defects=["x"]), ReadinessRules(**off)) == (None, {})
    verdict, rules = ready(good(slowest_paint_ms=5000), ReadinessRules(max_largest_paint_ms=2500))
    assert verdict is False and rules["max_largest_paint_ms"] == "fail"
