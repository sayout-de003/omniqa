"""Project and organization reports against a real database."""

from datetime import timedelta

import pytest
from omniqa.core.tenancy import system_session
from omniqa.db import models as m

KINDS = ["features", "execution", "defects", "security", "performance", "visual", "accessibility", "release", "repairs"]


@pytest.fixture
def org(make_org):
    o = make_org()
    common = {"organization_id": o.org_id, "project_id": o.project_id}
    with system_session() as db:
        feature = m.Feature(**common, key="f1", name="Checkout", status="verified", sources=["ui"])
        guess = m.Feature(**common, key="f2", name="Export", status="inferred", sources=["source"])
        db.add_all([feature, guess])
        db.flush()
        scenarios = [m.Scenario(**common, feature_id=feature.id, key=f"s{i}", title=f"Scenario {i}", category=c, risk="high",
                                priority=1, adapter="api", state="approved") for i, c in enumerate(["api", "security", "api"])]
        run = m.TestRun(**common, environment_id=o.environment_id, status="completed", branch="main", started_at=m.now(),
                        finished_at=m.now(), gate={"passed": False, "rules": [
                            {"key": "x", "description": "All pass", "passed": False, "detail": "Scenario 1"}]},
                        summary={"coverage": {"features": {"covered": 1, "total": 2, "percent": 50.0}},
                                 "executions": {"passed": 1, "failed": 1, "flaky": 1, "not_evaluated": 0}, "problems": [],
                                 "page_metrics": {"/": {"ttfb_ms": 12.4, "cls": 0.01, "lcp_ms": None, "visual_change_1280x800": 0.02}},
                                 "checks": {"load": {"status": "completed", "metrics": {
                                     "profile": "steady", "users": 2, "seconds": 5, "notes": ["n"],
                                     "total": {"requests": 10, "errors": 1, "error_rate": 0.1},
                                     "stages": {"steady": {"requests": 10, "errors": 1, "p50_ms": 5}}, "requests": {}}}}})
        old = m.TestRun(**common, environment_id=o.environment_id, status="completed", started_at=m.now() - timedelta(days=200),
                        finished_at=m.now() - timedelta(days=200))
        db.add_all([*scenarios, run, old])
        db.flush()
        versions = [m.ScenarioVersion(organization_id=o.org_id, scenario_id=s.id, version=1, spec={}) for s in scenarios]
        db.add_all(versions)
        db.flush()
        for s, v, status, flaky in zip(scenarios, versions, ["passed", "failed", "failed"], [False, False, True], strict=True):
            db.add(m.ScenarioExecution(**common, run_id=run.id, scenario_id=s.id, scenario_version_id=v.id, status=status,
                                       flaky=flaky, result={"summary": f"{s.title} {status}"}))
        finding = m.Finding(**common, first_run_id=run.id, last_run_id=run.id, key="k1", title="<b>Leak</b>",
                            classification="security_vulnerability", severity="high", confidence="high",
                            evidence_level="deterministic", source_refs=[{"path": "a.py", "line_start": 3}],
                            root_cause={"text": "Missing filter", "confidence": "low"})
        db.add_all([finding, m.Finding(**common, first_run_id=run.id, last_run_id=run.id, key="obs:axe_violation:/:label",
                                       title="Label", classification="accessibility_defect", severity="medium",
                                       confidence="high", evidence_level="correlated")])
        repo = m.Repository(**common, provider="github", full_name="acme/shop")
        db.add(repo)
        db.flush()
        proposal = m.RepairProposal(**common, finding_id=finding.id, repository_id=repo.id, base_commit="a" * 40,
                                    status="verified", strategy="Filter by owner")
        db.add(proposal)
        db.flush()
        db.add(m.RepairExecution(organization_id=o.org_id, proposal_id=proposal.id, ok=True, result={
            "patch_applied": True, "fixed": ["t"], "new_failures": [], "replay": None}))
        db.commit()
        o.run_id = run.id
    return o


def report(client, org, kind, **params):
    r = client.get(f"/api/v1/projects/{org.project_id}/reports/{kind}", headers=org.headers, params=params)
    assert r.status_code == 200, r.text
    return {s["key"]: s for s in r.json()["sections"]}


def figures(section):
    return {f["key"]: f["value"] for f in section["figures"]}


@pytest.mark.parametrize("format", ["json", "html", "csv", "pdf"])
@pytest.mark.parametrize("kind", KINDS)
def test_every_report_in_every_format(client, org, kind, format):
    r = client.get(f"/api/v1/projects/{org.project_id}/reports/{kind}", headers=org.headers,
                   params={"format": format, "download": True})
    assert r.status_code == 200, r.text
    assert "attachment" in r.headers["content-disposition"] and "sandbox" in r.headers["content-security-policy"]
    if format == "pdf":
        assert r.content.startswith(b"%PDF-")
    elif format == "html":
        assert "<b>Leak" not in r.text


def test_numbers_come_from_the_period(client, org):
    s = report(client, org, "execution")
    assert figures(s["results"]) == {"executions": 3, "passed": 1, "failed": 1, "flaky": 1, "skipped": 0, "not_evaluated": 0,
                                     "pass_rate": 33.3}
    assert [r["id"] for r in s["runs"]["rows"]] == [org.run_id]
    assert {r["scenario"] for r in s["not_passed"]["rows"]} == {"Scenario 1", "Scenario 2"}
    assert figures(report(client, org, "execution", branch="other")["results"])["executions"] == 0
    assert figures(report(client, org, "execution", category="security")["results"])["executions"] == 1


def test_coverage_stays_separate_and_inference_is_marked(client, org):
    s = report(client, org, "features")
    assert figures(s["totals"]) == {"discovered": 2, "tested": 1, "untested": 1}
    assert [(r["type"], r["percent"]) for r in s["coverage"]["rows"]][:2] == [("Features exercised", 50.0), ("Scenarios evaluated", None)]
    assert {r["name"]: r["basis"] for r in s["features"]["rows"]} == {"Checkout": "measured", "Export": "inferred"}
    s = report(client, org, "defects")
    assert {r["title"]: r["basis"] for r in s["findings"]["rows"]} == {"<b>Leak</b>": "measured", "Label": "inferred"}
    assert s["causes"]["basis"] == "inferred" and s["causes"]["rows"][0]["cause"] == "Missing filter"


def test_special_reports(client, org):
    assert [r["title"] for r in report(client, org, "security")["findings"]["rows"]] == ["<b>Leak</b>"]
    assert report(client, org, "accessibility")["rules"]["rows"][0]["rule"] == "label"
    assert report(client, org, "visual")["comparisons"]["rows"][0]["changed"] == 2.0
    speed = report(client, org, "performance")
    assert speed["pages"]["rows"][0]["ttfb_ms"] == 12 and figures(speed["load"])["error_rate"] == 10.0
    release = report(client, org, "release")
    assert figures(release["gate"])["gate"] == "failed" and release["risks"]["total"] == 1
    assert figures(release["repairs"])["repairs"] == 1
    assert report(client, org, "repairs")["verification"]["rows"][0]["replay"] == "not repeated"


def test_organization_report(client, org):
    url = f"/api/v1/organizations/{org.org_id}/reports/quality"
    s = {x["key"]: x for x in client.get(url, headers=org.headers).json()["sections"]}
    assert figures(s["summary"]) == {"projects": 1, "without_runs": 0, "gate_passed": 0, "gate_failed": 1, "open_critical": 0,
                                     "open_high": 1}
    assert s["coverage"]["rows"][0]["features"] == 50.0 and s["coverage"]["rows"][0]["source"] is None
    for format in ("html", "csv", "pdf"):
        assert client.get(url, headers=org.headers, params={"format": format}).status_code == 200


def test_run_report_as_pdf(client, org):
    r = client.get(f"/api/v1/test-runs/{org.run_id}/report", headers=org.headers, params={"format": "pdf"})
    assert r.status_code == 200 and r.content.startswith(b"%PDF-") and r.headers["content-type"] == "application/pdf"


def test_other_organizations_and_bad_periods(client, org, make_org):
    other = make_org()
    assert client.get(f"/api/v1/projects/{org.project_id}/reports/defects", headers=other.headers).status_code == 404
    assert client.get(f"/api/v1/organizations/{org.org_id}/reports/quality", headers=other.headers).status_code == 404
    r = client.get(f"/api/v1/projects/{org.project_id}/reports/defects", headers=org.headers,
                   params={"environment_id": other.environment_id})
    assert r.status_code == 404
    for period in ({"from": "2020-01-01T00:00:00Z", "to": "2022-01-01T00:00:00Z"}, {"from": "2999-01-01T00:00:00Z"}):
        assert client.get(f"/api/v1/projects/{org.project_id}/reports/defects", headers=org.headers, params=period).status_code == 422
