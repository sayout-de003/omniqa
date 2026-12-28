"""Designed scenarios, their order, and the stateful job from plan to stored scenario, against a real database."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.quality import StatefulResult, Violation
from omniqa_contracts.scenario import ScenarioSpec
from sqlalchemy import func, select

sys.path.insert(0, str(Path(__file__).parent.parent / "unit"))
from logic_fixtures import PEOPLE, RULES, WAREHOUSE  # noqa: E402
from omniqa.adapters.llm.base import LLMReply  # noqa: E402
from omniqa.agents import runner  # noqa: E402
from omniqa.core.errors import NotFound  # noqa: E402
from omniqa.core.tenancy import tenant_session  # noqa: E402
from omniqa.db import models as m  # noqa: E402
from omniqa.modules.evidence.service import store  # noqa: E402
from omniqa.modules.jobs import service as jobs  # noqa: E402
from omniqa.modules.scenarios import service as scenarios  # noqa: E402
from omniqa.modules.test_design import service as designer  # noqa: E402
from omniqa_contracts.discovery import DiscoveryBundle  # noqa: E402
from omniqa_contracts.protocol import JobResult  # noqa: E402


@pytest.fixture
def org(make_org):
    return make_org()


def new_run(db, org, document=WAREHOUSE, **kw):
    run = m.TestRun(**{"organization_id": org.org_id, "project_id": org.project_id, "environment_id": org.environment_id, "status": "running",
                       "config": {"use_llm": False}} | kw)
    db.add(run)
    db.flush()
    bundle = DiscoveryBundle(base_url="https://shop.example.com", openapi=document, login_ok=dict.fromkeys(PEOPLE, True))
    store(db, project_id=org.project_id, run_id=run.id, type=EvidenceType.DISCOVERY_BUNDLE, data=bundle.model_dump_json().encode(), mime_type="application/json")
    return run


def add_rule(db, org, name, provenance="user_specified", **kw):
    db.add(m.BusinessRule(**{"organization_id": org.org_id, "project_id": org.project_id, "key": f"user:{name}", "statement": f"About {name}",
                             "kind": RULES[name].type, "definition": RULES[name].model_dump(mode="json"), "provenance": provenance} | kw))
    db.flush()


def specs(db, org):
    return {s.key: ScenarioSpec.model_validate(scenarios.current(db, s).spec) for s in db.scalars(select(m.Scenario).where(m.Scenario.project_id == org.project_id))}


def violation(rule="user:states", oracle="specified", key="stateful.user-states", **kw):
    return Violation(rule_key=rule, message="order goes from shipped to cancelled", scenario=ScenarioSpec.model_validate({
        "key": key, "title": "order goes from shipped to cancelled", "category": "business_logic", "adapter": "api", "user_role": "ann", "technique": "stateful_sequence",
        "rule_keys": [rule] if rule else [], "steps": [{"title": "Cancel", "do": {"action": "http_request", "method": "POST", "url": "/orders/1/cancel", "auth_role": "ann"},
                                                       "assertions": [{"kind": "http_status", "op": "gte", "number": 400, "oracle": oracle}]}]} | kw))


def finish(db, job_id, *violations, status="completed", **kw):
    job = db.get(m.TestJob, job_id)
    job.status = status
    job.result = {"output": StatefulResult(sequences=9, requests=80, violations=list(violations), **kw).model_dump(mode="json")}
    db.flush()
    return job


# ---------------------------------------------------------------- design
def test_rules_become_scenarios_once_and_keep_their_strength(org):
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states")
        add_rule(db, org, "total", provenance="inferred")
        run = new_run(db, org)
        assert scenarios.generate_for_run(db, run.id) and scenarios.generate_for_run(db, run.id) == []
        found = specs(db, org)
        by_rule = {k: {a.oracle for s in found.values() if k in s.rule_keys for x in s.steps for a in x.assertions} for k in ("user:states", "user:total")}
        assert "specified" in by_rule["user:states"] and by_rule["user:total"] and "specified" not in by_rule["user:total"]
        assert any(s.technique == "last_item" for s in found.values())


def test_a_rejected_rule_is_not_tested(org):
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states", status="rejected")
        scenarios.generate_for_run(db, new_run(db, org).id)
        assert not any(s.rule_keys for s in specs(db, org).values())


def test_a_limited_run_keeps_simple_scenarios(org):
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states")
        run = new_run(db, org, config={"use_llm": False, "max_scenarios": 8})
        scenarios.generate_for_run(db, run.id)
        picked = [ScenarioSpec.model_validate(db.get(m.ScenarioVersion, v).spec) for v in scenarios.select_for_run(db, run.id)]
        assert len(picked) == 8 and any(not s.technique for s in picked) and any(s.technique for s in picked)
        assert [s.priority for s in picked] == sorted(s.priority for s in picked)
        assert run.summary["selection"]["skipped"]["over_the_limit"] > 0


def test_risk_and_doubt_raise_the_priority_of_a_feature(org, make_org):
    other = make_org()
    with tenant_session(org.org_id) as db:
        rows = [m.Feature(organization_id=org.org_id, project_id=org.project_id, key=f"area.{k}", name=k, risk=r) for k, r in (
            ("order", "critical"), ("page", "low"), ("known", "critical"))]
        db.add_all(rows)
        run = new_run(db, org)
        s = scenarios.create(db, organization_id=org.org_id, project_id=org.project_id, origin="generated", author="system", spec=violation().scenario)
        s.feature_id = rows[2].id
        db.add(m.ScenarioExecution(organization_id=org.org_id, project_id=org.project_id, run_id=run.id, scenario_id=s.id, purpose="test", status="passed",
                                   scenario_version_id=scenarios.current(db, s).id, result={}))
        db.flush()
        value = designer.priority(db, org.project_id)
        order, page, known = (value[r.id] for r in rows)
        assert order == 1.0 and 0 < page < order and known < order
        assert designer.priority(db, other.project_id) == {}


# ---------------------------------------------------------------- the stateful job
def test_the_plan_is_one_job_with_the_accounts_it_needs(org):
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states")
        add_rule(db, org, "owner")
        run = new_run(db, org)
        job_id = designer.plan_stateful(db, run.id)
        assert job_id and designer.plan_stateful(db, run.id) == job_id
        job = db.get(m.TestJob, job_id)
        given = job.payload["input"]
        assert job.operation == "logic.stateful" and set(job.account_roles) == {"ann", "ben"}
        assert {(i["rule_key"], i["binding"]) for i in given["invariants"]} == {("user:states", True), ("user:owner", True)}
        assert not any(a["method"] == "DELETE" for a in given["actions"])  # this environment does not allow it
        assert job.payload["policy"]["budget"]["timeout_seconds"] == jobs.STATEFUL_SECONDS
        assert not job.payload["policy"]["allow_destructive"] and not job.payload["policy"]["is_production"]
        assert run.summary["logic"]["planned"] and run.summary["logic"]["left_out"]


@pytest.mark.parametrize(("why", "change"), [
    ("Observe", lambda db, org: setattr(db.get(m.Project, org.project_id), "autonomy", "observe")),
    ("production", lambda db, org: setattr(db.get(m.Environment, org.environment_id), "is_production", True)),
    ("excludes", lambda db, org: setattr(db.get(m.Project, org.project_id), "exclude_patterns", ["/orders", "/products"]))])
def test_no_job_where_generated_changes_are_not_welcome(org, why, change):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        change(db, org)
        db.flush()
        assert designer.plan_stateful(db, run.id) is None and why in run.summary["logic"]["reason"]


@pytest.mark.parametrize("kw", [{"document": None}, {"config": {"untrusted": True}}])
def test_no_job_without_a_description_or_accounts(org, kw):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org, **kw)
        assert designer.plan_stateful(db, run.id) is None and run.summary["logic"]["reason"]
        assert db.scalar(select(func.count()).select_from(m.TestJob)) == 0


def test_violations_become_ordinary_scenarios_and_no_finding(org):
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states")
        add_rule(db, org, "total", provenance="observed")
        run = new_run(db, org)
        job_id = designer.plan_stateful(db, run.id)
        finish(db, job_id, violation(), violation("user:total", key="stateful.user-total", title="b", steps=[{
            "title": "Send", "do": {"action": "http_request", "method": "POST", "url": "/orders", "auth_role": "ann"},
            "assertions": [{"kind": "http_status", "op": "gte", "number": 400, "oracle": "specified"}]}]),
            violation("user:invented", key="stateful.x"), notes=["n"], actions_succeeded={"create order": 0})
        versions = designer.ingest_stateful(db, run.id, job_id)
        assert len(versions) == 2 and designer.ingest_stateful(db, run.id, job_id) == versions
        found = specs(db, org)
        assert found["stateful.user-states"].steps[0].assertions[0].oracle == "specified"
        assert found["stateful.user-total"].steps[0].assertions[0].oracle == "heuristic"  # the worker claimed more than the rule allows
        assert all(s.mutates_state for s in found.values())
        assert run.summary["logic"]["never_succeeded"] == ["create order"] and run.summary["logic"]["not_evaluated"]
        assert db.scalar(select(func.count()).select_from(m.Finding)) == 0


def test_the_most_important_violation_comes_first(org):
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states")
        add_rule(db, org, "total", provenance="observed")
        run = new_run(db, org)
        job_id = designer.plan_stateful(db, run.id)

        def crash():
            return violation(None, "universal", key="stateful.b", steps=[{"title": "Send", "do": {"action": "http_request", "method": "POST", "url": "/orders"},
                                                                            "assertions": [{"kind": "no_server_error", "oracle": "universal"}]}])

        weak = violation("user:total", "heuristic", key="stateful.a", steps=[{"title": "Send", "do": {"action": "http_request", "method": "PATCH", "url": "/orders"},
                                                                                "assertions": [{"kind": "http_status", "op": "gte", "number": 400}]}])
        finish(db, job_id, weak, crash(), violation(key="stateful.c"))
        keys = [db.get(m.ScenarioVersion, v).spec["key"] for v in designer.ingest_stateful(db, run.id, job_id)]
        assert keys == ["stateful.c", "stateful.b", "stateful.a"]


def test_a_scenario_that_a_person_put_aside_does_not_come_back(org):
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states")
        run = new_run(db, org)
        job_id = designer.plan_stateful(db, run.id)
        finish(db, job_id, violation())
        assert designer.ingest_stateful(db, run.id, job_id)
        db.scalar(select(m.Scenario).where(m.Scenario.key == "stateful.user-states")).state = "disabled"
        db.flush()
        assert designer.ingest_stateful(db, run.id, job_id) == []


def test_only_a_stateful_job_of_the_same_run_and_tenant_is_read(org, make_org):
    other = make_org()
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states")
        run, second = new_run(db, org), new_run(db, org)
        run_id, job_id = run.id, designer.plan_stateful(db, run.id)
        finish(db, job_id, violation())
        with pytest.raises(ValueError, match="not a stateful job"):
            designer.ingest_stateful(db, second.id, job_id)
    from sqlalchemy.exc import NoResultFound

    with tenant_session(other.org_id) as db:
        for call in (lambda: designer.ingest_stateful(db, run_id, job_id), lambda: designer.plan_stateful(db, run_id)):
            with pytest.raises((NoResultFound, NotFound)):
                call()


def test_an_answer_that_breaks_the_contract_is_rejected(org):
    with tenant_session(org.org_id) as db:
        add_rule(db, org, "states")
        job = db.get(m.TestJob, designer.plan_stateful(db, new_run(db, org).id))
        common = {"lease_id": "l", "ok": True, "started_at": m.now(), "finished_at": m.now()}
        bad = jobs._checked(db, job, JobResult(**common, output={"violations": [{"rule_key": "x"}]}))
        assert not bad.ok and "invalid format" in bad.error
        assert jobs._checked(db, job, JobResult(**common, output=StatefulResult().model_dump(mode="json"))).ok


# ---------------------------------------------------------------- the model
def test_the_strategist_is_asked_once_per_content(org, monkeypatch):
    calls = []

    def complete(**kw):
        calls.append(kw["model_class"])
        return LLMReply('{"scenarios": []}', "fake-1", 5, 5)

    monkeypatch.setattr(runner, "get_provider", lambda: SimpleNamespace(name="fake", complete=complete))
    with tenant_session(org.org_id) as db:
        db.add_all([m.Feature(organization_id=org.org_id, project_id=org.project_id, key=f"area.{k}", name=k, risk=r) for k, r in (("order", "critical"), ("product", "low"))])
        add_rule(db, org, "states")
        scenarios.generate_for_run(db, new_run(db, org, config={}).id)
        assert calls.count("small") == 1 and calls.count("reasoning") == 2  # the scenario agent and the strategist
        scenarios.generate_for_run(db, new_run(db, org, config={}).id)
        assert calls.count("small") == 1 and calls.count("reasoning") == 3  # only the scenario agent again
        add_rule(db, org, "total")
        scenarios.generate_for_run(db, new_run(db, org, config={}).id)
        assert calls.count("small") == 2
