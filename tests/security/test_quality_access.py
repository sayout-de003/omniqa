import pytest
from omniqa.core.permissions import DEFAULT_ROLES
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.quality import service as quality
from sqlalchemy import select
from test_identity_access import add_member


def assessed(org, version="1.0"):
    with tenant_session(org.org_id) as db:
        run = m.TestRun(organization_id=org.org_id, project_id=org.project_id, environment_id=org.environment_id, status="completed",
                        application_version=version, config={})
        db.add(run)
        db.flush()
        quality.assess(db, run.id)
        return run.id


def test_another_tenants_quality_answers_404(client, make_org):
    a, b = make_org(), make_org()
    mine, theirs = assessed(a), assessed(b, "secret-2.0")
    project = f"/projects/{b.project_id}/quality"
    for method, path, body in [
        ("get", project, None), ("get", f"{project}/history", None), ("get", f"{project}/trend", None), ("get", f"{project}/effectiveness", None),
        ("get", f"{project}/compare?base={theirs}&head={theirs}", None), ("get", f"{project}/policy", None),
        ("put", f"{project}/policy", {"weights": {"ux": 0}}), ("get", f"/test-runs/{theirs}/quality", None),
        # The other tenant's records inside a request about our own project.
        ("get", f"/projects/{a.project_id}/quality/compare?base={mine}&head={theirs}", None),
        ("get", f"/projects/{a.project_id}/quality/compare?base={mine}&head=secret-2.0", None),
        ("get", f"/projects/{a.project_id}/quality?environment_id={b.environment_id}", None),
    ]:
        r = client.request(method, "/api/v1" + path, json=body, headers=a.headers)
        assert r.status_code == 404, (method, path, r.status_code)
    with tenant_session(b.org_id) as db:
        assert db.scalars(select(m.QualityPolicy)).all() == []


def test_row_level_security_covers_the_assessments(make_org):
    a, b = make_org(), make_org()
    run_id = assessed(b)
    with tenant_session(a.org_id) as db:
        assert quality.for_run(db, run_id) is None


@pytest.mark.parametrize("role", ["viewer", "developer", "auditor"])
def test_who_may_read_cannot_change_the_policy(client, make_org, role):
    o = make_org()
    assert "environments:manage" not in DEFAULT_ROLES[role]
    _, headers = add_member(o, role)
    url = f"/api/v1/projects/{o.project_id}/quality/policy"
    assert client.get(url, headers=headers).status_code == 200
    assert client.put(url, json={"rules": {"no_confirmed_critical_defects": False}}, headers=headers).status_code == 403


def test_a_policy_change_is_audited(client, make_org):
    o = make_org()
    assert client.put(f"/api/v1/projects/{o.project_id}/quality/policy", json={"rules": {"max_regressions": 3}}, headers=o.headers).status_code == 200
    with tenant_session(o.org_id) as db:
        e = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == "quality_policy.updated"))
        assert e.target_id == o.project_id and e.data["rules"]["max_regressions"] == 3


def test_text_of_the_tested_application_is_escaped_in_the_report(client, make_org):
    o = make_org()
    with tenant_session(o.org_id) as db:
        db.add(m.Finding(organization_id=o.org_id, project_id=o.project_id, key="k", title="<script>alert(1)</script>", classification="confirmed_bug",
                         severity="critical", confidence="high", evidence_level="deterministic", dimension="functional"))
    run_id = assessed(o)
    page = client.get(f"/api/v1/test-runs/{run_id}/report?format=html", headers=o.headers)
    assert page.status_code == 200 and "<script>" not in page.text and "&lt;script&gt;" in page.text
