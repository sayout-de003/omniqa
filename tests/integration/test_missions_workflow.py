"""The mission run and the steps that quality intelligence adds to a full run, on Temporal with stand-in activities."""

import asyncio
import uuid

import pytest
import temporalio.workflow
from omniqa.workflows.qa_run import QARunWorkflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from test_qa_workflow import ADDED, Fake, run

pytestmark = pytest.mark.temporal


def mission(**kw):
    f = Fake(kind="mission", **kw)
    f.rounds = [["v0", "v1", "v2"], ["v3"]]
    return f


def test_a_mission_explores_runs_its_rounds_and_settles_the_ideas_last():
    f = mission(repository=True)
    assert run(f) == "completed"
    assert f.phases == ["analyzing", "discovering", "planning", "running", "investigating"]
    assert {"test-v0", "test-v1", "test-v2", "test-v3", "reproduce-v0"} <= set(f.jobs) and f.max_open <= 2
    assert f.calls.count("next_round") == 3 and f.calls.count("finish_round") == 2 and f.settled == 2
    assert f.calls.index("investigate") < f.calls.index("finish_rounds") < f.calls.index("record_rules") < f.calls.index("finalize_run")
    assert not {"plan", "enqueue_audits", "enqueue_load_test"} & set(f.calls)


def test_a_mission_uses_a_recent_discovery():
    f = mission()
    f.explored = True
    assert run(f) == "completed"
    assert f.phases == ["planning", "running", "investigating"] and "discovering" not in f.jobs


def test_a_mission_with_nothing_to_try_ends():
    f = mission()
    f.rounds = []
    run(f)
    assert "running" not in f.phases and f.calls.count("next_round") == 1 and f.settled == 0


def test_a_mission_keeps_its_results_when_the_next_round_cannot_be_chosen():
    f = mission()
    plain = f.next_round

    def broken(number):
        if number == 2:
            raise ValueError("broken")
        return plain(number)

    f.next_round = broken
    assert run(f) == "partial"
    assert [p.split(" failed")[0] for p in f.final[1]] == ["Choosing ideas for round 2"]
    assert "investigate" in f.calls and f.settled == 1


def test_a_mission_can_be_cancelled():
    f = mission(hang=True)
    f.cancelled = True
    assert run(f) == "cancelled"


def test_sequences_that_the_stateful_tests_found_run_before_reproduction():
    f = Fake(scenarios=2)
    f.stateful = ["v1", "s1"]  # v1 was already part of the plan
    assert run(f) == "completed"
    jobs = list(f.jobs)
    assert jobs.index("stateful") < jobs.index("test-s1") < jobs.index("reproduce-v0") and f.jobs["test-v1"] == 1
    order = [f.calls.index(n) for n in ("plan", "refresh_model", "plan_stateful", "ingest_audits", "review_ux", "ingest_stateful", "investigate",
                                        "record_rules", "finalize_run")]
    assert order == sorted(order)


@pytest.mark.parametrize("name", ["refresh_model", "plan_stateful", "ingest_stateful", "review_ux", "record_rules"])
def test_a_failing_addition_makes_the_run_partial_and_loses_nothing(name):
    f = Fake(scenarios=2, errors={name: "It broke."})
    f.stateful = ["s1"]
    assert run(f) == "partial"
    outcome, problems = f.final
    assert outcome == "finished" and len(problems) == 1 and problems[0].endswith("failed: It broke.")
    assert {"test-v0", "test-v1", "reproduce-v0"} <= set(f.jobs) and {"ingest_audits", "investigate"} <= set(f.calls)


def test_a_lost_stateful_job_is_a_problem_of_the_run():
    f = Fake(scenarios=1, outcomes={"stateful": "dead"})
    f.stateful = ["s1"]
    assert run(f) == "partial"
    assert f.final[1] == ["The stateful API tests did not finish: The worker stopped responding."]
    assert "test-s1" not in f.jobs


def test_a_run_that_began_before_the_deployment_keeps_its_course(monkeypatch):
    """A history without the marker of the new version must replay on the new code."""
    f = Fake(scenarios=2, repository=True)
    f.stateful = ["s1"]

    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue="t", workflows=[QARunWorkflow], activities=f.activities(),
                              workflow_runner=UnsandboxedWorkflowRunner()):
                with monkeypatch.context() as patch:
                    patch.setattr(temporalio.workflow, "patched", lambda _id: False)
                    h = await env.client.start_workflow("QARunWorkflow", args=["org", "run"], id=str(uuid.uuid4()), task_queue="t")
                    assert await asyncio.wait_for(h.result(), 60) == "completed"
                history = await h.fetch_history()
        await Replayer(workflows=[QARunWorkflow]).replay_workflow(history)

    asyncio.run(go())
    assert not set(ADDED) & set(f.calls)
