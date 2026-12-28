"""From stored executions to findings, assessment, gate and report, against a real database."""

from datetime import timedelta

import pytest
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.ci.service import evaluate_gate
from omniqa.modules.defect_intelligence import counting
from omniqa.modules.defect_intelligence import service as defects
from omniqa.modules.evidence.service import store
from omniqa.modules.quality import service as quality
from omniqa.modules.scenarios import service as scenarios
from omniqa.modules.summaries import service as summaries
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.scenario import ScenarioSpec
from sqlalchemy import select

AREAS = ["orders", "users", "invoices", "reports", "carts", "refunds", "coupons", "stores", "tickets", "events", "themes", "labels"]


@pytest.fixture
def org(make_org):
    return make_org()


def new_run(db, org, **kw):
    run = m.TestRun(**{"organization_id": org.org_id, "project_id": org.project_id, "environment_id": org.environment_id, "status": "running",
                       "finished_at": m.now(), "config": {"use_llm": False}} | kw)
    db.add(run)
    db.flush()
    return run


def scenario(db, org, area, **kw):
    spec = {"key": f"t.{area}", "title": f"List {area}", "category": "functional", "adapter": "api", "user_role": "member", "steps": [
        {"title": "Ask", "do": {"action": "http_request", "method": "GET", "url": f"/api/{area}", "auth_role": "member"},
         "assertions": [{"kind": "http_status", "number": 200, "oracle": "specified"}]}]}
    return scenarios.create(db, organization_id=org.org_id, project_id=org.project_id, origin="generated", author="system",
                            spec=ScenarioSpec.model_validate(spec | kw))


def execute(db, org, run, s, status, *, purpose="test", got=None, severity="high", oracle="specified", **kw):
    area = s.key.removeprefix("t.")
    code = got or (200 if status == "passed" else 500)
    request = {"method": "GET", "route": f"/api/{area}", "url": f"https://shop.example.com/api/{area}", "status": code}
    result = {"status": status, "summary": kw.pop("summary", ""), "requests": [request], "failed_requests": [request] if code >= 400 else [],
              "assertions": [] if status == "blocked" else [{"step_index": 0, "passed": status == "passed", "expected": "status 200", "actual": str(code), "assertion": {
                  "kind": "http_status", "number": 200, "oracle": oracle, "severity_if_failed": severity}}]}
    e = m.ScenarioExecution(organization_id=org.org_id, project_id=org.project_id, run_id=run.id, scenario_id=s.id, finished_at=m.now(),
                            scenario_version_id=scenarios.current(db, s).id, purpose=purpose, status=status, result=result, **kw)
    db.add(e)
    db.flush()
    return e


def fail_twice(db, org, run, s, **kw):
    for purpose in ("test", "reproduce"):
        execute(db, org, run, s, "failed", purpose=purpose, failure_classification="application_failure", **kw)


def found(db):
    return list(db.scalars(select(m.Finding).order_by(m.Finding.id)))


def dims(row):
    return {d["dimension"]: d for d in row.dimensions}


# ---------------------------------------------------------------- findings
def test_one_broken_sign_in_is_not_many_defects(org, client):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        for a in AREAS:
            fail_twice(db, org, run, scenario(db, org, a), got=401)
        defects.investigate(db, run.id)
        rows = found(db)
        assert len(rows) == len(AREAS)  # each stays visible with its evidence
        assert sum(counting.counts(f) for f in rows) == 1
        assert {f.classification for f in rows} == {"potential_bug"} and {f.confidence for f in rows} == {"low"}
        assert all(f.verification["verdict"] == "doubtful" for f in rows)
        row = quality.assess(db, run.id)
        assert row.index is None and dims(row)["functional"]["counts"]["failed"] == 0
        assert row.readiness["ready"] is not True
        before = [(f.id, f.root_cause.get(counting.LINK)) for f in rows]
        defects.investigate(db, run.id)
        assert [(f.id, f.root_cause.get(counting.LINK)) for f in found(db)] == before
        lead = next(f.id for f in rows if counting.counts(f))
    url = f"/api/v1/projects/{org.project_id}/findings"
    listed = client.get(url, headers=org.headers, params={"counted": True}).json()["items"]
    assert [x["id"] for x in listed] == [lead]
    # When the one that stands for the others is dismissed, they must not vanish with it.
    client.post(f"/api/v1/findings/{lead}/dismiss", headers=org.headers, json={"reason": "Wrong password"})
    listed = client.get(url, headers=org.headers, params={"counted": True, "status": "open"}).json()["items"]
    assert len(listed) == len(AREAS) - 1


def test_separate_server_errors_stay_separate_and_confirmed(org):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        for n, a in enumerate(AREAS):
            s = scenario(db, org, a)
            if n < 2:
                fail_twice(db, org, run, s)
            else:
                execute(db, org, run, s, "passed")
        defects.investigate(db, run.id)
        rows = found(db)
        assert len(rows) == 2 and all(counting.counts(f) and f.classification == "confirmed_bug" for f in rows)
        assert all(f.verification["verdict"] == "upheld" and f.dimension == "functional" for f in rows)


def test_a_person_can_say_that_it_is_intended(org):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        s = scenario(db, org, "orders")
        for a in AREAS[1:6]:
            execute(db, org, run, scenario(db, org, a), "passed")
        fail_twice(db, org, run, s, got=403)
        defects.investigate(db, run.id)
        (f,) = found(db)
        assert f.classification == "confirmed_bug"
        db.add(m.Annotation(organization_id=org.org_id, project_id=org.project_id, finding_id=f.id, kind="intended", text="Members see no orders"))
        db.flush()
        defects.investigate(db, run.id)
        assert f.classification == "expected_behavior" and "Members see no orders" in f.verification["reason"]
        assert f.status == "open" and not counting.counts(f)
        assert evaluate_gate(db, run, "completed")["rules"]


# ---------------------------------------------------------------- assessment
def test_a_run_that_tested_nothing(org):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        row = quality.assess(db, run.id)
        assert (row.index, row.coverage) == (None, 0) and len(row.dimensions) == 12
        assert {d["status"] for d in row.dimensions} == {"not_tested"} and all(d["reasons"] for d in row.dimensions)
        assert row.readiness["ready"] is None and not [r for r in row.readiness["rules"] if r["result"] == "pass"]


def test_a_run_where_everything_was_blocked(org):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        for a in AREAS:
            execute(db, org, run, scenario(db, org, a), "blocked", failure_classification="environment_failure", summary="The application is not reachable")
        row = quality.assess(db, run.id)
        f = dims(row)["functional"]
        assert row.index is None and f["status"] == "blocked" and f["counts"]["blocked"] == len(AREAS)
        assert any("not reachable" in r for r in f["reasons"])
        assert row.readiness["ready"] is not True


def everything(db, org, run, *, broken=None):
    """Enough passes in many dimensions, and optionally one critical failure."""
    categories = ["functional"] * 12 + ["business_logic"] * 6 + ["authorization"] * 6 + ["data_integrity"] * 4 + ["reliability"] * 4 + ["api"] * 4
    for n, c in enumerate(categories):
        key = f"{AREAS[n % len(AREAS)]}{n}"
        s = db.scalar(select(m.Scenario).where(m.Scenario.key == f"t.{key}")) or scenario(db, org, key, category=c, risk="critical" if n == 0 else "medium")
        if n == 0 and broken:
            fail_twice(db, org, run, s, severity="critical")
        else:
            execute(db, org, run, s, "passed")


def test_one_critical_defect_among_many_passes(org, client):
    with tenant_session(org.org_id) as db:
        clean, bad = new_run(db, org, application_version="1.0", commit_sha="a" * 40), None
        everything(db, org, clean)
        defects.investigate(db, clean.id)
        first = quality.assess(db, clean.id)
        assert first.index == 47  # half of what is not known about features and rules, and no page was audited
        bad = new_run(db, org, application_version="2.0", commit_sha="b" * 40)
        everything(db, org, bad, broken=True)
        defects.investigate(db, bad.id)
        row = quality.assess(db, bad.id)
        assert quality.assess(db, bad.id).id == row.id  # one row per run
        assert row.index is not None and row.index <= 50 and row.index < first.index
        assert dims(row)["functional"]["status"] == "issues_found"
        assert row.readiness["ready"] is False
        rules = {r["key"]: r["result"] for r in row.readiness["rules"]}
        assert rules["no_confirmed_critical_defects"] == rules["critical_workflows_covered"] == "fail" and rules["max_regressions"] == "unknown"
        a, b = clean.id, bad.id
    url = f"/api/v1/projects/{org.project_id}/quality"
    out = client.get(url, headers=org.headers).json()
    assert out["latest"]["run_id"] == b and [x["run_id"] for x in out["trend"]] == [a, b]
    assert client.get(f"/api/v1/test-runs/{b}/quality", headers=org.headers).json()["index"] == out["latest"]["index"]
    assert len(client.get(f"{url}/history", headers=org.headers).json()["items"]) == 2
    assert len(client.get(f"{url}/trend", headers=org.headers, params={"limit": 1}).json()) == 1
    for base, head in ((a, b), ("1.0", "2.0"), ("a" * 8, "b" * 8)):
        c = client.get(f"{url}/compare", headers=org.headers, params={"base": base, "head": head})
        assert c.status_code == 200, c.text
        c = c.json()
        assert c["index_change"] < 0 and [x["change"] for x in c["findings"]] == ["new"]
        assert next(d for d in c["dimensions"] if d["dimension"] == "functional")["status_after"] == "issues_found"
    assert client.get(f"{url}/compare", headers=org.headers, params={"base": a, "head": "9.9"}).status_code == 404


def test_rules_give_business_logic_its_breadth(org):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        everything(db, org, run)
        common = {"organization_id": org.org_id, "project_id": org.project_id, "provenance": "user_specified", "status": "confirmed"}
        limit = {"type": "limit", "entity": "order", "field": "total", "minimum": 0}
        db.add_all([m.BusinessRule(**common, key="a", statement="A total is not negative", kind="limit", definition=limit, last_checked_run_id=run.id, last_result="held"),
                    m.BusinessRule(**common, key="b", statement="A code is unique", kind="unique", definition={"type": "unique", "entity": "code", "fields": ["code"]})])
        db.flush()
        row = quality.assess(db, run.id)
        assert dims(row)["business_logic"]["coverage"] == 0.5
        rule = next(r for r in row.readiness["rules"] if r["key"] == "critical_rules_tested")
        assert rule["result"] == "fail" and "A code is unique" in rule["detail"] and "negative" not in rule["detail"]


def test_page_audits_count_only_what_was_measured(org):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        urls = [f"https://shop.example.com/{x}" for x in ("a", "b", "c")]
        db.add(m.TestJob(organization_id=org.org_id, project_id=org.project_id, run_id=run.id, idempotency_key=f"{run.id}:audit", operation="browser.audit",
                         status="completed", payload={"input": {"checks": ["accessibility", "visual"], "urls": urls}},
                         result={"output": {"metrics": {"/a": {"axe": {}}, "/b": {"axe": {}}, "/c": {"redirected_to": "/login"}}}}))
        db.flush()
        d = dims(quality.assess(db, run.id))
        assert (d["accessibility"]["counts"]["passed"], d["accessibility"]["counts"]["blocked"]) == (2, 1)
        assert d["visual"]["status"] == "blocked" and d["accessibility"]["status"] == "partially_tested"


@pytest.mark.parametrize(("output", "passed", "headers"), [
    ({"skipped": [{"url": "https://shop.example.com/a", "reason": "timeout"}], "complete": True}, 1, 1),
    ({"skipped": [], "complete": False}, 0, 1), ({"skipped": [], "complete": True}, 2, 1),
    ({"metrics": {"/a": {"status": 500}, "/b": {"redirected_to": "/login"}}, "skipped": [], "complete": True}, 0, 0)])
def test_a_page_that_was_not_audited_never_passes(org, output, passed, headers):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        urls = ["https://shop.example.com/a", "https://shop.example.com/b"]
        db.add(m.TestJob(organization_id=org.org_id, project_id=org.project_id, run_id=run.id, idempotency_key=f"{run.id}:audit", operation="browser.audit",
                         status="completed", payload={"input": {"checks": ["layout", "security_headers"], "urls": urls}}, result={"output": output}))
        db.flush()
        d = dims(quality.assess(db, run.id))
        assert (d["visual"]["counts"]["passed"], d["visual"]["counts"]["blocked"]) == (passed, 2 - passed)
        assert (d["security"]["counts"]["passed"], d["security"]["counts"]["blocked"]) == (headers, 1 - headers)


# ---------------------------------------------------------------- gate, reports, summary
def test_the_gate_uses_readiness_only_when_asked(org, client):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        everything(db, org, run)
        db.flush()
        keys = {r["key"] for r in evaluate_gate(db, run, "completed")["rules"]}
        assert not keys & {"require_readiness", "min_quality_index"}
        run_id = run.id
    url = f"/api/v1/projects/{org.project_id}/quality-gate"
    assert client.get(url, headers=org.headers).json()["require_readiness"] is False
    assert client.put(url, headers=org.headers, json={"require_readiness": True, "min_quality_index": 1}).status_code == 200
    with tenant_session(org.org_id) as db:
        run = db.get(m.TestRun, run_id)
        rules = {r["key"]: r for r in evaluate_gate(db, run, "completed")["rules"]}
        assert not rules["require_readiness"]["passed"] and not rules["min_quality_index"]["passed"]  # not assessed is not a pass
        quality.assess(db, run_id)
        rules = {r["key"]: r for r in evaluate_gate(db, run, "completed")["rules"]}
        assert rules["min_quality_index"]["passed"] and not rules["require_readiness"]["passed"] and "not known" in rules["require_readiness"]["detail"]


def test_reports_and_the_weekly_summary_show_quality(org, client):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        everything(db, org, run, broken=True)
        defects.investigate(db, run.id)
        index = quality.assess(db, run.id).index
        run_id = run.id
        week = summaries.build(db, org.org_id, summaries.week_start())
        assert week["projects"][0]["quality_index"] == index and week["projects"][0]["ready"] is False
        assert f"Quality index {index:g} of 100" in summaries.as_text(week)
    url = f"/api/v1/test-runs/{run_id}/report"
    data = client.get(url, headers=org.headers).json()
    assert data["quality"]["index"] == index and data["findings"][0]["verification"]["verdict"] == "upheld"
    page = client.get(url, headers=org.headers, params={"format": "html"}).text
    assert f"Quality index {index}" in page and "not calibrated" in page and "Ready: no" in page
    assert client.get(url, headers=org.headers, params={"format": "pdf"}).content.startswith(b"%PDF-")
    r = client.get("/api/v1/quality-summary/weekly", headers=org.headers, params={"day": m.now().date().isoformat()})
    assert r.status_code == 200 and r.json()["projects"][0]["assessed"] is True


def test_policy_is_stored_checked_and_used(org, client):
    url = f"/api/v1/projects/{org.project_id}/quality/policy"
    assert client.get(url, headers=org.headers).json()["weights"]["functional"] == 15
    for bad in ({"weights": {"product": 1}}, {"weights": {"ux": -1}}, {"rules": {"no_such_rule": True}}):
        assert client.put(url, headers=org.headers, json=bad).status_code == 422, bad
    body = {"weights": {"ux": 0}, "rules": {"max_regressions": None}}
    assert client.put(url, headers=org.headers, json=body).json()["weights"]["ux"] == 0
    with tenant_session(org.org_id) as db:
        row = quality.assess(db, new_run(db, org).id)
        assert dims(row)["ux"]["weight"] == 0 and "max_regressions" not in {r["key"] for r in row.readiness["rules"]}


def test_effectiveness_of_techniques(org, client):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        good, flaky = scenario(db, org, "orders", technique="state_transition"), scenario(db, org, "users", technique="boundary")
        for a in AREAS[2:8]:
            execute(db, org, run, scenario(db, org, a), "passed")
        fail_twice(db, org, run, good)
        execute(db, org, run, flaky, "failed", failure_classification="application_failure")
        execute(db, org, run, flaky, "passed", purpose="reproduce")
        defects.investigate(db, run.id)
    r = client.get(f"/api/v1/projects/{org.project_id}/quality/effectiveness", headers=org.headers)
    assert r.status_code == 200, r.text
    out = r.json()
    rows = {t["technique"]: t for t in out["techniques"]}
    assert rows["state_transition"]["upheld"] == 1 and rows["boundary"]["upheld"] == 0 and rows["boundary"]["flaky_percent"] == 100
    assert out["upheld"] == 1 and out["flaky_percent"] == 12.5 and out["scenarios"][0]["title"] == "List orders"
    bad = {"from": m.now().isoformat(), "to": (m.now() - timedelta(days=1)).isoformat()}
    assert client.get(f"/api/v1/projects/{org.project_id}/quality/effectiveness", headers=org.headers, params=bad).status_code == 422


def test_a_model_opinion_is_stored_and_changes_nothing(org, monkeypatch):
    from omniqa.adapters.llm.base import LLMReply
    from omniqa.agents import runner

    class Provider:
        name = "fake"

        def complete(self, **kw):
            return LLMReply('{"leaning": "defect", "reason": "It is real", "confidence": "high"}', "fake-1", 1, 1)

    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        fail_twice(db, org, run, scenario(db, org, "orders"), got=401)
        defects.investigate(db, run.id)
        (f,) = found(db)
        before = (f.classification, f.confidence, f.severity)
        monkeypatch.setattr(runner, "get_provider", lambda: Provider())
        run.config = {}
        defects.investigate(db, run.id)
        assert f.verification["opinion"]["leaning"] == "defect" and f.verification["opinion"]["evidence_level"] == "ai_interpretation"
        assert f.verification["verdict"] == "doubtful" and (f.classification, f.confidence, f.severity) == before


def test_evidence_completeness_is_measured(org):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        done = [execute(db, org, run, scenario(db, org, a), "passed") for a in AREAS[:4]]
        for e in done[:3]:
            store(db, project_id=org.project_id, run_id=run.id, type=EvidenceType.NETWORK_LOG, data=b"{}", mime_type="application/json",
                  scenario_execution_id=e.id)
        rule = next(r for r in quality.assess(db, run.id).readiness["rules"] if r["key"] == "min_evidence_percent")
        assert (rule["result"], rule["detail"]) == ("fail", "3 of 4")
