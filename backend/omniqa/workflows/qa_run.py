"""Workflow code: deterministic, no I/O. Activities are named by string so this file imports nothing of ours."""

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, is_cancelled_exception

RETRY = RetryPolicy(initial_interval=timedelta(seconds=1), maximum_interval=timedelta(seconds=30), maximum_attempts=6,
                    non_retryable_error_types=["LimitExceeded", "Invalid", "NotFound", "Conflict", "Forbidden"])
EXTRA_RETRY = RetryPolicy(initial_interval=timedelta(seconds=1), maximum_interval=timedelta(seconds=30), maximum_attempts=3,
                          non_retryable_error_types=RETRY.non_retryable_error_types)
POLL = timedelta(seconds=10)
PAUSE_POLL = timedelta(minutes=5)
MAX_PAUSE = timedelta(hours=24)
MAX_ROUNDS = 50  # a guard. The mission's own limits, which are lower, decide in next_round


class RunCancelled(Exception):
    pass


def _reason(e: ActivityError) -> str:
    return e.cause.message if isinstance(e.cause, ApplicationError) and e.cause.message else str(e.cause or e)


@workflow.defn(name="QARunWorkflow")
class QARunWorkflow:
    def __init__(self) -> None:
        self._cancel = False
        self._paused = False
        self._finished: set[str] = set()
        self._phase = "queued"

    @workflow.signal
    def job_finished(self, job_id: str) -> None:
        self._finished.add(job_id)

    @workflow.signal
    def cancel(self) -> None:
        self._cancel = True

    @workflow.signal
    def pause(self) -> None:
        self._paused = True

    @workflow.signal
    def resume(self) -> None:
        self._paused = False

    @workflow.query
    def phase(self) -> str:
        return self._phase

    async def _do(self, name: str, *args: Any, limit: timedelta = timedelta(minutes=5), retry: RetryPolicy = RETRY) -> Any:
        return await workflow.execute_activity(name, args=[self.org_id, self.run_id, *args],
                                               start_to_close_timeout=limit, retry_policy=retry)

    async def _extra(self, what: str, name: str, *args: Any, limit: timedelta = timedelta(minutes=10), default: Any = None) -> Any:
        """A step on top of the ordinary pipeline. When it fails the run is partial, and everything else goes on."""
        try:
            return await self._do(name, *args, limit=limit, retry=EXTRA_RETRY)
        except ActivityError as e:
            if is_cancelled_exception(e):
                raise
            self.problems.append(f"{what} failed: {_reason(e)}")
            return default

    async def _gate(self) -> None:
        """Every step boundary passes through here."""
        if self._paused and not self._cancel:
            give_up = workflow.now() + MAX_PAUSE
            while self._paused and not self._cancel:
                try:
                    await workflow.wait_condition(lambda: not self._paused or self._cancel, timeout=PAUSE_POLL)
                except TimeoutError:  # the resume or cancel signal may have been lost
                    states = await self._do("job_states", [])
                    self._paused, self._cancel = states["paused"], states["cancelled"]
                    if self._paused and workflow.now() > give_up:
                        self.problems.append("The run was paused for 24 hours and then cancelled.")
                        self._cancel = True
        if self._cancel:
            raise RunCancelled

    async def _enter(self, phase: str) -> None:
        await self._gate()
        self._phase = phase
        await self._do("set_phase", phase)

    async def _poll(self, pending: set[str]) -> dict[str, str]:
        """Wait for a signal or the timer, then ask the database, which is the truth and also expires leases."""
        try:
            await workflow.wait_condition(lambda: self._cancel or self._paused or bool(self._finished & pending),
                                          timeout=POLL)
        except TimeoutError:
            pass
        await self._gate()
        self._finished -= pending
        states = await self._do("job_states", sorted(pending))
        if states["cancelled"]:  # the cancel signal was lost
            self._cancel = True
            raise RunCancelled
        self._paused = states["paused"]
        return states["terminal"]

    async def _wait(self, job_ids: list[str]) -> dict[str, str]:
        pending, done = set(job_ids), {}
        while pending:
            ended = await self._poll(pending)
            done.update(ended)
            pending -= ended.keys()
        return done

    async def _bundle_phase(self, phase: str, label: str) -> bool:
        await self._enter(phase)
        try:
            job_id = await self._do("enqueue_phase", phase)
            if job_id is None:
                return False
            status = (await self._wait([job_id]))[job_id]
            if status != "completed":
                self.problems.append(f"{label} did not finish: {await self._do('job_error', job_id)}")
                return False
            await self._do("ingest_phase", phase, job_id, limit=timedelta(minutes=15))
            return True
        except ActivityError as e:
            if is_cancelled_exception(e):
                raise
            self.problems.append(f"{label} failed: {_reason(e)}")
            return False

    async def _execute(self, versions: list[str], purpose: str, parallel: int, extra_jobs: list[str] = ()) -> dict[str, str]:
        """Keep at most `parallel` scenario jobs open at a time. Returns how the extra jobs ended."""
        queue, open_jobs, extras = list(versions), set(), set(extra_jobs)
        others: dict[str, str] = {}
        while queue or open_jobs or extras:
            await self._gate()
            room = parallel - len(open_jobs)
            if queue and room > 0:
                batch, queue = queue[:room], queue[room:]
                out = await self._do("enqueue_scenarios", batch, purpose)
                open_jobs.update(out["job_ids"])
                if out["stopped"]:
                    self.problems.append(out["stopped"])
                    if queue:
                        await self._do("skip_scenarios", queue, purpose, out["stopped"])
                        queue = []
                if queue and len(open_jobs) < parallel:
                    continue  # some of the batch was blocked by policy: fill the gap
            if open_jobs or extras:
                ended = await self._poll(open_jobs | extras)
                open_jobs -= ended.keys()
                others |= {i: status for i, status in ended.items() if i in extras}
                extras -= ended.keys()
        return others

    async def _other_browsers(self, stage: str, parallel: int) -> None:
        todo = await self._do("compatibility_scenarios", stage)
        self.problems += todo["problems"]
        for purpose, versions in todo["batches"]:
            await self._execute(versions, purpose, parallel)

    async def _checks(self, job_ids: list[str]) -> None:
        if job_ids:
            await self._wait(job_ids)
            self.problems += await self._do("ingest_audits", job_ids)

    async def _found_sequences(self, job_id: str, status: str, known: list[str], parallel: int) -> None:
        """Sequences of API calls that broke a rule become ordinary scenarios: run here, repeated later if they fail."""
        if status != "completed":
            why = await self._extra("Reading why the stateful API tests ended", "job_error", job_id, default="")
            self.problems.append(f"The stateful API tests did not finish: {why or status}")
            return
        found = await self._extra("Reading the stateful API tests", "ingest_stateful", job_id, default=[])
        await self._execute([v for v in found if v not in known], "test", parallel)

    async def _mission(self, plan: dict[str, Any]) -> None:
        if plan["repository"]:
            await self._bundle_phase("analyzing", "Repository analysis")
        if await self._do("mission_needs_discovery"):
            await self._bundle_phase("discovering", "Discovery")
        await self._enter("planning")
        await self._extra("Updating the application model", "refresh_model")
        last = 0
        for number in range(1, MAX_ROUNDS + 1):
            await self._gate()
            versions = await self._extra(f"Choosing ideas for round {number}", "next_round", number,
                                         limit=timedelta(minutes=15), default=[])
            if not versions:
                break
            if last == 0:
                await self._enter("running")
            last = number
            await self._execute(versions, "test", plan["parallel"])
            await self._extra(f"Reading the results of round {number}", "finish_round", number)

        await self._enter("investigating")
        await self._execute(await self._do("reproduction_targets"), "reproduce", plan["parallel"])
        await self._gate()
        await self._do("investigate", limit=timedelta(minutes=20))
        await self._extra("Settling the ideas of the mission", "finish_rounds", last)
        await self._extra("Recording the results of business rules", "record_rules")

    async def _pipeline(self, plan: dict[str, Any]) -> None:
        kind = plan["kind"]
        if kind == "mission":
            await self._mission(plan)
            return
        if kind == "checks":
            await self._enter("running")
            await self._checks(await self._do("enqueue_audits"))
            await self._checks(await self._do("enqueue_load_test"))
            return
        # Asked once, before any step that depends on it: a run that began before the deployment keeps its old course.
        quality = workflow.patched("quality-intelligence")
        if plan["repository"]:
            await self._bundle_phase("analyzing", "Repository analysis")
        if kind in ("full", "discovery"):
            await self._bundle_phase("discovering", "Discovery")

        await self._enter("planning")
        versions = await self._do("plan", kind in ("full", "discovery"), limit=timedelta(minutes=15))
        if quality and kind in ("full", "discovery"):
            await self._extra("Updating the application model", "refresh_model")
        if kind == "discovery":
            return

        await self._enter("running")
        audits = await self._do("enqueue_audits") if kind in ("full", "regression") else []
        stateful = await self._extra("Planning the stateful API tests", "plan_stateful") if quality and kind == "full" else None
        others = await self._execute(versions, "test", plan["parallel"], [*audits, *([stateful] if stateful else [])])
        if audits:
            self.problems += await self._do("ingest_audits", audits)
        if quality and kind == "full":
            await self._extra("The review of the screens", "review_ux", limit=timedelta(minutes=15))
        if stateful:
            await self._found_sequences(stateful, others[stateful], versions, plan["parallel"])
        if plan.get("compatibility"):
            await self._other_browsers("first", plan["parallel"])

        await self._enter("investigating")
        again = await self._do("reproduction_targets")
        await self._execute(again, "reproduce", plan["parallel"])
        if plan.get("compatibility"):
            await self._other_browsers("again", plan["parallel"])
        if kind in ("full", "regression"):  # last, because its traffic would disturb the other tests
            await self._checks(await self._do("enqueue_load_test"))
        await self._gate()
        await self._do("investigate", limit=timedelta(minutes=20))
        if quality:
            await self._extra("Recording the results of business rules", "record_rules")

    @workflow.run
    async def run(self, org_id: str, run_id: str) -> str:
        self.org_id, self.run_id = org_id, run_id
        self.problems: list[str] = []
        outcome = "finished"
        try:
            plan = await self._do("begin_run")
            if plan is None:  # already ended, for example cancelled while queued
                return "skipped"
            self._paused = self._paused or plan["paused"]
            await self._pipeline(plan)
        except RunCancelled:
            outcome = "cancelled"
        except ActivityError as e:
            if is_cancelled_exception(e):  # cancelled through Temporal while an activity ran
                outcome = "cancelled"
            else:
                self.problems.append(_reason(e))
                outcome = "failed"
        except asyncio.CancelledError:  # cancelled through Temporal itself
            outcome = "cancelled"
        status = await asyncio.shield(self._do("finalize_run", outcome, self.problems, limit=timedelta(minutes=10)))
        self._phase = status
        try:
            await asyncio.shield(self._do("announce_run", limit=timedelta(minutes=2)))
        except ActivityError as e:  # GitHub or a webhook being down does not change the result
            workflow.logger.warning("announce_failed: %s", _reason(e))
        return status


@workflow.defn(name="ScheduledRunWorkflow")
class ScheduledRunWorkflow:
    @workflow.run
    async def run(self, org_id: str, schedule_id: str) -> str | None:
        # The Temporal schedule's own fire time makes the run unique, however often the activity retries.
        fired = workflow.info().start_time.isoformat()
        return await workflow.execute_activity("start_scheduled_run", args=[org_id, schedule_id, fired],
                                               start_to_close_timeout=timedelta(minutes=1), retry_policy=RETRY)


async def _each(*names: str, limit: timedelta = timedelta(minutes=5)) -> dict[str, Any]:
    """Run every task, even when an earlier one fails."""
    out = {}
    for name in names:
        try:
            out[name] = await workflow.execute_activity(name, start_to_close_timeout=limit,
                                                        retry_policy=RetryPolicy(maximum_attempts=2))
        except ActivityError as e:
            out[name] = _reason(e)
            workflow.logger.error("maintenance_failed %s: %s", name, out[name])
    return out


@workflow.defn(name="MaintenanceWorkflow")
class MaintenanceWorkflow:
    @workflow.run
    async def run(self) -> dict[str, Any]:
        return await _each("start_waiting_runs", "revive_lost_runs", "reap_orphan_jobs", "sync_issues", "deliver_notifications", "purge_evidence")


@workflow.defn(name="DailyMaintenanceWorkflow")
class DailyMaintenanceWorkflow:
    """Every task is idempotent, so running them daily also catches up after an outage."""

    @workflow.run
    async def run(self) -> dict[str, Any]:
        return await _each("purge_deleted_organizations", "generate_invoices", "check_payments", "send_weekly_summaries", "send_reminders",
                           "purge_notifications", limit=timedelta(hours=1))
