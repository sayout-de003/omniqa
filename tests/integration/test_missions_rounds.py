"""Missions on the database: rounds, stop rules, outcomes, memory and the API. No worker and no Temporal: results are written here."""

import pytest
from omniqa.core.errors import Unavailable
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.defect_intelligence import service as defects
from omniqa.modules.missions import service as missions
from omniqa.modules.scenarios.service import select_for_run
from omniqa.workflows import activities
from omniqa_contracts.scenario import ScenarioSpec
from sqlalchemy import select
from test_intelligence_pipeline import discover

API = "/api/v1"


@pytest.fixture(autouse=True)
def offline(database, monkeypatch):
    def call(*_a, **_k):
        raise Unavailable("offline")

    monkeypatch.setattr("omniqa.workflows.client.call", call)


@pytest.fixture
def org(make_org):
    return make_org()


def start(client, o, status=201, headers=None, **body):
    config = {"use_llm": False} | body.pop("config", {})
    r = client.post(f"{API}/projects/{o.project_id}/missions", headers=o.headers | (headers or {}), json={
        "environment_id": o.environment_id, "objective": "Try to break the gadgets", "config": config} | body)
    assert r.status_code == status, r.text
    return r.json()


def explored(client, o, **body):
    """A mission whose run has begun and knows the application."""
    mission = start(client, o, **body)
    with tenant_session(o.org_id) as db:
        db.get(m.TestRun, mission["run_id"]).started_at = m.now()
        discover(db, o, mission["run_id"])
    assert activities.mission_needs_discovery(o.org_id, mission["run_id"]) is False
    return mission


def results(o, run_id, versions, status, purpose="test"):
    """`status`: one for all, or one per version."""
    activities.enqueue_scenarios(o.org_id, run_id, versions, purpose)
    each = dict(zip(versions, status, strict=True)) if isinstance(status, list) else dict.fromkeys(versions, status)
    with tenant_session(o.org_id) as db:
        for e in db.scalars(select(m.ScenarioExecution).where(
                m.ScenarioExecution.run_id == run_id, m.ScenarioExecution.purpose == purpose, m.ScenarioExecution.scenario_version_id.in_(versions))):
            assert e.job_id, e.result
            e.status = each[e.scenario_version_id]
            e.failure_classification = "application_failure" if e.status == "failed" else "test_defect" if e.status == "blocked" else None
            checks = [] if e.status == "blocked" else [{"step_index": 1, "passed": e.status == "passed", "assertion": {
                "kind": "http_status", "oracle": "universal", "severity_if_failed": "high", "number": 400, "op": "lt"}}]
            e.result = {"status": e.status, "failure_classification": e.failure_classification, "summary": f"It {e.status}.", "assertions": checks,
                        "steps": [{"index": 1, "title": "Open", "status": e.status, "url": "https://shop.example.com/gadgets"}]}


def next_round(o, run_id, n):
    return activities.next_round(o.org_id, run_id, n)


def detail(client, o, mission):
    r = client.get(f"{API}/missions/{mission['id']}", headers=o.headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_rounds_choose_new_ideas_until_the_limit_and_can_be_repeated(client, org):
    mission = explored(client, org, max_rounds=2, max_scenarios=6)
    run_id = mission["run_id"]
    first = next_round(org, run_id, 1)
    assert len(first) == 3 and next_round(org, run_id, 1) == first
    results(org, run_id, first, "passed")
    activities.finish_round(org.org_id, run_id, 1)
    second = next_round(org, run_id, 2)
    assert len(second) == 3 and not set(first) & set(second)
    assert next_round(org, run_id, 3) == []
    d = detail(client, org, mission)
    assert "2 rounds" in d["stop_reason"] and len(d["hypotheses"]) == 6
    assert d["scope"]["features"] and not d["scope"]["fallback"]
    assert all(h["basis"] and h["technique"] and h["priority"] > 0 for h in d["hypotheses"])
    assert {h["outcome"] for h in d["hypotheses"] if h["round"] == 1} == {"held"}
    assert d["coverage"]["pages"]["tried"] >= 1 and "/login" in d["coverage"]["pages"]["not_tried"]


def test_only_a_repeated_failure_refutes_an_idea(client, org):
    mission = explored(client, org, max_rounds=2, max_scenarios=8)
    run_id = mission["run_id"]
    versions = next_round(org, run_id, 1)
    results(org, run_id, versions, ["failed", "failed", "blocked", "passed"])
    activities.finish_round(org.org_id, run_id, 1)
    before = {h["scenario_id"]: h for h in detail(client, org, mission)["hypotheses"]}
    assert sorted(h["outcome"] for h in before.values()) == ["blocked", "held", "open", "open"]

    results(org, run_id, versions[:2], ["failed", "passed"], purpose="reproduce")
    with tenant_session(org.org_id) as db:
        defects.investigate(db, run_id)
        scenario = [db.get(m.ScenarioVersion, v).scenario_id for v in versions]
    activities.finish_rounds(org.org_id, run_id, 1)
    after = {h["scenario_id"]: h for h in detail(client, org, mission)["hypotheses"]}
    assert after[scenario[0]]["outcome"] == "refuted" and after[scenario[0]]["finding_id"]
    assert after[scenario[1]]["outcome"] == "open" and "not confirmed" in after[scenario[1]]["explanation"]
    with tenant_session(org.org_id) as db:
        memory = db.scalars(select(m.ExplorationMemory).where(m.ExplorationMemory.project_id == org.project_id)).all()
        assert {x.times for x in memory} == {1}  # though the round was evaluated twice
        assert {"refuted", "unstable"} <= {x.last_outcome for x in memory}


def test_a_suspicious_result_is_looked_at_from_other_sides(client, org):
    mission = explored(client, org, max_rounds=2, max_scenarios=30, strategies=["unusual_path"])
    run_id = mission["run_id"]
    results(org, run_id, next_round(org, run_id, 1), "failed")
    activities.finish_round(org.org_id, run_id, 1)
    assert next_round(org, run_id, 2)
    assert any(h["technique"].startswith("vary_") for h in detail(client, org, mission)["hypotheses"])


def test_two_blocked_rounds_end_the_mission(client, org):
    mission = explored(client, org, max_rounds=6, max_scenarios=12)
    run_id = mission["run_id"]
    for n in (1, 2):
        results(org, run_id, next_round(org, run_id, n), "blocked")
        activities.finish_round(org.org_id, run_id, n)
    assert next_round(org, run_id, 3) == []
    reason = detail(client, org, mission)["stop_reason"]
    assert "no scenario could be evaluated" in reason and "It blocked." in reason


def test_a_person_stops_a_mission_and_nothing_new_starts(client, org):
    mission = explored(client, org)
    run_id = mission["run_id"]
    versions = next_round(org, run_id, 1)
    assert client.post(f"{API}/missions/{mission['id']}/stop", headers=org.headers).json()["status"] == "stopped"
    out = activities.enqueue_scenarios(org.org_id, run_id, versions, "test")
    assert out["job_ids"] == [] and "stopped" in out["stopped"]
    assert next_round(org, run_id, 2) == []
    activities.finalize_run(org.org_id, run_id, "finished", [out["stopped"]])
    d = detail(client, org, mission)
    assert d["stop_reason"] == "Stopped by a person." and {h["outcome"] for h in d["hypotheses"]} == {"not_run"}
    assert client.post(f"{API}/missions/{mission['id']}/stop", headers=org.headers).status_code == 409


def test_a_mission_that_never_began_is_cancelled(client, org):
    mission = start(client, org)
    stopped = client.post(f"{API}/missions/{mission['id']}/stop", headers=org.headers).json()
    assert (stopped["status"], stopped["run_status"]) == ("stopped", "cancelled")
    r = client.post(f"{API}/missions/{mission['id']}/hypotheses", headers=org.headers, json={"text": "Save it twice"})
    assert r.status_code == 409


def test_in_guided_mode_the_ideas_of_people_go_first(client, org):
    mission = explored(client, org, mode="guided", max_rounds=1, max_scenarios=1)
    url = f"{API}/missions/{mission['id']}/hypotheses"
    mine = client.post(url, headers=org.headers, json={"text": "Reload halfway while making a gadget"}).json()
    other = client.post(url, headers=org.headers, json={"text": "Juggle zebras"}).json()
    assert mine["round"] == 0 and mine["outcome"] == "open"
    assert len(next_round(org, mission["run_id"], 1)) == 1
    found = {h["id"]: h for h in detail(client, org, mission)["hypotheses"]}
    assert len(found) == 2 and found[mine["id"]]["scenario_id"] and found[mine["id"]]["round"] == 1
    assert found[mine["id"]]["text"] == "Reload halfway while making a gadget"
    assert found[other["id"]]["outcome"] == "not_run" and "No known page" in found[other["id"]]["basis"]


def test_without_a_known_application_the_mission_says_so(client, org):
    mission = start(client, org)
    assert activities.mission_needs_discovery(org.org_id, mission["run_id"]) is True
    assert next_round(org, mission["run_id"], 1) == []
    assert "Nothing is known" in detail(client, org, mission)["stop_reason"]


def test_observe_mode_changes_no_data(client, org):
    with tenant_session(org.org_id) as db:
        db.get(m.Project, org.project_id).autonomy = "observe"
    mission = explored(client, org, objective="Look around")
    versions = next_round(org, mission["run_id"], 1)
    with tenant_session(org.org_id) as db:
        assert not any(ScenarioSpec.model_validate(db.get(m.ScenarioVersion, v).spec).mutates_state for v in versions)


def test_production_waits_for_approval(client, org):
    with tenant_session(org.org_id) as db:
        db.get(m.Environment, org.environment_id).is_production = True
    mission = start(client, org)
    assert mission["needs_approval"] and mission["run_status"] == "queued" and mission["approval_reasons"]


def test_ideas_of_missions_stay_out_of_ordinary_runs(client, org):
    mission = explored(client, org)
    assert next_round(org, mission["run_id"], 1)
    with tenant_session(org.org_id) as db:
        ideas = missions.unproven(db, org.project_id)
        run = m.TestRun(organization_id=org.org_id, project_id=org.project_id, environment_id=org.environment_id, config={})
        db.add(run)
        db.flush()
        chosen = {db.get(m.ScenarioVersion, v).scenario_id for v in select_for_run(db, run.id)}
        assert ideas and not ideas & chosen and run.summary["selection"]["skipped"]["idea_of_a_mission"] == len(ideas)


def test_creation_is_checked_and_can_be_repeated(client, org):
    key = {"Idempotency-Key": "k1"}
    assert start(client, org, headers=key)["id"] == start(client, org, headers=key)["id"]
    start(client, org, 422, objective=" ")
    start(client, org, 422, preset="break_workflow")  # needs a feature
    start(client, org, 404, feature_ids=["feat_missing"])
    presets = client.get(f"{API}/mission-objectives", headers=org.headers).json()
    assert len(presets) >= 5 and "words" not in presets[0]
    assert start(client, org, objective="", preset="duplicates")["objective"]
    listed = client.get(f"{API}/projects/{org.project_id}/missions", headers=org.headers).json()["items"]
    assert len(listed) == 2


def test_a_warning_of_a_person_raises_the_priority(client, org):
    mission = explored(client, org)
    with tenant_session(org.org_id) as db:
        feature = db.scalar(select(m.Feature).where(m.Feature.project_id == org.project_id, m.Feature.key == "area.gadget")).id
    r = client.post(f"{API}/missions/{mission['id']}/annotations", headers=org.headers, json={
        "kind": "risk", "text": "This broke last month", "feature_id": feature})
    assert r.status_code == 201
    next_round(org, mission["run_id"], 1)
    d = detail(client, org, mission)
    assert d["annotations"][0]["text"] == "This broke last month"
    assert any("This broke last month" in h["basis"] for h in d["hypotheses"])
