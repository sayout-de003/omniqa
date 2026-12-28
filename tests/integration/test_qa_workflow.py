"""QARunWorkflow against Temporal. The first tests replace the activities, so that timing and faults are controlled;
the last one runs the real activities on the database, with a worker that speaks the HTTP protocol."""

import asyncio
import uuid
from typing import Any

import pytest
from omniqa.workflows.qa_run import QARunWorkflow
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

pytestmark = pytest.mark.temporal


ADDED = ("refresh_model", "plan_stateful", "ingest_stateful", "review_ux", "record_rules", "mission_needs_discovery", "next_round",
         "finish_round", "finish_rounds")


class Fake:
    """In-memory stand-in for the database. A job ends after `polls` checks with `outcome`."""

    def __init__(self, scenarios=3, repository=False, kind="full", outcomes=None, polls=1, hang=False, errors=None):
        self.scenarios, self.repository, self.kind, self.hang = scenarios, repository, kind, hang
        self.outcomes, self.polls, self.errors = outcomes or {}, polls, errors or {}
        self.jobs: dict[str, int] = {}
        self.calls: list[str] = []
        self.phases: list[str] = []
        self.final = None
        self.max_open = 0
        self.paused = self.cancelled = False
        self.compatibility = False
        self.stateful: list[str] | None = None  # what the stateful API tests find. None = there is nothing to test that way
        self.rounds: list[list[str]] = []
        self.explored = False

    def activities(self):
        def act(name):
            async def run(org_id, run_id, *args):
                self.calls.append(name)
                if name in self.errors:
                    raise ApplicationError(self.errors[name], non_retryable=True)
                return getattr(self, name)(*args)

            # Temporal reads the parameters, so each arity needs a real signature.
            extra = {"set_phase": 1, "job_states": 1, "job_error": 1, "enqueue_phase": 1, "ingest_phase": 2, "plan": 1,
                     "enqueue_scenarios": 2, "skip_scenarios": 3, "ingest_audits": 1, "compatibility_scenarios": 1, "finalize_run": 2,
                     "ingest_stateful": 1, "next_round": 1, "finish_round": 1, "finish_rounds": 1}.get(name, 0)
            if extra == 0:
                async def fn(o: str, r: str): return await run(o, r)
            elif extra == 1:
                async def fn(o: str, r: str, a: Any): return await run(o, r, a)
            elif extra == 2:
                async def fn(o: str, r: str, a: Any, b: Any): return await run(o, r, a, b)
            else:
                async def fn(o: str, r: str, a: Any, b: Any, c: Any): return await run(o, r, a, b, c)
            return activity.defn(name=name)(fn)

        return [act(n) for n in (
            "begin_run", "set_phase", "job_states", "job_error", "enqueue_phase", "ingest_phase", "plan", "enqueue_scenarios",
            "skip_scenarios", "enqueue_audits", "enqueue_load_test", "ingest_audits", "reproduction_targets", "investigate", "finalize_run",
            "announce_run", "compatibility_scenarios", *ADDED)]

    def _job(self, id_):
        self.jobs.setdefault(id_, 0)
        return id_

    def begin_run(self): return {"kind": self.kind, "repository": self.repository, "parallel": 2, "paused": False, "compatibility": self.compatibility}
    def compatibility_scenarios(self, stage): return {"batches": [["compat:firefox" if stage == "first" else "recheck:firefox", ["v0"]]], "problems": []}
    def set_phase(self, phase): self.phases.append(phase)

    def job_states(self, ids):
        self.max_open = max(self.max_open, sum(i.startswith("test") for i in ids))
        done = {}
        for i in ids:
            self.jobs[i] += 1
            if self.jobs[i] >= self.polls and not self.hang:
                done[i] = self.outcomes.get(i, "completed")
        return {"terminal": done, "paused": self.paused, "cancelled": self.cancelled}

    def job_error(self, id_): return "The worker stopped responding."
    def enqueue_phase(self, phase): return self._job(phase)
    def ingest_phase(self, phase, job_id): pass
    def plan(self, generate): return [f"v{i}" for i in range(self.scenarios)]
    def enqueue_scenarios(self, ids, purpose): return {"job_ids": [self._job(f"{purpose}-{i}") for i in ids], "stopped": None}
    def skip_scenarios(self, ids, purpose, reason): self.skipped = ids
    def enqueue_audits(self): return [self._job("audit")]
    def enqueue_load_test(self): return []
    def ingest_audits(self, ids): return []
    def reproduction_targets(self): return ["v0"]
    def investigate(self): pass
    def announce_run(self): pass
    def refresh_model(self): pass
    def plan_stateful(self): return None if self.stateful is None else self._job("stateful")
    def ingest_stateful(self, job_id): return self.stateful
    def review_ux(self): pass
    def record_rules(self): pass
    def mission_needs_discovery(self): return not self.explored
    def next_round(self, number): return self.rounds[number - 1] if number <= len(self.rounds) else []
    def finish_round(self, number): pass
    def finish_rounds(self, last): self.settled = last

    def finalize_run(self, outcome, problems):
        self.final = (outcome, problems)
        return {"finished": "partial" if problems else "completed"}.get(outcome, outcome)


def run(fake, during=None):
    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue="t", workflows=[QARunWorkflow], activities=fake.activities()):
                h = await env.client.start_workflow("QARunWorkflow", args=["org", "run"], id=str(uuid.uuid4()), task_queue="t")
                if during:
                    await during(h)
                return await asyncio.wait_for(h.result(), 60)

    return asyncio.run(go())


async def until(condition):
    for _ in range(600):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached")


def test_full_run_goes_through_every_phase_with_bounded_concurrency():
    f = Fake(scenarios=7, repository=True)
    assert run(f) == "completed"
    assert f.phases == ["analyzing", "discovering", "planning", "running", "investigating"]
    assert f.max_open <= 2 and sum(j.startswith("test") for j in f.jobs) == 7 and "reproduce-v0" in f.jobs
    assert f.calls[-2:] == ["finalize_run", "announce_run"]


def test_other_browsers_run_after_the_main_one_and_failures_are_repeated():
    f = Fake(scenarios=1)
    f.compatibility = True
    assert run(f) == "completed"
    jobs = list(f.jobs)
    assert jobs.index("test-v0") < jobs.index("compat:firefox-v0") < jobs.index("recheck:firefox-v0")
    assert f.calls.index("investigate") > max(i for i, c in enumerate(f.calls) if c == "compatibility_scenarios")


def test_discovery_run_stops_after_planning():
    f = Fake(kind="discovery")
    assert run(f) == "completed"
    assert "running" not in f.phases


def test_a_lost_worker_makes_the_run_partial_not_stuck():
    f = Fake(outcomes={"discovering": "dead"})
    assert run(f) == "partial"
    assert f.final == ("finished", ["Discovery did not finish: The worker stopped responding."])
    assert "ingest_phase" not in f.calls and "investigate" in f.calls


def test_expired_leases_are_noticed_by_polling_without_a_signal():
    f = Fake(scenarios=1, polls=4)  # requeued a few times before it ends; nobody sends job_finished
    assert run(f) == "completed"
    assert f.jobs["test-v0"] == 4


def test_cancel_signal_stops_a_hanging_run():
    f = Fake(hang=True)

    async def during(h):
        await until(lambda: "discovering" in f.jobs)
        await h.signal("cancel")

    assert run(f, during) == "cancelled"
    assert f.final[0] == "cancelled" and "plan" not in f.calls


def test_cancel_is_seen_in_the_database_when_the_signal_is_lost():
    f = Fake(hang=True)
    f.cancelled = True
    assert run(f) == "cancelled"


def test_cancelling_through_temporal_still_finalizes():
    f = Fake(hang=True)

    async def during(h):
        await until(lambda: "discovering" in f.jobs)
        await h.cancel()

    assert run(f, during) == "cancelled"
    assert f.final[0] == "cancelled"


def test_pause_starts_nothing_new_until_resume():
    f = Fake(hang=True, scenarios=2)

    async def during(h):
        await until(lambda: "discovering" in f.jobs)
        f.paused = True
        await h.signal("pause")
        f.hang = False
        await asyncio.sleep(0.5)
        assert "plan" not in f.calls
        f.paused = False
        await h.signal("resume")

    assert run(f, during) == "completed"


def test_exhausted_budget_records_what_was_skipped():
    f = Fake(scenarios=5)
    f.enqueue_scenarios = lambda ids, purpose: {"job_ids": [], "stopped": "This month's budget is used up."}
    assert run(f) == "partial"
    assert f.skipped == ["v2", "v3", "v4"]


def test_a_broken_phase_fails_the_run_with_its_reason():
    f = Fake(errors={"plan": "No scenarios can be planned."})
    assert run(f) == "failed"
    assert f.final == ("failed", ["No scenarios can be planned."])


def test_github_being_down_does_not_change_the_result():
    assert run(Fake(errors={"announce_run": "GitHub is down"})) == "completed"


def test_real_activities_from_discovery_to_report(client, make_org, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from omniqa.core.config import get_settings
    from omniqa.core.tenancy import tenant_session
    from omniqa.db import models as m
    from omniqa.modules.test_runs.service import start_workflow
    from omniqa.workflows import activities
    from omniqa.workflows import client as temporal
    from omniqa_contracts.discovery import DiscoveryBundle, PageState
    from test_execution_control import SCENARIO, complete, lease, make_run, result, upload

    o = make_org()
    with tenant_session(o.org_id) as db:
        s = m.Scenario(organization_id=o.org_id, project_id=o.project_id, key="home.open", title="Open home", category="ui",
                       risk="high", priority=1, adapter="browser", state="approved", origin="manual")
        db.add(s)
        db.flush()
        db.add(m.ScenarioVersion(organization_id=o.org_id, scenario_id=s.id, version=1, spec=SCENARIO))
    run_id = make_run(o, config={"use_llm": False})
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            r = lease(client)
            if r.status_code != 200:
                stop.wait(0.1)
                continue
            leased = r.json()
            operation = leased["job"]["operation"]
            if operation == "browser.discover":
                bundle = DiscoveryBundle(base_url="https://shop.example.com", pages=[PageState(
                    key="home", url="https://shop.example.com/", route="/", title="Home", status=200, roles=["guest"])])
                sent = upload(client, leased, bundle.model_dump_json().encode(), type="discovery_bundle",
                              mime_type="application/json").json()
                body = result(leased) | {"output": {"bundle_evidence_id": sent["evidence_id"]}}
            elif operation == "browser.audit":
                body = result(leased) | {"output": {"observations": [], "metrics": {}}}
            else:
                body = result(leased)
            complete(client, leased, body)

    async def go():
        async with await WorkflowEnvironment.start_local() as env:
            settings = get_settings()
            monkeypatch.setattr(settings, "temporal_address", env.client.service_client.config.target_host)
            monkeypatch.setattr(temporal, "_client", None)
            with ThreadPoolExecutor(8) as pool:
                async with Worker(env.client, task_queue=settings.temporal_task_queue, workflows=[QARunWorkflow],
                                  activities=activities.ALL, activity_executor=pool):
                    with tenant_session(o.org_id) as db:
                        run = db.get(m.TestRun, run_id)
                    await asyncio.to_thread(start_workflow, run)
                    return await asyncio.wait_for(env.client.get_workflow_handle(f"run:{run_id}").result(), 90)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        status = asyncio.run(go())
    finally:
        stop.set()
        thread.join(5)
    run = client.get(f"/api/v1/test-runs/{run_id}", headers=o.headers).json()
    assert run["status"] == status == "completed", run["status_detail"]
    assert run["summary"]["executions"]["passed"] >= 1
    messages = client.get(f"/api/v1/test-runs/{run_id}/events", headers=o.headers).json()["items"]
    assert {"run.created", "run.planned", "job.finished"} <= {e["type"] for e in messages}
