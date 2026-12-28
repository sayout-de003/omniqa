"""Test data, replay preparation, suggested tests, maintenance and ownership against the database."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from omniqa_contracts.protocol import RepairVerifyResult

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "unit"))
from omniqa.adapters.llm.base import LLMReply  # noqa: E402
from omniqa.agents import runner  # noqa: E402
from omniqa.core.tenancy import tenant_session  # noqa: E402
from omniqa.db import models as m  # noqa: E402
from omniqa.modules.regression import maintenance  # noqa: E402
from omniqa.modules.repair import service as repair  # noqa: E402
from omniqa.modules.scenarios import service as scenarios  # noqa: E402
from omniqa.modules.test_data.service import bind  # noqa: E402
from omniqa_contracts.scenario import ScenarioSpec  # noqa: E402
from test_intelligence_pipeline import MANUAL, PATCH, analyze, by_key, discover, execute, new_run  # noqa: E402

API = "/api/v1"
START = {"start_command": ["python", "app.py"], "port": 8000, "environment": {"SECRET_KEY": "sandbox-only"}, "setup_commands": [["python", "seed.py"]]}


@pytest.fixture
def org(make_org):
    return make_org()


@pytest.fixture
def call(client, org):
    def send(method, path, body=None, status=200):
        r = client.request(method, API + path, json=body, headers=org.headers)
        assert r.status_code == status, r.text
        return r.json() if r.content else None

    return send


def dataset(call, org, status=201, **kw):
    return call("post", f"/projects/{org.project_id}/test-data", {"kind": "dataset", "name": "orders", "content": {"rows": [{"id": 7, "name": "Lamp"}, {"id": 8, "name": "Sofa"}]}} | kw, status)


def scenario(call, org, *steps, **kw):
    spec = MANUAL | {"steps": list(steps) or MANUAL["steps"]} | kw
    return call("post", f"/projects/{org.project_id}/scenarios", {"spec": spec}, 201)["id"]


# ---------------------------------------------------------------- test data
def test_test_data_keeps_every_version(org, call):
    d = dataset(call, org)
    assert d["rows"][1] == {"id": 8, "name": "Sofa"} and d["used_by"] == []
    dataset(call, org, 409)
    url = f"/test-data/{d['id']}"
    two = call("post", url + "/versions", {"content": {"rows": [{"id": 9}]}, "expected_version": 1}, 201)
    assert (two["current_version"], two["rows"]) == (2, [{"id": 9}])
    call("post", url + "/versions", {"content": {"rows": [{"id": 9}]}, "expected_version": 1}, 409)
    assert [(v["version"], v["content"]["rows"][0]["id"]) for v in call("get", url + "/versions")] == [(2, 9), (1, 7)]
    assert dataset(call, org, 422, name="cards", content={"rows": [{"n": "4539148803436467"}]})["error"]["code"] == "looks_real"
    call("delete", url, status=204)
    call("get", url, status=404)
    preview = {"kind": "template", "content": {"fields": {"mail": {"generate": {"kind": "email"}}}, "count": 2}, "seed": 3}
    assert len(call("post", f"/projects/{org.project_id}/test-data/preview", preview)["rows"]) == 2


def test_a_scenario_gets_only_the_values_it_uses(org, call):
    d = dataset(call, org)
    dataset(call, org, kind="persona", name="buyer", role="member", content={"fields": {"email": "ada@example.com", "city": "Riverton"}})
    s = scenario(call, org, {"title": "Open", "do": {"action": "navigate", "url": "/orders/{{data.orders.2.id}}?m={{data.persona.email}}"}}, user_role="member")
    assert [u["id"] for u in call("get", f"/test-data/{d['id']}")["used_by"]] == [s]
    call("delete", f"/test-data/{d['id']}", status=409)
    with tenant_session(org.org_id) as db:
        spec = ScenarioSpec.model_validate(scenarios.current(db, db.get(m.Scenario, s)).spec)
        bound, missing = bind(db, org.project_id, spec)
        assert missing is None and bound.test_data == {"orders.2.id": "8", "persona.email": "ada@example.com"}
        assert "price" in bind(db, org.project_id, spec.model_copy(update={"title": "{{data.orders.price}}"}))[1]
        assert "admin" in bind(db, org.project_id, spec.model_copy(update={"user_role": "admin"}))[1]


def test_setup_steps_return_an_approved_scenario_to_draft(org, call):
    step = {"title": "Create an order", "do": {"action": "http_request", "method": "POST", "url": "/api/orders", "json_body": {"name": "Lamp"}}}
    d = dataset(call, org, kind="setup", name="order", content={"steps": [step]})
    s = scenario(call, org)
    call("post", f"/scenarios/{s}/approve", {})
    done = call("post", f"/scenarios/{s}/test-data-steps", {"dataset_id": d["id"], "expected_version": 1})
    assert (done["version"], done["state"], done["replaced"]) == (2, "draft", False)
    call("post", f"/scenarios/{s}/test-data-steps", {"dataset_id": d["id"]}, 409)
    call("post", f"/test-data/{d['id']}/versions", {"content": {"steps": [step | {"title": "Create a lamp"}]}}, 201)
    assert call("post", f"/scenarios/{s}/test-data-steps", {"dataset_id": d["id"]})["replaced"]
    with tenant_session(org.org_id) as db:
        spec = scenarios.current(db, db.get(m.Scenario, s)).spec
        assert [x["title"] for x in spec["steps"]] == ["Create a lamp", "Open"] and spec["mutates_state"]


def test_an_environment_is_reset_only_after_approval_and_never_in_production(org, call):
    env = f"/environments/{org.environment_id}"
    assert call("get", env + "/reset-hook") is None
    call("put", env + "/reset-hook", {"url": "https://elsewhere.example.org/reset"}, 422)
    call("put", env + "/reset-hook", {"url": "/reset", "body": {"key": "sk_live_" + "a" * 12}}, 422)
    call("put", env + "/reset-hook", {"url": "/reset", "body": {"dataset": "small"}})
    assert call("post", env + "/reset", status=409)["error"]["code"] == "not_approved"
    assert call("post", env + "/reset-hook/approve")["approved_at"]
    sent = call("post", env + "/reset", status=202)
    assert sent["last_status"] == "running"
    assert call("post", env + "/reset", status=409)["error"]["code"] == "reset_active"
    with tenant_session(org.org_id) as db:
        job = db.get(m.TestJob, sent["last_job_id"])
        step = job.payload["input"]["scenario"]["steps"][0]
        assert job.operation == "api.execute_scenario" and step["do"]["url"] == "/reset" and step["do"]["json_body"] == {"dataset": "small"}
        job.status, job.result = "completed", {"output": {"status": "failed", "summary": "status 500"}}
    assert call("get", env + "/reset-hook")["last_status"] == "failed"
    with tenant_session(org.org_id) as db:
        run = m.TestRun(organization_id=org.org_id, project_id=org.project_id, environment_id=org.environment_id, status="running", config={})
        db.add(run)
        db.flush()
        run_id = run.id
    assert call("post", env + "/reset", status=409)["error"]["code"] == "run_active"
    with tenant_session(org.org_id) as db:
        db.get(m.TestRun, run_id).status = "completed"
    assert call("put", env + "/reset-hook", {"url": "/reset2"})["approved_at"] is None  # a change needs a new approval
    call("post", env + "/reset-hook/approve")
    with tenant_session(org.org_id) as db:
        db.get(m.Environment, org.environment_id).is_production = True
    for method, path, body in (("post", "/reset", None), ("post", "/reset-hook/approve", None), ("put", "/reset-hook", {"url": "/reset"})):
        assert call(method, env + path, body, 403)["error"]["code"] == "production"


# ---------------------------------------------------------------- repair
@pytest.fixture
def broken(org, call):
    """A finding from a failed scenario, and its repository."""
    s = scenario(call, org, {"title": "Open", "do": {"action": "navigate", "url": "https://shop.example.com/gadgets"}},
                 {"title": "Look", "do": {"action": "reload"}, "assertions": [{"kind": "text_visible", "value": "Lamp"}]})
    with tenant_session(org.org_id) as db:
        repo = analyze(db, org)
        run_id = new_run(db, org)
        execute(db, org, run_id, db.get(m.Scenario, s), "failed")
        f = m.Finding(organization_id=org.org_id, project_id=org.project_id, key="f1", evidence_level="deterministic", title="Lamp is missing", classification="confirmed_bug",
                      severity="high", confidence="high", scenario_id=s, environment_id=org.environment_id, last_run_id=run_id)
        db.add(f)
        db.flush()
        return SimpleNamespace(finding=f.id, repo=repo, scenario=s)


def verify(org, call, broken, **result):
    p = call("post", f"/findings/{broken.finding}/repair-proposals", {"patch": PATCH}, 201)["id"]
    v = call("post", f"/repair-proposals/{p}/verify", status=202)["verifications"][0]
    with tenant_session(org.org_id) as db:
        sent = db.get(m.TestJob, v["job_id"]).payload["input"]
        repair.on_verify_finished(db, p, RepairVerifyResult(patch_applied=True, sandbox="docker", patched={"passed": 4, "exit_code": 0}, **result))
        body = repair._pr_body(db, db.get(m.RepairProposal, p), db.get(m.Finding, broken.finding))
    return call("get", f"/repair-proposals/{p}"), sent, body


def ran(status):
    return {"status": status, "assertions": [{"step_index": 1, "passed": status == "passed", "assertion": {"kind": "text_visible"}}]}


def test_without_a_start_configuration_the_missing_replay_is_said(org, call, broken):
    p, sent, body = verify(org, call, broken)
    assert sent["replay"] is None and p["status"] == "verified" and p["confidence"] == "medium"
    result = p["verifications"][0]["result"]
    assert result["original_failure"] == "not_repeated" and "No start configuration" in result["reason"]
    assert "No start configuration" in body and "not shown that this change fixes" in body


def test_the_original_scenario_is_repeated_with_the_start_configuration(org, call, broken):
    url = f"/repositories/{broken.repo}/start-configuration"
    assert call("get", url) is None
    call("put", url, START | {"environment": {"API_TOKEN": "a8f2kq"}}, 422)
    call("put", url, START | {"start_command": []}, 422)
    assert call("put", url, START)["port"] == 8000 == call("get", url)["port"]
    p, sent, body = verify(org, call, broken, replay_before=ran("failed"), replay=ran("passed"))
    target = sent["replay"]
    assert target["start_command"] == ["python", "app.py"] and target["environment"] == START["environment"]
    assert target["scenario"]["steps"][0]["do"]["url"] == "/gadgets"  # the deployed address is not used
    assert p["verifications"][0]["result"]["original_failure"] == "fixed" and p["confidence"] == "high"
    assert "is gone with it" in body and "not been run against a deployment" in body
    p, _, _ = verify(org, call, broken, replay_before=ran("failed"), replay=ran("failed"))
    assert p["status"] == "verification_failed"
    call("delete", url, status=204)
    call("delete", url, status=404)


def test_a_scenario_that_signs_in_needs_accounts_that_a_person_chose(org, call, broken):
    with tenant_session(org.org_id) as db:
        s = db.get(m.Scenario, broken.scenario)
        spec = ScenarioSpec.model_validate(scenarios.current(db, s).spec).model_copy(update={"user_role": "member"})
        execute_version = scenarios.add_version(db, s, spec, "system")
        execute(db, org, new_run(db, org), s, "failed")
        assert execute_version.version == 2
    url = f"/repositories/{broken.repo}/start-configuration"
    call("put", url, START)
    assert "names no environment" in verify(org, call, broken)[0]["verifications"][0]["result"]["reason"]
    call("put", url, START | {"accounts_environment_id": org.environment_id})
    assert "no test account for member" in verify(org, call, broken)[0]["verifications"][0]["result"]["reason"]
    call("post", f"/environments/{org.environment_id}/accounts", {"role": "member", "username": "u", "password": "p"})
    p, sent, _ = verify(org, call, broken)
    assert sent["replay"]["scenario"]["user_role"] == "member"
    with tenant_session(org.org_id) as db:
        job = db.get(m.TestJob, p["verifications"][0]["job_id"])
        assert (job.environment_id, job.account_roles) == (org.environment_id, ["member"])
        db.get(m.Environment, org.environment_id).is_production = True
    assert call("put", url, START | {"accounts_environment_id": org.environment_id}, 403)["error"]["code"] == "production"
    assert "can no longer be used" in verify(org, call, broken)[0]["verifications"][0]["result"]["reason"]


def test_a_suggested_test_joins_the_patch_only_when_a_person_adds_it(org, call, broken, monkeypatch):
    p = call("post", f"/findings/{broken.finding}/repair-proposals", {"patch": PATCH}, 201)
    url = f"/repair-proposals/{p['id']}"
    assert p["suggested_test"] is None
    assert call("post", url + "/suggest-test", status=503)["error"]["code"] == "llm_not_configured"
    reply = '{"path": "tests/test_price.py", "content": "def test_price():\\n    assert load({}) == 0", "explanation": "A missing price is 0"}'
    seen = {}
    monkeypatch.setattr(runner, "get_provider", lambda: SimpleNamespace(name="fake", complete=lambda **kw: seen.update(kw) or LLMReply(reply, "x", 1, 1)))
    monkeypatch.setattr(repair, "_read_files", lambda db, repo, commit, paths: {x: "text" for x in paths if x != "tests/test_price.py"})
    out = call("post", url + "/suggest-test")
    assert out["suggested_test"]["path"] == "tests/test_price.py" and not out["suggested_test"]["added"] and out["patch"] == PATCH
    assert "tests/test_gadgets.py" in seen["user"]  # an existing test is the example
    with tenant_session(org.org_id) as db:
        db.get(m.RepairProposal, p["id"]).status = "verified"
    out = call("post", url + "/add-suggested-test")
    assert out["status"] == "proposed" and "+++ b/tests/test_price.py" in out["patch"] and out["suggested_test"]["added"]
    call("post", url + "/add-suggested-test", status=409)


# ---------------------------------------------------------------- maintenance and ownership
def blocked(db, org, scenario, name="Search it"):
    run_id = new_run(db, org)
    e = execute(db, org, run_id, scenario, "blocked", assertions=[], failure_classification="test_defect", steps=[
        {"index": 0, "title": "Open", "status": "passed"},
        {"index": 1, "title": "Press", "status": "blocked", "error": f"No element matches button “{name}”", "url": "https://shop.example.com/gadgets"}])
    e.failure_classification = "test_defect"
    db.flush()
    return run_id


def test_a_lost_locator_is_proposed_after_two_runs_and_applied_by_a_person(org, call):
    s = scenario(call, org, {"title": "Open", "do": {"action": "navigate", "url": "/gadgets"}},
                 {"title": "Press", "do": {"action": "click", "target": {"role": "button", "name": "Search it"}}})
    call("post", f"/scenarios/{s}/approve", {})
    url = f"/projects/{org.project_id}/maintenance-suggestions"
    with tenant_session(org.org_id) as db:
        discover(db, org, new_run(db, org))
        row = db.get(m.Scenario, s)
        assert maintenance.suggest(db, blocked(db, org, row)) == []
        run_id = blocked(db, org, row)
        assert len(maintenance.suggest(db, run_id)) == 1
    [x] = call("get", url)["items"]
    assert (x["blocked_runs"], x["new_target"]["name"], x["status"]) == (2, "Search", "pending")
    assert call("post", f"/test-runs/{run_id}/maintenance-suggestions")[0]["id"] == x["id"]
    assert call("post", f"/maintenance-suggestions/{x['id']}/approve", {})["status"] == "approved"
    call("post", f"/maintenance-suggestions/{x['id']}/reject", status=409)
    with tenant_session(org.org_id) as db:
        row = db.get(m.Scenario, s)
        assert (row.current_version, row.state) == (2, "approved")
        assert scenarios.current(db, row).spec["steps"][1]["do"]["target"]["name"] == "Search"
        assert maintenance.suggest(db, run_id) == []  # that run used the earlier version


def test_owners_come_from_the_scenario_then_from_the_rules(org, call):
    with tenant_session(org.org_id) as db:
        analyze(db, org)
        run_id = new_run(db, org)
        discover(db, org, run_id)
        scenarios.generate_for_run(db, run_id)
        gadgets, users = (by_key(db, org, k).id for k in ("page./gadgets.loads", "page./admin/users.loads"))
    url = f"/projects/{org.project_id}/ownership-rules"
    call("put", url, {"text": "* nobody"}, 422)
    assert call("put", url, {"text": "* @all\n/shop/gadgets.py @gadgets\nroute:/admin/** @admins\n"})["rules"] == 3
    assert "@gadgets" in call("get", url)["text"]

    def owners():
        return {x["id"]: (x["owners"], x["source"]) for x in call("get", f"/projects/{org.project_id}/ownership?limit=200")["items"]}

    assert owners()[gadgets] == (["@gadgets"], "rule") and owners()[users] == (["@admins"], "rule")
    call("patch", f"/scenarios/{users}", {"owner_id": org.user_id})
    assert owners()[users][1] == "scenario"
    hit = call("post", f"/projects/{org.project_id}/impact", {"changed_files": ["shop/store.py"]})["scenarios"]
    assert next(x for x in hit if x["id"] == gadgets)["owners"] == ["@gadgets"]
