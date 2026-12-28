import sys
from pathlib import Path

import pytest
from omniqa.core.errors import Unavailable
from omniqa.core.storage import get_storage
from omniqa.core.tenancy import system_session, tenant_session
from omniqa.db import models as m
from omniqa.modules.evidence import service as evidence
from omniqa.modules.scenarios import service as scenarios
from omniqa.modules.test_runs import service as runs
from omniqa.workflows import activities
from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import MobileScenarioInput
from omniqa_contracts.scenario import ScenarioSpec
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent.parent / "unit"))
from mobile_builds import apk, ios_app  # noqa: E402

API, APP = "/api/v1", "dev.omniqa.sample"


@pytest.fixture(autouse=True)
def no_temporal(database, monkeypatch):
    def offline(*_a, **_k):
        raise Unavailable("offline")

    monkeypatch.setattr("omniqa.workflows.client.call", offline)


def make_app(client, o, kind="android"):
    r = client.post(f"{API}/projects/{o.project_id}/applications", headers=o.headers, json={"name": "Phone", "kind": kind})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def upload(client, o, app_id, data, name="app.apk"):
    return client.post(f"{API}/projects/{o.project_id}/mobile/builds", headers=o.headers, data={"application_id": app_id},
                       files={"file": (name, data, "application/octet-stream")})


def make_env(client, o, app_id, *, agent=True, operations=(Operation.MOBILE_EXECUTE_SCENARIO, Operation.MOBILE_DISCOVER)):
    agent_id = None
    if agent:
        with system_session() as db:
            row = m.WorkerAgent(organization_id=o.org_id, name="Mac mini", token_hash=m.new_id("h"),
                                operations=[str(x) for x in operations])
            db.add(row)
            db.flush()
            agent_id = row.id
    r = client.post(f"{API}/projects/{o.project_id}/environments", headers=o.headers, json={
        "name": "phone", "application_id": app_id, "allowed_apps": [APP], "agent_id": agent_id})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def start(o, env_id, adapter="android", **kw):
    """(run id, scenario version id)"""
    with tenant_session(o.org_id) as db:
        run = runs.create_run(db, organization_id=o.org_id, project_id=o.project_id, environment_id=env_id, **kw)
        s = scenarios.create(db, organization_id=o.org_id, project_id=o.project_id, origin="manual", author="u",
                             spec=ScenarioSpec.model_validate({
                                 "key": f"launch.{run.id}", "title": "Launch", "category": "functional", "adapter": adapter, "steps": [
                                     {"title": "Start", "do": {"action": "launch_app", "app": APP},
                                      "assertions": [{"kind": "app_running"}]}]}))
        return run.id, scenarios.current(db, s).id


def execution(o, run_id):
    with tenant_session(o.org_id) as db:
        ex = db.scalars(select(m.ScenarioExecution).where(m.ScenarioExecution.run_id == run_id)).one()
        return ex.status, (ex.result or {}).get("summary", "")


def test_builds_are_uploaded_listed_and_deleted(client, make_org):
    o = make_org()
    app = make_app(client, o)
    r = upload(client, o, app, apk(), "../../evil.apk")
    assert r.status_code == 201, r.text
    build = r.json()
    assert (build["app_id"], build["version_name"], build["version_code"]) == (APP, "1.2", "7")
    again = upload(client, o, app, apk())
    assert again.status_code == 200 and again.json()["id"] == build["id"]
    assert [b["id"] for b in client.get(f"{API}/projects/{o.project_id}/mobile/builds", headers=o.headers).json()["items"]] == [build["id"]]

    with tenant_session(o.org_id) as db:
        key = db.get(m.EvidenceAsset, build["evidence_id"]).storage_key
    assert client.delete(f"{API}/mobile/builds/{build['id']}", headers=o.headers).status_code == 204
    assert client.get(f"{API}/mobile/builds/{build['id']}", headers=o.headers).status_code == 404
    with pytest.raises(Exception, match="not found"):
        get_storage().get(key)


@pytest.mark.parametrize(("kind", "data"), [("android", b"MZ"), ("android", ios_app()), ("ios", apk()), ("web", apk())])
def test_unsuitable_files_are_refused(client, make_org, kind, data):
    o = make_org()
    r = upload(client, o, make_app(client, o, kind), data)
    assert r.status_code == 422 and r.json()["error"]["message"]


def test_other_organizations_and_roles_get_nothing(client, make_org):
    o, stranger, viewer = make_org(), make_org(), make_org("viewer")
    app = make_app(client, o)
    build = upload(client, o, app, apk()).json()["id"]
    env = make_env(client, o, app)
    assert client.get(f"{API}/mobile/builds/{build}", headers=stranger.headers).status_code == 404
    assert client.delete(f"{API}/mobile/builds/{build}", headers=stranger.headers).status_code == 404
    assert client.get(f"{API}/environments/{env}/mobile", headers=stranger.headers).status_code == 404
    assert upload(client, stranger, app, apk()).status_code == 404
    assert client.post(f"{API}/projects/{viewer.project_id}/mobile/builds", headers=viewer.headers,
                       data={"application_id": app}, files={"file": ("a", apk())}).status_code == 403


def test_settings_choose_a_build_and_explain_what_is_missing(client, make_org):
    o = make_org()
    app = make_app(client, o)
    url = f"{API}/environments/{make_env(client, o, app)}/mobile"
    assert "no build" in client.get(url, headers=o.headers).json()["problem"]
    build = upload(client, o, app, apk()).json()["id"]
    ready = client.get(url, headers=o.headers).json()
    assert (ready["problem"], ready["app_id"], ready["version"]) == (None, APP, "1.2")
    r = client.put(url, headers=o.headers, json={"build_id": build, "device": "emulator-5554"})
    assert r.status_code == 200 and r.json()["device"] == "emulator-5554"
    assert client.delete(f"{API}/mobile/builds/{build}", headers=o.headers).status_code == 409
    assert client.put(url, headers=o.headers, json={"installed_app_id": "com.other.app"}).status_code == 422
    assert client.put(url, headers=o.headers, json={"device": "x; rm -rf /"}).status_code == 422
    web = client.get(f"{API}/environments/{o.environment_id}/mobile", headers=o.headers)
    assert web.status_code == 422


def test_a_scenario_becomes_a_job_for_the_agent(client, make_org):
    o = make_org()
    app = make_app(client, o)
    build = upload(client, o, app, apk()).json()
    run_id, version = start(o, make_env(client, o, app))
    out = activities.enqueue_scenarios(o.org_id, run_id, [version], "test")
    upload(client, o, app, apk(code=8))  # a newer build does not change a run that has started
    out["job_ids"] += activities.enqueue_scenarios(o.org_id, run_id, [version], "reproduce")["job_ids"]
    with tenant_session(o.org_id) as db:
        jobs = [db.get(m.TestJob, j) for j in out["job_ids"]]
        assert len(jobs) == 2 and {j.operation for j in jobs} == {"mobile.execute_scenario"} and all(j.agent_id for j in jobs)
        given = [MobileScenarioInput.model_validate(j.payload["input"]) for j in jobs]
        assert {(g.app_id, g.build_evidence_id) for g in given} == {(APP, build["evidence_id"])}
        assert jobs[0].payload["policy"]["budget"]["timeout_seconds"] >= 1200
        discover = db.get(m.TestJob, activities.enqueue_phase(o.org_id, run_id, "discovering"))
        assert discover.operation == "mobile.discover"


@pytest.mark.parametrize(("agent", "operations", "build", "words"), [
    (False, (), True, "local agent"), (True, (), True, "--mobile"),
    (True, (Operation.MOBILE_EXECUTE_SCENARIO,), False, "no build"),
])
def test_a_scenario_that_cannot_run_is_blocked_with_a_reason(client, make_org, agent, operations, build, words):
    o = make_org()
    app = make_app(client, o)
    if build:
        assert upload(client, o, app, apk()).status_code == 201
    run_id, version = start(o, make_env(client, o, app, agent=agent, operations=operations))
    assert activities.enqueue_scenarios(o.org_id, run_id, [version], "test")["job_ids"] == []
    status, summary = execution(o, run_id)
    assert status == "blocked" and words in summary


def test_mobile_scenarios_stay_out_of_web_runs(client, make_org):
    o = make_org()
    run_id, version = start(o, o.environment_id)
    with tenant_session(o.org_id) as db:
        assert scenarios.select_for_run(db, run_id) == []
        assert db.get(m.TestRun, run_id).summary["selection"]["skipped"] == {"other_environment": 1}
    activities.enqueue_scenarios(o.org_id, run_id, [version], "test")
    assert "Android environment" in execution(o, run_id)[1]


def test_a_build_outlives_the_retention_time(client, make_org):
    o = make_org()
    build = upload(client, o, make_app(client, o), apk()).json()
    with system_session() as db:
        db.get(m.EvidenceAsset, build["evidence_id"]).expires_at = m.now().replace(year=2020)
    evidence.purge_expired()
    with tenant_session(o.org_id) as db:
        assert evidence.read_bytes(db, build["evidence_id"])
