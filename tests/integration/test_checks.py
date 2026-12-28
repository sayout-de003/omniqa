"""The checks from the API to the findings: planning, leasing, secrets, approvals and results. No Temporal is needed."""

import pytest
from omniqa.core.permissions import DEFAULT_ROLES
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.checks import service as checks
from omniqa.modules.test_runs import service as runs
from omniqa.workflows import activities
from omniqa_contracts.discovery import Observation
from sqlalchemy import select
from test_execution_control import API, bearer, clean, complete, job_row, lease, make_run, result  # noqa: F401 - fixture

DSN = "postgresql://reader:s3cret-pass@db.example.com:5432/shop"
LIMITS = {"max_users": 10, "max_requests_per_second": 20, "max_seconds": 60}


def approve_load(o, **kw):
    with tenant_session(o.org_id) as db:
        db.add(m.LoadApproval(organization_id=o.org_id, environment_id=o.environment_id, approved_by=o.user_id,
                              **{"base_url": "https://shop.example.com", **LIMITS, **kw}))


def store_database(client, o):
    r = client.put(f"{API}/environments/{o.environment_id}/database", headers=o.headers, json={"url": DSN})
    assert r.status_code == 200, r.text
    return r


def plan(o, *names, load=False, **kw):
    """(run id, job ids)"""
    run_id = make_run(o, kind="checks", config={"checks": list(names)}, **kw)
    with tenant_session(o.org_id) as db:
        return run_id, checks.plan_checks(db, db.get(m.TestRun, run_id), load=load)


def output(**kw):
    o = Observation(key="db:orphaned_rows:orders", kind="orphaned_rows", title="Rows in orders point to missing rows",
                    severity="high", evidence_level="deterministic", data={"check": "database", "fix": "Repair the rows."})
    return {"observations": [o.model_dump(mode="json")], "metrics": {"database": {"tables": 3}}, "problems": {}} | kw


def test_the_connection_string_is_write_only_and_reaches_only_the_worker(client, make_org):
    o = make_org()
    assert "s3cret" not in store_database(client, o).text
    assert "s3cret" not in client.get(f"{API}/environments/{o.environment_id}/database", headers=o.headers).text
    _, (job_id,) = plan(o, "database")
    leased = lease(client).json()
    assert leased["secrets"] == {"database_url": DSN} and "s3cret" not in str(leased["job"])
    assert "s3cret" not in str(job_row(o, job_id).payload)
    with tenant_session(o.org_id) as db:
        assert "s3cret" not in db.scalar(select(m.DatabaseConnection.secret))
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "credential.accessed")))
        assert [e.data["job_id"] for e in events] == [job_id] and "s3cret" not in str(events[0].data)


def test_results_become_findings_once_and_are_shown_per_check(client, make_org):
    o = make_org()
    store_database(client, o)
    run_id, ids = plan(o, "database")
    leased = lease(client).json()
    assert complete(client, leased, result(leased, output=output())).json()["status"] == "completed"
    for _ in range(2):  # Temporal may repeat an activity
        assert activities.ingest_audits(o.org_id, run_id, ids) == []
    (row,) = client.get(f"{API}/test-runs/{run_id}/checks", headers=o.headers).json()
    assert row["status"] == "completed" and row["findings"] == 1 and row["metrics"] == {"tables": 3}
    with tenant_session(o.org_id) as db:
        (finding,) = db.scalars(select(m.Finding))
        assert finding.severity == "high"
    assert activities.finalize_run(o.org_id, run_id, "finished", []) == "completed"


@pytest.mark.parametrize("bad", [{"observations": "none"}, {"metrics": None}, {"observations": [{"key": 1}]}])
def test_a_worker_result_that_does_not_fit_is_rejected(client, make_org, bad):
    o = make_org()
    store_database(client, o)
    run_id, ids = plan(o, "database")
    leased = lease(client).json()
    assert complete(client, leased, result(leased, output=output(**bad))).json()["status"] == "failed"
    activities.ingest_audits(o.org_id, run_id, ids)
    assert client.get(f"{API}/test-runs/{run_id}/checks", headers=o.headers).json()[0]["status"] == "failed"
    assert activities.finalize_run(o.org_id, run_id, "finished", []) == "failed"


@pytest.mark.parametrize("url", [
    "postgresql://u:hunter22@10.0.0.5/shop", "postgresql://u:hunter22@localhost/shop", "sqlite:////srv/hunter22.db",
    "postgresql://u:hunter22@db.example.com/shop?options=-c", "postgresql://u:hunter22@db.example.com/shop?sslmode=disable",
    "oracle://u:hunter22@db.example.com/x", "not a url hunter22"])
def test_private_and_odd_addresses_are_refused_without_repeating_them(client, make_org, url):
    o = make_org()
    r = client.put(f"{API}/environments/{o.environment_id}/database", headers=o.headers, json={"url": url})
    assert r.status_code == 422 and "hunter22" not in r.text


def test_an_agent_makes_a_private_database_possible_and_losing_it_stops_the_lease(client, make_org):
    o = make_org()
    with tenant_session(o.org_id) as db:
        agent = m.WorkerAgent(organization_id=o.org_id, name="a", token_hash=o.org_id, operations=["database.check"])
        db.add(agent)
        db.flush()
        db.get(m.Environment, o.environment_id).agent_id = agent.id
    r = client.put(f"{API}/environments/{o.environment_id}/database", headers=o.headers,
                   json={"url": "postgresql://u:p@10.0.0.5/shop"})
    assert r.status_code == 200
    with tenant_session(o.org_id) as db:
        db.get(m.Environment, o.environment_id).agent_id = None
    _, (job_id,) = plan(o, "database")
    assert lease(client).status_code == 204
    assert job_row(o, job_id).status == "failed"


def test_nothing_runs_or_is_shared_by_default(client, make_org):
    o = make_org()
    body = client.get(f"{API}/projects/{o.project_id}/checks?environment_id={o.environment_id}", headers=o.headers).json()
    assert body["share_dependencies"] is False and not any(c["enabled"] or c["ready"] for c in body["checks"])
    run_id = make_run(o, kind="full")
    with tenant_session(o.org_id) as db:
        assert checks.plan_checks(db, db.get(m.TestRun, run_id)) == []


def test_a_check_that_cannot_run_is_reported_not_hidden(client, make_org):
    o = make_org()
    r = client.patch(f"{API}/projects/{o.project_id}/checks", headers=o.headers, json={"enabled": ["database", "rules"]})
    assert r.status_code == 200, r.text
    run_id = make_run(o, kind="full")
    with tenant_session(o.org_id) as db:
        run = db.get(m.TestRun, run_id)
        assert checks.plan_checks(db, run) == []
        assert {k: v["status"] for k, v in run.summary["checks"].items()} == {"database": "skipped", "rules": "skipped"}
        assert len(checks.problems(run)) == 2


def test_dependencies_need_consent(client, make_org):
    o = make_org()
    r = client.post(f"{API}/projects/{o.project_id}/checks/run", headers=o.headers,
                    json={"environment_id": o.environment_id, "checks": ["dependencies"]})
    assert r.status_code == 403 and r.json()["error"]["code"] == "dependency_sharing_off"


# ---------------------------------------------------------------- load tests
def test_a_load_test_needs_an_approval_and_gets_its_limits(client, make_org):
    o = make_org()
    start = {"environment_id": o.environment_id, "checks": ["load"]}
    r = client.post(f"{API}/projects/{o.project_id}/checks/run", headers=o.headers, json=start)
    assert r.status_code == 403 and r.json()["error"]["code"] == "load_not_approved"
    approve_load(o)
    assert client.post(f"{API}/projects/{o.project_id}/checks/run", headers=o.headers, json=start).status_code == 201
    plan(o, "load", load=True)
    leased = lease(client).json()
    policy = leased["job"]["policy"]
    assert policy["load"] == LIMITS and policy["network"]["max_requests"] <= 20 * 60 and leased["heartbeat_seconds"] == 1


def test_withdrawing_the_approval_stops_queued_and_running_tests(client, make_org):
    o = make_org()
    approve_load(o)
    _, (job_id,) = plan(o, "load", load=True)
    leased = lease(client).json()
    assert client.delete(f"{API}/environments/{o.environment_id}/load-approval", headers=o.headers).status_code == 204
    beat = client.post(f"/internal/v1/jobs/{job_id}/heartbeat", headers=bearer(leased)).json()
    assert beat["cancel"] is True
    run_id, ids = plan(o, "load", load=True)
    assert ids == []


def test_a_changed_address_ends_the_approval_also_for_a_queued_test(client, make_org):
    o = make_org()
    approve_load(o)
    _, (job_id,) = plan(o, "load", load=True)
    with tenant_session(o.org_id) as db:
        db.get(m.Environment, o.environment_id).base_url = "https://other.example.com"
    assert lease(client).status_code == 204
    assert job_row(o, job_id).status == "failed"


def test_production_needs_an_approved_run_and_exactly_what_was_approved(client, make_org):
    o = make_org()
    approve_load(o)
    with tenant_session(o.org_id) as db:
        db.get(m.Environment, o.environment_id).is_production = True
    run_id, ids = plan(o, "load", load=True)
    assert ids == []  # not approved
    with tenant_session(o.org_id) as db:
        run = db.get(m.TestRun, run_id)
        assert any("load test" in r for r in run.config["approval_reasons"])
        runs.approve(db, run, o.user_id)
        run.summary = {}
        assert len(checks.plan_checks(db, run, load=True)) == 1
    second = make_run(o, kind="checks", config={"checks": ["load"]})
    with tenant_session(o.org_id) as db:
        run = db.get(m.TestRun, second)
        runs.approve(db, run, o.user_id)
        db.scalar(select(m.LoadApproval)).max_requests_per_second = 500  # raised after the person looked
        assert checks.plan_checks(db, run, load=True) == []
        assert "changed" in run.summary["checks"]["load"]["reason"]


def test_an_api_key_cannot_approve_load(client, make_org):
    o = make_org()
    assert "runs:approve_sensitive" in DEFAULT_ROLES["owner"]
    r = client.put(f"{API}/environments/{o.environment_id}/load-approval", headers=o.headers,
                   json=LIMITS | {"authorization_confirmed": True})
    assert r.status_code == 403


def test_a_signed_in_person_approves_load_and_has_to_confirm(client, make_org, monkeypatch):
    from omniqa.core.crypto import new_token
    from omniqa.core.tenancy import system_session

    o = make_org()
    token, hashed = new_token("oqs")
    with system_session() as db:
        db.add(m.UserSession(user_id=o.user_id, token_hash=hashed, expires_at=m.now().replace(year=m.now().year + 1)))
    client.cookies.set("omniqa_session", token)
    headers = {"X-OmniQA-CSRF": "1", "X-Organization-Id": o.org_id}
    url = f"{API}/environments/{o.environment_id}/load-approval"
    r = client.put(url, headers=headers, json=LIMITS)
    assert r.status_code == 403 and r.json()["error"]["code"] == "authorization_required"
    r = client.put(url, headers=headers, json=LIMITS | {"authorization_confirmed": True})
    assert r.status_code == 200, r.text
    assert r.json()["valid"] is True and r.json()["approved_by"] == o.user_id
