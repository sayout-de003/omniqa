import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from omniqa.core.config import get_settings
from omniqa.core.crypto import new_token
from omniqa.core.errors import Unavailable
from omniqa.core.tenancy import system_session, tenant_session
from omniqa.db import models as m
from omniqa.modules.evidence import service as evidence
from omniqa.modules.jobs import service as jobs
from omniqa.modules.test_runs import service as runs
from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import ConnectionCheckInput, ExecuteScenarioInput, RepositorySource
from omniqa_contracts.scenario import ScenarioSpec
from sqlalchemy import func, select

API, SCENARIO = "/api/v1", {
    "key": "home.open", "title": "Open home", "category": "ui", "adapter": "browser",
    "steps": [{"title": "Open", "do": {"action": "navigate", "url": "/"},
               "assertions": [{"kind": "http_status", "number": 200}]}]}


@pytest.fixture(autouse=True)
def clean(database, monkeypatch):
    """No Temporal here, and the cloud queue is shared by all organisations, so it starts empty."""

    def offline(*_a, **_k):
        raise Unavailable("offline")

    monkeypatch.setattr("omniqa.workflows.client.call", offline)
    with system_session() as db:
        for j in db.scalars(select(m.TestJob).where(m.TestJob.status.in_(["queued", "leased"]))):
            j.status = "cancelled"


def cloud():
    return {"Authorization": f"Bearer {get_settings().cloud_worker_key.get_secret_value()}"}


def lease(client, headers=None, operations=None):
    return client.post("/internal/v1/jobs/lease", headers=headers or cloud(), json={
        "worker_name": "w", "worker_version": "1", "operations": operations or [str(o) for o in Operation]})


def bearer(leased):
    return {"Authorization": f"Bearer {leased['execution_token']}"}


def make_run(o, **kw):
    with tenant_session(o.org_id) as db:
        return runs.create_run(db, organization_id=o.org_id, project_id=o.project_id, environment_id=o.environment_id, **kw).id


def make_job(o, run_id=None, agent_id=None, key="k"):
    """A scenario execution with its job."""
    run_id = run_id or make_run(o)
    with tenant_session(o.org_id) as db:
        s = m.Scenario(organization_id=o.org_id, project_id=o.project_id, key=key, title="Open home", category="ui",
                       risk="medium", priority=3, adapter="browser")
        db.add(s)
        db.flush()
        v = m.ScenarioVersion(organization_id=o.org_id, scenario_id=s.id, version=1, spec=SCENARIO)
        db.add(v)
        db.flush()
        ex = m.ScenarioExecution(organization_id=o.org_id, project_id=o.project_id, run_id=run_id, scenario_id=s.id,
                                 scenario_version_id=v.id)
        db.add(ex)
        db.flush()
        job = jobs.enqueue(db, organization_id=o.org_id, project_id=o.project_id, run_id=run_id,
                           environment_id=o.environment_id, operation=Operation.BROWSER_EXECUTE_SCENARIO,
                           idempotency_key=f"{run_id}:{key}", agent_id=agent_id, input=ExecuteScenarioInput(
                               base_url="https://shop.example.com", scenario=ScenarioSpec.model_validate(SCENARIO),
                               scenario_execution_id=ex.id))
        ex.job_id = job.id
        return run_id, job.id, ex.id


def result(leased, status="passed", ok=True, **kw):
    now = datetime.now(UTC).isoformat()
    passed = {"passed": True, "failed": False}.get(status)
    assertion = {"step_index": 0, "assertion": {"kind": "http_status", "number": 200}, "passed": passed}
    return {"lease_id": leased["lease_id"], "ok": ok, "output": {"status": status, "assertions": [assertion]} if ok else {},
            "usage": {"browser_seconds": 3}, "started_at": now, "finished_at": now} | kw


def complete(client, leased, body):
    return client.post(f"/internal/v1/jobs/{leased['job']['job_id']}/complete", headers=bearer(leased), json=body)


def upload(client, leased, data=b"hello", **meta):
    meta = {"type": "console_log", "mime_type": "text/plain", "sha256": hashlib.sha256(data).hexdigest(), "label": "log"} | meta
    return client.post(f"/internal/v1/jobs/{leased['job']['job_id']}/evidence", headers=bearer(leased),
                       files={"file": ("f", data)}, data={"meta": json.dumps(meta)})


def job_row(o, id_):
    with tenant_session(o.org_id) as db:
        return db.get(m.TestJob, id_)


# ---------------------------------------------------------------- protocol
def test_lease_to_completion_is_metered_once_and_idempotent(client, make_org):
    o = make_org()
    _, job_id, ex_id = make_job(o)
    leased = lease(client).json()
    assert leased["job"]["job_id"] == job_id and leased["job"]["attempt"] == 1
    assert leased["job"]["policy"]["network"] == {
        "allowed_hosts": ["shop.example.com"], "allow_private": False, "max_requests": 5000, "requests_per_second": 20}
    assert lease(client).status_code == 204
    beat = client.post(f"/internal/v1/jobs/{job_id}/heartbeat", headers=bearer(leased)).json()
    assert beat["cancel"] is False
    body = result(leased)
    assert complete(client, leased, body).json() == {"status": "completed"}
    assert complete(client, leased, body).json() == {"status": "completed"}
    with tenant_session(o.org_id) as db:
        assert db.get(m.ScenarioExecution, ex_id).status == "passed"
        assert db.scalars(select(m.UsageEvent.quantity).where(m.UsageEvent.meter == "browser_seconds")).all() == [3]


def test_enqueue_is_idempotent_and_keeps_tokens_out_of_the_payload(client, make_org):
    o = make_org()
    with tenant_session(o.org_id) as db:
        args = {"organization_id": o.org_id, "project_id": o.project_id, "run_id": None, "environment_id": None,
                "operation": Operation.CONNECTION_CHECK, "idempotency_key": f"check:repository:{o.project_id}:n",
                "input": ConnectionCheckInput(source=RepositorySource(clone_url="https://git.example.com/a.git", token="s3cret"))}
        a, b = jobs.enqueue(db, **args), jobs.enqueue(db, **args)
        assert a.id == b.id and "s3cret" not in json.dumps(a.payload)
    leased = lease(client).json()
    assert leased["job"]["input"]["source"]["token"] == "s3cret"
    assert leased["job"]["policy"]["network"]["allowed_hosts"] == ["git.example.com"]
    assert not any(k.startswith("_") for k in leased["job"])


def test_local_agent_jobs_go_only_to_that_agent(client, make_org):
    o, other = make_org(), make_org()
    tokens = {}
    for who in (o, other):
        token, hashed = new_token("oqa")
        with tenant_session(who.org_id) as db:
            agent = m.WorkerAgent(organization_id=who.org_id, name="mac", token_hash=hashed)
            db.add(agent)
            db.flush()
            tokens[who.org_id] = (agent.id, {"Authorization": f"Bearer {token}"})
    agent_id, headers = tokens[o.org_id]
    make_job(o, agent_id=agent_id)
    assert lease(client).status_code == 204
    assert lease(client, tokens[other.org_id][1]).status_code == 204
    got = lease(client, headers).json()
    assert got["job"]["policy"]["network"]["allow_private"] is True
    with tenant_session(o.org_id) as db:
        db.get(m.WorkerAgent, agent_id).revoked_at = m.now()
    assert lease(client, headers).status_code == 401


def test_tokens_are_bound_to_their_job(client, make_org):
    make_job(make_org())
    make_job(make_org())
    a, b = lease(client).json(), lease(client).json()
    r = client.post(f"/internal/v1/jobs/{b['job']['job_id']}/heartbeat", headers=bearer(a))
    assert r.status_code == 403
    assert client.post("/internal/v1/jobs/lease", headers={"Authorization": "Bearer nope"},
                       json={"worker_name": "w", "worker_version": "1", "operations": []}).status_code == 401


def test_retryable_failure_backs_off_and_then_is_dead(client, make_org):
    o = make_org()
    _, job_id, ex_id = make_job(o)
    for attempt in (1, 2, 3):
        leased = lease(client).json()
        assert leased["job"]["attempt"] == attempt
        body = result(leased, ok=False, retryable=True, error="browser crashed", failure_classification="infrastructure_failure")
        assert complete(client, leased, body).status_code == 200
        if attempt < 3:
            assert job_row(o, job_id).available_at > m.now()
            assert lease(client).status_code == 204
            with tenant_session(o.org_id) as db:
                db.get(m.TestJob, job_id).available_at = m.now()
    assert job_row(o, job_id).status == "dead"
    with tenant_session(o.org_id) as db:
        ex = db.get(m.ScenarioExecution, ex_id)
        assert (ex.status, ex.failure_classification) == ("blocked", "infrastructure_failure")
        assert db.scalar(select(func.count()).select_from(m.UsageEvent)) == 0  # our fault is not billed


def test_expired_lease_is_requeued_and_the_old_worker_is_shut_out(client, make_org):
    o = make_org()
    _, job_id, _ = make_job(o)
    old = lease(client).json()
    with tenant_session(o.org_id) as db:
        assert jobs.refresh(db, [job_id]).pending == [job_id]  # still alive
        db.get(m.TestJob, job_id).lease_expires_at = m.now() - timedelta(seconds=1)
        db.flush()
        jobs.refresh(db, [job_id])
        db.get(m.TestJob, job_id).available_at = m.now()
    new = lease(client).json()
    assert new["job"]["attempt"] == 2
    for r in (complete(client, old, result(old)), upload(client, old)):
        assert r.status_code == 409 and r.json()["error"]["code"] == "lease_lost"
    assert complete(client, new, result(new)).json()["status"] == "completed"


def test_a_job_nobody_picks_up_fails(make_org):
    o = make_org()
    _, job_id, _ = make_job(o)
    with tenant_session(o.org_id) as db:
        db.get(m.TestJob, job_id).available_at = m.now() - timedelta(minutes=31)
        db.flush()
        assert jobs.refresh(db, [job_id]).terminal == {job_id: "failed"}


@pytest.mark.parametrize("output", [
    {"status": "passed", "assertions": []},  # a pass without proof
    {"status": "sideways"},
])
def test_unsupported_worker_results_are_rejected(client, make_org, output):
    o = make_org()
    _, job_id, ex_id = make_job(o)
    leased = lease(client).json()
    assert complete(client, leased, result(leased) | {"output": output}).json()["status"] == "failed"
    with tenant_session(o.org_id) as db:
        assert db.get(m.ScenarioExecution, ex_id).status == "blocked"


# ---------------------------------------------------------------- evidence
def test_evidence_upload_download_and_redaction(client, make_org):
    o, stranger = make_org(), make_org()
    run_id, _, ex_id = make_job(o)
    leased = lease(client).json()
    assert upload(client, leased, sha256="0" * 64).json()["error"]["code"] == "checksum_mismatch"
    first = upload(client, leased, b"token=abc123", scenario_execution_id=ex_id).json()
    assert upload(client, leased, b"token=abc123", scenario_execution_id=ex_id).json() == first
    url = f"{API}/evidence/{first['evidence_id']}"
    got = client.get(url + "/content", headers=o.headers)
    assert got.content == b"token=abc123" and "sandbox" in got.headers["content-security-policy"]
    assert client.get(url, headers=stranger.headers).status_code == 404
    assert client.get(url + "/content", headers=stranger.headers).status_code == 404
    red = client.post(url + "/redact", headers=o.headers, json={"texts": ["abc123"]}).json()
    assert red["derived_from_id"] == first["evidence_id"] and red["redaction_status"] == "redacted"
    assert client.get(f"{API}/evidence/{red['id']}/content", headers=o.headers).content == b"token=[REDACTED]"
    assert client.get(url + "/content", headers=o.headers).content == b"token=abc123"
    assert len(client.get(f"{API}/test-runs/{run_id}/evidence", headers=o.headers).json()["items"]) == 2


def test_captured_html_is_never_served_as_html(client, make_org):
    o = make_org()
    make_job(o)
    leased = lease(client).json()
    id_ = upload(client, leased, b"<script>1</script>", type="dom_snapshot", mime_type="text/html").json()["evidence_id"]
    r = client.get(f"{API}/evidence/{id_}/content", headers=o.headers)
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")


def test_a_job_cannot_read_another_projects_evidence(client, make_org):
    a, b = make_org(), make_org()
    make_job(a)
    first = lease(client).json()
    id_ = upload(client, first).json()["evidence_id"]
    assert client.get(f"/internal/v1/jobs/{first['job']['job_id']}/evidence/{id_}", headers=bearer(first)).content == b"hello"
    make_job(b)
    second = lease(client).json()
    r = client.get(f"/internal/v1/jobs/{second['job']['job_id']}/evidence/{id_}", headers=bearer(second))
    assert r.status_code == 404


def test_tampering_is_detected_and_retention_purges(client, make_org):
    o = make_org()
    make_job(o)
    leased = lease(client).json()
    id_ = upload(client, leased).json()["evidence_id"]
    with tenant_session(o.org_id) as db:
        row = db.get(m.EvidenceAsset, id_)
        (evidence.get_storage().root / row.storage_key).write_bytes(b"changed")
        with pytest.raises(evidence.IntegrityError):
            evidence.read_bytes(db, id_)
        row.expires_at = m.now() - timedelta(days=1)
    assert evidence.purge_expired() >= 1
    with tenant_session(o.org_id) as db:
        assert db.get(m.EvidenceAsset, id_) is None


# ---------------------------------------------------------------- runs
def test_create_run_is_idempotent_and_tenant_scoped(client, make_org):
    o, stranger = make_org(), make_org()
    url, body = f"{API}/projects/{o.project_id}/test-runs", {"environment_id": o.environment_id}
    a = client.post(url, headers=o.headers | {"Idempotency-Key": "one"}, json=body)
    b = client.post(url, headers=o.headers | {"Idempotency-Key": "one"}, json=body)
    assert a.status_code == 201 and a.json()["id"] == b.json()["id"] and a.json()["trigger"] == "api"
    assert client.post(url, headers=stranger.headers, json=body).status_code == 404
    for path in ("", "/results", "/events", "/evidence", "/report"):
        assert client.get(f"{API}/test-runs/{a.json()['id']}{path}", headers=stranger.headers).status_code == 404
    assert client.post(f"{API}/test-runs/{a.json()['id']}/cancel", headers=stranger.headers).status_code == 404


def test_viewer_cannot_start_a_run(client, make_org):
    o = make_org("viewer")
    r = client.post(f"{API}/projects/{o.project_id}/test-runs", headers=o.headers, json={"environment_id": o.environment_id})
    assert r.status_code == 403


def test_production_runs_wait_for_a_person(client, make_org):
    o = make_org()
    with tenant_session(o.org_id) as db:
        db.get(m.Environment, o.environment_id).is_production = True
    run = client.post(f"{API}/projects/{o.project_id}/test-runs", headers=o.headers,
                      json={"environment_id": o.environment_id}).json()
    assert run["needs_approval"] is True
    from omniqa.workflows.activities import begin_run

    assert begin_run(o.org_id, run["id"]) is None
    # An API key cannot stand in for a person.
    assert client.post(f"{API}/test-runs/{run['id']}/approve", headers=o.headers).status_code == 403
    with tenant_session(o.org_id) as db:
        runs.approve(db, db.get(m.TestRun, run["id"]), o.user_id)
    assert begin_run(o.org_id, run["id"])["kind"] == "full"


def test_pause_stops_leasing_and_cancel_reaches_the_worker(client, make_org):
    o = make_org()
    run_id, first, _ = make_job(o)
    make_job(o, run_id=run_id, key="second")
    leased = lease(client).json()
    with tenant_session(o.org_id) as db:
        db.get(m.TestRun, run_id).started_at = m.now()
    beat = f"/internal/v1/jobs/{first}/heartbeat"
    assert client.post(f"{API}/test-runs/{run_id}/pause", headers=o.headers).json()["status"] == "paused"
    assert client.post(beat, headers=bearer(leased)).json()["pause"] is True
    assert lease(client).status_code == 204
    client.post(f"{API}/test-runs/{run_id}/resume", headers=o.headers)
    assert client.post(beat, headers=bearer(leased)).json()["pause"] is False
    assert client.post(f"{API}/test-runs/{run_id}/cancel", headers=o.headers).status_code == 200
    assert client.post(beat, headers=bearer(leased)).json()["cancel"] is True
    assert lease(client).status_code == 204
    assert upload(client, leased).status_code == 200  # partial evidence is kept
    assert complete(client, leased, result(leased)).json()["status"] == "cancelled"
    rows = client.get(f"{API}/test-runs/{run_id}/results", headers=o.headers).json()["items"]
    assert {r["status"] for r in rows} == {"cancelled"}


def test_events_resume_after_the_last_id_and_end_with_the_run(client, make_org):
    o = make_org()
    run_id, _, _ = make_job(o)
    leased = lease(client).json()
    now = datetime.now(UTC).isoformat()
    client.post(f"/internal/v1/jobs/{leased['job']['job_id']}/events", headers=bearer(leased),
                json=[{"type": "step.planned", "message": "one", "at": now}, {"type": "step.observed", "message": "two", "at": now}])
    url = f"{API}/test-runs/{run_id}/events"
    items = client.get(url, headers=o.headers).json()["items"]
    assert [e["message"] for e in items[-2:]] == ["one", "two"]
    client.post(f"{API}/test-runs/{run_id}/cancel", headers=o.headers)  # never started, so it ends at once
    text = client.get(url, headers=o.headers | {"Accept": "text/event-stream", "Last-Event-ID": str(items[-2]["id"])}).text
    assert '"one"' not in text and '"two"' in text and text.rstrip().endswith('data: {"status": "cancelled"}')


# ---------------------------------------------------------------- reports, gate and webhook
def test_report_formats_and_gate(client, make_org):
    from omniqa.workflows.activities import finalize_run

    o = make_org()
    run_id, _, ex_id = make_job(o)
    leased = lease(client).json()
    complete(client, leased, result(leased, status="failed"))
    with tenant_session(o.org_id) as db:
        db.get(m.Scenario, db.get(m.ScenarioExecution, ex_id).scenario_id).risk = "critical"
    assert finalize_run(o.org_id, run_id, "finished", []) == "completed"
    assert finalize_run(o.org_id, run_id, "failed", ["again"]) == "completed"  # a retry changes nothing
    run = client.get(f"{API}/test-runs/{run_id}", headers=o.headers).json()
    assert run["summary"]["executions"]["failed"] == 1 and run["gate"]["passed"] is False
    assert set(run["summary"]["coverage"]) == {"features", "scenarios", "execution", "source"}
    for f in ("json", "html", "csv", "junit", "sarif"):
        assert client.get(f"{API}/test-runs/{run_id}/report?format={f}", headers=o.headers).status_code == 200
    assert len(client.get(f"{API}/projects/{o.project_id}/reports", headers=o.headers).json()["items"]) == 1
    assert len(client.get(f"{API}/projects/{o.project_id}/trends", headers=o.headers).json()) == 1


def test_a_run_with_unevaluated_scenarios_is_partial(make_org):
    from omniqa.workflows.activities import finalize_run

    o = make_org()
    run_id, _, _ = make_job(o)
    assert finalize_run(o.org_id, run_id, "finished", []) == "partial"


def test_schedule_is_not_saved_when_temporal_is_down(client, make_org, monkeypatch):
    def offline(*_a, **_k):
        raise Unavailable("offline")

    monkeypatch.setattr("omniqa.modules.schedules.service.call", offline)
    o = make_org()
    url = f"{API}/projects/{o.project_id}/schedules"
    body = {"name": "nightly", "environment_id": o.environment_id, "cron": "0 2 * * *"}
    assert client.post(url, headers=o.headers, json=body).status_code == 503
    assert client.get(url, headers=o.headers).json()["items"] == []
    monkeypatch.setattr("omniqa.modules.schedules.service.call", lambda *_a, **_k: None)
    assert client.post(url, headers=o.headers, json=body).status_code == 201


def test_webhook_checks_the_signature_and_starts_one_run(client, make_org, monkeypatch):
    import hmac

    from pydantic import SecretStr

    monkeypatch.setattr(get_settings(), "github_webhook_secret", SecretStr("hook-secret"))
    monkeypatch.setattr("omniqa.modules.ci.service.publish_to_github", lambda *_: True)
    o = make_org()
    with tenant_session(o.org_id) as db:
        i = m.Integration(organization_id=o.org_id, kind="github", state="connected", external_id=o.org_id)
        db.add(i)
        db.flush()
        db.add(m.Repository(organization_id=o.org_id, project_id=o.project_id, integration_id=i.id, provider="github",
                            full_name="acme/shop", default_branch="main", state="ready"))
    payload = {"ref": "refs/heads/main", "after": "a" * 40, "repository": {"full_name": "acme/shop"}, "commits": [],
               "installation": {"id": o.org_id}}
    body = json.dumps(payload).encode()

    def send(signature):
        return client.post(f"{API}/ci/github/webhook", content=body,
                           headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": signature})

    good = "sha256=" + hmac.new(b"hook-secret", body, hashlib.sha256).hexdigest()
    assert send("sha256=" + "0" * 64).status_code == 401
    first, again = send(good).json()["run_ids"], send(good).json()["run_ids"]
    assert len(first) == 1 and first == again
