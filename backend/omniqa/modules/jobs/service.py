"""Job queue: creation, leasing, heartbeats, completion, retries and expiry."""

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import urlsplit

import structlog
from omniqa_contracts import tracing
from omniqa_contracts.enums import (
    TERMINAL_JOB,
    ExecutionResultStatus,
    FailureClassification,
    JobStatus,
    Operation,
)
from omniqa_contracts.protocol import (
    INPUT_MODELS,
    Budget,
    HeartbeatReply,
    Job,
    JobEvent,
    JobPolicy,
    JobResult,
    LeasedJob,
    LeaseRequest,
    LiveFrame,
    LiveReply,
    NetworkPolicy,
    RepairVerifyResult,
    RepositorySource,
    ScenarioResult,
)
from omniqa_contracts.quality import StatefulResult  # the import also registers the input of LOGIC_STATEFUL
from pydantic import BaseModel, ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ...core import metrics
from ...core.config import get_settings
from ...core.crypto import decrypt, encrypt, hash_token, same
from ...core.errors import AppError, Conflict, Forbidden, Invalid, NotFound, Unauthenticated
from ...core.ids import new_id
from ...core.tenancy import system_session, tenant_session
from ...db import models as m
from ..environments import ownership
from . import live
from .tokens import ExecutionClaims, issue

log = structlog.get_logger()

LEASE_SECONDS = 45
HEARTBEAT_SECONDS = 5
REPAIR_SECONDS = 2400
MOBILE_SECONDS = 1200  # a cold emulator or simulator needs minutes before the first step
STATEFUL_SECONDS = 600  # generated API sequences stop on their own before this
LOAD_MARGIN = 120  # seconds to sign in, finish open requests and upload
QUEUE_PATIENCE = timedelta(minutes=30)
GIVE_BACK = timedelta(minutes=4)  # after the time budget, while the execution token is still good
HEAVY = {Operation.PERFORMANCE_LOAD, Operation.LOGIC_STATEFUL}  # better on a server than on somebody's laptop
METERS = {"browser_seconds", "desktop_seconds", "api_requests", "load_requests", "analysis_seconds", "sandbox_seconds", "video_seconds",
          "mobile_seconds"}
SCENARIO_OPERATIONS = {
    Operation.BROWSER_EXECUTE_SCENARIO, Operation.API_EXECUTE_SCENARIO, Operation.DESKTOP_EXECUTE_SCENARIO,
    Operation.MOBILE_EXECUTE_SCENARIO,
}


# ---------------------------------------------------------------- creation
def effective_permissions(env: m.Environment | None, run: m.TestRun | None) -> tuple[bool, bool]:
    """(destructive, active security tests). An environment flag is a standing approval, except in production.
    Otherwise the run must have asked for it and been approved. A run can always opt out."""
    if env is None or not ownership.proven(env):
        return False, False
    config = (run.config if run else None) or {}
    approved = bool(run and run.approved_by)

    def allowed(flag: str) -> bool:
        if config.get(flag) is False:
            return False
        if getattr(env, flag) and not env.is_production:
            return True
        return bool(config.get(flag)) and approved

    return allowed("allow_destructive"), allowed("allow_security_active")


def _host(url: str | None) -> list[str]:
    try:
        parts = urlsplit(url or "")
        port = parts.port
    except ValueError:
        return []
    if not parts.hostname:
        return []
    return [f"{parts.hostname}:{port}" if port else parts.hostname]


def _policy(project: m.Project, env: m.Environment | None, run: m.TestRun | None, agent_id: str | None,
            operation: Operation, input: BaseModel) -> JobPolicy:
    destructive, active = effective_permissions(env, run)
    hosts = list(env.allowed_hosts) + _host(env.base_url) + _host(env.openapi_url) if env else []
    source: RepositorySource | None = getattr(input, "source", None)
    if source and source.clone_url:
        hosts += _host(source.clone_url)
    if operation == Operation.SECURITY_SCAN and "dependencies" in input.checks:
        from ..checks.service import OSV_HOST

        hosts.append(OSV_HOST)
    limits = {**project.budgets, **((run.config if run else None) or {}).get("budget", {})}
    budget = Budget.model_validate({k: v for k, v in limits.items() if k in Budget.model_fields and v is not None})
    if operation == Operation.REPAIR_VERIFY:  # installs dependencies, then runs the tests and the scenario twice
        budget.timeout_seconds = max(budget.timeout_seconds, REPAIR_SECONDS)
    if operation in (Operation.MOBILE_EXECUTE_SCENARIO, Operation.MOBILE_DISCOVER):
        budget.timeout_seconds = max(budget.timeout_seconds, MOBILE_SECONDS)
    if operation == Operation.LOGIC_STATEFUL:
        budget.timeout_seconds = STATEFUL_SECONDS
    if operation == Operation.PERFORMANCE_LOAD:
        budget.timeout_seconds = input.seconds + LOAD_MARGIN
    return JobPolicy(
        policy_id=env.id if env else None, autonomy=ownership.autonomy(project, env), allow_destructive=destructive,
        allow_security_active=active, allowed_apps=list(env.allowed_apps) if env else [],
        is_production=bool(env and env.is_production),
        network=NetworkPolicy(allowed_hosts=list(dict.fromkeys(hosts)), allow_private=agent_id is not None), budget=budget,
    )


def enqueue(db: Session, *, organization_id: str, project_id: str, run_id: str | None, environment_id: str | None,
            operation: Operation, input: BaseModel, idempotency_key: str, account_roles=(),
            application_version: str | None = None, agent_id: str | None = None,
            repository_id: str | None = None) -> m.TestJob:
    """Create a job, or return the one already created with this key. Keys are global: build them from record ids.

    The payload never holds a secret. A repository token in `input.source` is stored encrypted; with
    `repository_id` a fresh one is fetched at lease time instead, which is better for tokens that expire."""
    existing = db.scalar(select(m.TestJob).where(m.TestJob.idempotency_key == idempotency_key))
    if existing:
        return existing
    if not isinstance(input, INPUT_MODELS[operation]):
        raise Invalid(f"{operation} needs {INPUT_MODELS[operation].__name__}")
    project = _own(db, m.Project, project_id, organization_id)
    env = _own(db, m.Environment, environment_id, organization_id) if environment_id else None
    run = _own(db, m.TestRun, run_id, organization_id) if run_id else None
    agent_id = agent_id or (env.agent_id if env else None)
    if agent_id and env and agent_id == env.agent_id and operation in HEAVY and ownership.reached_from_cloud(db, env):
        agent_id = None
    if run and run.config.get("untrusted") and (account_roles or getattr(input, "source", None)):
        raise Forbidden("Runs for pull requests from forks get no test accounts and no source code.", code="untrusted_run")
    policy = _policy(project, env, run, agent_id, operation, input)
    if operation == Operation.PERFORMANCE_LOAD:
        _allow_load(db, policy, env, run, input.base_url)

    job_id = new_id("job")
    data = input.model_dump(mode="json")
    sealed = None
    source = data.get("source")
    if source and source.get("token"):
        if not repository_id:
            sealed = encrypt(organization_id, f"job:{job_id}", source["token"])
        source["token"] = None
    envelope = Job(
        job_id=job_id, idempotency_key=idempotency_key, organization_id=organization_id, project_id=project_id,
        run_id=run_id, environment_id=environment_id,
        application_version=application_version or (run.application_version if run else None),
        operation=operation, input=data, policy=policy,
        trace_id=run.trace_id if run else new_id("tr"),
    )
    job = m.TestJob(
        id=job_id, organization_id=organization_id, project_id=project_id, run_id=run_id, environment_id=environment_id,
        idempotency_key=idempotency_key, operation=operation, agent_id=agent_id, account_roles=list(account_roles),
        payload=envelope.model_dump(mode="json") | {"_token": sealed, "_repository_id": repository_id},
    )
    db.add(job)
    db.flush()
    return job


def _allow_load(db: Session, policy: JobPolicy, env: m.Environment | None, run: m.TestRun | None, base_url: str) -> None:
    """Raises Forbidden without a valid approval. The proxy gets a little headroom, so that the load generator's own,
    exact limit is the one that shapes the traffic."""
    from ..checks.service import load_limits
    from ..usage.service import remaining_budget

    ownership.need(env, "Load tests")
    limits = load_limits(db, env, run, base_url)
    left = remaining_budget(db, organization_id=env.organization_id, project_id=env.project_id)["load_requests"]
    most = limits.max_requests_per_second * limits.max_seconds
    policy.load = limits
    policy.network.max_requests = max(1, int(most if left is None else min(most, left)))
    policy.network.requests_per_second = limits.max_requests_per_second * 1.2 + 5


def _own(db: Session, model: type, id_: str, org_id: str) -> Any:
    row = db.scalar(select(model).where(model.id == id_, model.organization_id == org_id))
    if row is None:
        raise NotFound(f"{model.__name__} not found")
    return row


# ---------------------------------------------------------------- workers
@dataclass(frozen=True)
class WorkerIdentity:
    agent_id: str | None = None  # None = cloud pool
    organization_id: str | None = None  # without an agent: the pool of this organisation only


def authenticate_worker(token: str) -> WorkerIdentity:
    cloud = get_settings().cloud_worker_key.get_secret_value()
    if cloud and same(token, cloud):
        return WorkerIdentity()
    for org_id, key in get_settings().dedicated_workers().items():
        if same(token, key):
            return WorkerIdentity(organization_id=org_id)
    with system_session() as db:
        agent = db.scalar(select(m.WorkerAgent).where(m.WorkerAgent.token_hash == hash_token(token)))
        if not agent or agent.revoked_at:
            raise Unauthenticated("Invalid worker token")
        return WorkerIdentity(agent.id, agent.organization_id)


def lease(worker: WorkerIdentity, req: LeaseRequest) -> LeasedJob | None:
    if req.protocol_version.split(".")[0] != "1":
        raise Invalid("Unsupported protocol version. Update the worker.", code="protocol_version")
    if worker.agent_id:
        with tenant_session(worker.organization_id) as db:
            db.execute(update(m.WorkerAgent).where(m.WorkerAgent.id == worker.agent_id).values(
                last_seen_at=m.now(), version=req.worker_version[:40], operations=[str(o) for o in req.operations],
                local_paths=req.local_paths))
    for _ in range(5):  # a job whose secrets cannot be resolved is failed, then the next one is tried
        claimed = _claim(worker, req)
        if claimed is None:
            return None
        leased = _prepare(*claimed)
        if leased:
            return leased
    return None


def _claim(worker: WorkerIdentity, req: LeaseRequest) -> tuple[str, str, str] | None:
    now = m.now()
    mine = m.TestJob.agent_id == worker.agent_id if worker.agent_id else m.TestJob.agent_id.is_(None)
    stmt = (
        select(m.TestJob).outerjoin(m.TestRun, m.TestRun.id == m.TestJob.run_id)
        .where(m.TestJob.status == JobStatus.QUEUED, m.TestJob.available_at <= now, mine,
               m.TestJob.operation.in_([str(o) for o in req.operations]),
               or_(m.TestRun.id.is_(None), ~(m.TestRun.pause_requested | m.TestRun.cancel_requested)))
        .order_by(m.TestJob.created_at).limit(1).with_for_update(of=m.TestJob, skip_locked=True)
    )
    if worker.organization_id:
        stmt = stmt.where(m.TestJob.organization_id == worker.organization_id)
    elif dedicated := get_settings().dedicated_workers():  # their jobs wait for their own workers
        stmt = stmt.where(m.TestJob.organization_id.not_in(dedicated))
    with system_session() as db:
        job = db.scalar(stmt)
        if job is None:
            return None
        job.status = JobStatus.LEASED
        job.attempt += 1
        job.lease_id = new_id("lease")
        job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        job.worker_name = req.worker_name[:120]
        waited = metrics.DISPATCH.labels(job.operation, "agent" if job.agent_id else "cloud")
        metrics.after_commit(db, partial(waited.observe, max(0.0, (now - job.available_at).total_seconds())))
        return job.organization_id, job.id, job.lease_id


def _prepare(org_id: str, job_id: str, lease_id: str) -> LeasedJob | None:
    try:
        with tenant_session(org_id) as db:
            job = _own(db, m.TestJob, job_id, org_id)
            envelope = _envelope(job)
            _resolve_source(db, job, envelope)
            accounts = []
            if job.account_roles:
                from ..environments.service import resolve_accounts

                accounts = resolve_accounts(db, job.environment_id, list(job.account_roles))
            if job.operation == Operation.PERFORMANCE_LOAD:  # the approval may have ended while the job was queued
                _allow_load(db, envelope.policy, _own(db, m.Environment, job.environment_id, org_id),
                            _own(db, m.TestRun, job.run_id, org_id) if job.run_id else None, envelope.input["base_url"])
            from ..checks.service import job_secrets

            run = db.get(m.TestRun, job.run_id) if job.run_id else None
            # A pull request from a fork must not reach any credential, whatever queued the job.
            secrets = {} if run and run.config.get("untrusted") else job_secrets(db, job)
            db.execute(update(m.ScenarioExecution).where(m.ScenarioExecution.job_id == job.id)
                       .values(status="running", started_at=m.now()))
            token = issue(org_id=org_id, project_id=job.project_id, run_id=job.run_id, job_id=job.id, lease_id=lease_id,
                          timeout_seconds=envelope.policy.budget.timeout_seconds)
            with tracing.span("job.dispatch", trace_id=envelope.trace_id, omniqa_job_id=job.id, omniqa_run_id=job.run_id,
                              start_time=int(job.available_at.timestamp() * 1e9), omniqa_operation=job.operation,
                              omniqa_attempt=job.attempt):
                pass  # covers the wait in the queue
            return LeasedJob(job=envelope, lease_id=lease_id, lease_expires_at=job.lease_expires_at,
                             heartbeat_seconds=1 if job.operation == Operation.PERFORMANCE_LOAD else HEARTBEAT_SECONDS,
                             execution_token=token, accounts=accounts, secrets=secrets)
    except Exception as e:
        log.error("job_prepare_failed", job_id=job_id, error_type=type(e).__name__)
        # Only our own errors have messages written for users; others could carry a secret.
        detail = e.message if isinstance(e, AppError) else "The job's credentials could not be prepared."
        now = m.now()
        with tenant_session(org_id) as db:
            _finish(db, _own(db, m.TestJob, job_id, org_id), JobResult(
                lease_id=lease_id, ok=False, failure_classification=FailureClassification.ENVIRONMENT_FAILURE,
                error=detail, started_at=now, finished_at=now))
        _wake(job_id, org_id)
        return None


def _envelope(job: m.TestJob) -> Job:
    return Job.model_validate({k: v for k, v in job.payload.items() if not k.startswith("_")} | {"attempt": job.attempt})


def _resolve_source(db: Session, job: m.TestJob, envelope: Job) -> None:
    source = envelope.input.get("source")
    if not source:
        return
    if repository_id := job.payload.get("_repository_id"):
        from ..integrations.service import repository_source

        fresh = repository_source(db, repository_id, commit_sha=source.get("commit_sha"), branch=source.get("branch"))
        source["token"] = fresh.token
    elif sealed := job.payload.get("_token"):
        source["token"] = decrypt(job.organization_id, f"job:{job.id}", sealed)


def _leased(db: Session, c: ExecutionClaims, *, lock: bool = False) -> m.TestJob:
    stmt = select(m.TestJob).where(m.TestJob.id == c.job_id, m.TestJob.organization_id == c.org_id)
    job = db.scalar(stmt.with_for_update() if lock else stmt)
    if job is None or job.lease_id != c.lease_id:
        raise Conflict("This lease is no longer valid. Stop the job.", code="lease_lost")
    return job


def heartbeat(c: ExecutionClaims) -> HeartbeatReply:
    with tenant_session(c.org_id) as db:
        job = _leased(db, c, lock=True)
        run = db.get(m.TestRun, job.run_id) if job.run_id else None
        held = live.held(job.id) and m.now() < c.deadline + GIVE_BACK
        paused = bool(run and run.pause_requested) or held
        cancel = (job.status != JobStatus.LEASED or bool(run and run.cancel_requested)
                  or (m.now() > c.deadline and not paused))
        if job.status == JobStatus.LEASED:
            job.lease_expires_at = m.now() + timedelta(seconds=LEASE_SECONDS)
        return HeartbeatReply(cancel=cancel, pause=paused and not cancel, lease_expires_at=job.lease_expires_at or m.now(),
                              watch=bool(run) and live.watched(run.id))


def live_exchange(c: ExecutionClaims, frame: LiveFrame) -> LiveReply:
    with tenant_session(c.org_id) as db:
        job = _leased(db, c)
        if job.status != JobStatus.LEASED or not job.run_id:
            return LiveReply(watch=False, held=False)
        run_id, operation = job.run_id, job.operation
    reply = live.exchange(run_id, c.job_id, operation, frame)
    return reply if m.now() < c.deadline + GIVE_BACK else reply.model_copy(update={"held": False, "inputs": []})


def record_events(c: ExecutionClaims, events: list[JobEvent]) -> None:
    from ..test_runs.service import emit

    with tenant_session(c.org_id) as db:
        job = _leased(db, c)
        if job.run_id:
            for e in events[:500]:
                emit(db, job.run_id, e.type, e.message[:4000], e.data, job_id=job.id, at=e.at)


# ---------------------------------------------------------------- completion
def complete(c: ExecutionClaims, result: JobResult) -> str:
    """Idempotent on the lease. Returns the job's status."""
    if result.lease_id != c.lease_id:
        raise Conflict("The result belongs to another lease.", code="lease_lost")
    with tenant_session(c.org_id) as db:
        job = _leased(db, c, lock=True)
        if job.status in TERMINAL_JOB:
            if job.status == JobStatus.CANCELLED and job.result is None:
                job.result = result.model_dump(mode="json")
                _meter(db, job, result)
            return job.status
        _finish(db, job, _checked(db, job, result))
        status = job.status
    live.forget(c.run_id, c.job_id)
    _wake(c.job_id, c.org_id)
    return status


def _checked(db: Session, job: m.TestJob, r: JobResult) -> JobResult:
    """A worker is not trusted: its output must fit the contract and cite only its own evidence."""
    own = set(db.scalars(select(m.EvidenceAsset.id).where(m.EvidenceAsset.job_id == job.id)))
    r = r.model_copy(update={"evidence_ids": [e for e in r.evidence_ids if e in own]})
    if not r.ok:
        return r
    try:
        if job.operation in SCENARIO_OPERATIONS:
            s = ScenarioResult.model_validate(r.output)
            # A pass has to be backed by at least one evaluated assertion and no failed one.
            verdicts = [a.passed for a in s.assertions]
            if s.status == ExecutionResultStatus.PASSED and (False in verdicts or True not in verdicts):
                raise ValueError("reported a pass that its assertions do not support")
        elif job.operation == Operation.REPAIR_VERIFY:
            RepairVerifyResult.model_validate(r.output)
        elif job.operation == Operation.LOGIC_STATEFUL:
            StatefulResult.model_validate(r.output)
        elif job.operation in (Operation.BROWSER_DISCOVER, Operation.MOBILE_DISCOVER, Operation.DESKTOP_DISCOVER,
                               Operation.REPOSITORY_ANALYZE):
            if r.output.get("bundle_evidence_id") not in own:
                raise ValueError("did not upload its bundle")
        elif job.operation in (Operation.DATABASE_CHECK, Operation.PERFORMANCE_LOAD, Operation.SECURITY_SCAN):
            from ..checks.service import checked_output

            checked_output(r.output)
    except (ValidationError, ValueError) as e:
        log.warning("worker_output_rejected", job_id=job.id, error=str(e)[:500])
        reason = "had an invalid format" if isinstance(e, ValidationError) else str(e)
        return r.model_copy(update={"ok": False, "output": {}, "retryable": False,
                                    "error": f"The worker's result was rejected: it {reason}.",
                                    "failure_classification": FailureClassification.INFRASTRUCTURE_FAILURE})
    return r


def _finish(db: Session, job: m.TestJob, r: JobResult) -> None:
    """Move a leased job on: completed, back to the queue, failed or dead."""
    cancelled = r.failure_classification == FailureClassification.CANCELLED
    _meter(db, job, r)
    if not r.ok and not cancelled and r.retryable and job.attempt < job.max_attempts:
        _requeue(db, job, r.error or "The worker reported a temporary fault.")
        return
    if r.ok:
        job.status = JobStatus.COMPLETED
    elif cancelled:
        job.status = JobStatus.CANCELLED
    else:
        job.status = JobStatus.DEAD if r.retryable else JobStatus.FAILED
    job.result = r.model_dump(mode="json")
    job.finished_at = m.now()
    job.lease_expires_at = None
    metrics.after_commit(db, metrics.JOBS.labels(job.operation, str(job.status)).inc)
    _apply(db, job, r)
    from ..test_runs.service import emit

    if job.run_id:
        emit(db, job.run_id, "job.finished", f"{job.operation}: {job.status}", {"error": r.error} if r.error else {},
             job_id=job.id)


def _requeue(db: Session, job: m.TestJob, reason: str) -> None:
    job.status = JobStatus.QUEUED
    job.available_at = m.now() + timedelta(seconds=min(60, 2 ** job.attempt))
    job.lease_id = job.lease_expires_at = None
    db.execute(update(m.ScenarioExecution).where(m.ScenarioExecution.job_id == job.id).values(status="queued"))
    from ..test_runs.service import emit

    if job.run_id:
        emit(db, job.run_id, "job.retry", f"{job.operation}: attempt {job.attempt} of {job.max_attempts} did not finish. "
             f"Retrying. {reason}"[:4000], {}, job_id=job.id)


def _meter(db: Session, job: m.TestJob, r: JobResult) -> None:
    if r.failure_classification == FailureClassification.INFRASTRUCTURE_FAILURE:
        return  # our fault, not the customer's bill
    from ..usage.service import record_usage

    for meter, quantity in r.usage.items():
        if meter in METERS and math.isfinite(quantity) and quantity > 0:
            record_usage(db, organization_id=job.organization_id, project_id=job.project_id, run_id=job.run_id,
                         meter=meter, quantity=quantity, idempotency_key=f"{job.id}:{r.lease_id}:{meter}")


def _apply(db: Session, job: m.TestJob, r: JobResult) -> None:
    if job.operation in SCENARIO_OPERATIONS:
        ex = db.scalar(select(m.ScenarioExecution).where(m.ScenarioExecution.job_id == job.id))
        if ex is None:
            return
        ex.finished_at = m.now()
        if r.ok:
            s = ScenarioResult.model_validate(r.output)
            ex.status, ex.failure_classification, ex.result = s.status, s.failure_classification, r.output
        else:
            ex.status = (ExecutionResultStatus.CANCELLED if job.status == JobStatus.CANCELLED
                         else ExecutionResultStatus.BLOCKED)
            ex.failure_classification = r.failure_classification or FailureClassification.INFRASTRUCTURE_FAILURE
            ex.result = {"status": ex.status, "failure_classification": ex.failure_classification,
                         "summary": r.error or "The job did not finish."}
    elif job.operation == Operation.REPAIR_VERIFY:
        fix = db.scalar(select(m.RepairExecution).where(m.RepairExecution.job_id == job.id))
        if fix:
            from ..repair.service import on_verify_finished

            out = RepairVerifyResult.model_validate(r.output) if r.ok else RepairVerifyResult(
                patch_applied=False, error=r.error or "The verification job did not finish.")
            on_verify_finished(db, fix.proposal_id, out)
    elif job.operation == Operation.CONNECTION_CHECK:
        from ..environments.service import apply_connection_result

        apply_connection_result(db, job)


def _wake(job_id: str, org_id: str) -> None:
    from ...workflows.client import signal_run

    with tenant_session(org_id) as db:
        run_id = db.scalar(select(m.TestJob.run_id).where(m.TestJob.id == job_id))
    if run_id:
        signal_run(run_id, "job_finished", job_id)


# ---------------------------------------------------------------- expiry and cancellation
def reap(db: Session, jobs: list[m.TestJob], now: datetime | None = None) -> None:
    """Requeue or bury jobs whose worker went silent, and give up on jobs nobody picked up."""
    now = now or m.now()
    for job in jobs:
        if job.status == JobStatus.LEASED and job.lease_expires_at and job.lease_expires_at < now:
            metrics.after_commit(db, metrics.LEASE_EXPIRED.labels(job.operation).inc)
            _finish(db, job, _lost(job, now, "The worker stopped responding.", retryable=True))
        elif job.status == JobStatus.QUEUED and job.available_at + QUEUE_PATIENCE < now:
            where = "the local agent" if job.agent_id else "a worker"
            _finish(db, job, _lost(job, now, f"Waited 30 minutes, but {where} did not pick up this job.", retryable=False))


def _lost(job: m.TestJob, now: datetime, error: str, *, retryable: bool) -> JobResult:
    return JobResult(lease_id=job.lease_id or "", ok=False, error=error, retryable=retryable, started_at=now,
                     finished_at=now, failure_classification=FailureClassification.INFRASTRUCTURE_FAILURE)


@dataclass
class JobStates:
    terminal: dict[str, str] = field(default_factory=dict)
    pending: list[str] = field(default_factory=list)


def refresh(db: Session, job_ids: list[str]) -> JobStates:
    """Reap, then report which of these jobs have ended."""
    jobs = list(db.scalars(select(m.TestJob).where(m.TestJob.id.in_(job_ids), m.TestJob.status.not_in(TERMINAL_JOB))
                           .order_by(m.TestJob.id).with_for_update(skip_locked=True)))
    paused = {r.id for r in db.scalars(select(m.TestRun).where(m.TestRun.id.in_({j.run_id for j in jobs if j.run_id}),
                                                               m.TestRun.pause_requested))}
    reap(db, [j for j in jobs if j.run_id not in paused])
    db.flush()
    out = JobStates()
    for id_, status in db.execute(select(m.TestJob.id, m.TestJob.status).where(m.TestJob.id.in_(job_ids))):
        if status in TERMINAL_JOB:
            out.terminal[id_] = status
        else:
            out.pending.append(id_)
    return out


def cancel_for_run(db: Session, run_id: str) -> int:
    """Queued jobs never start. Leased ones learn of it at their next heartbeat, within HEARTBEAT_SECONDS."""
    jobs = list(db.scalars(select(m.TestJob).where(m.TestJob.run_id == run_id, m.TestJob.status.not_in(TERMINAL_JOB))
                           .order_by(m.TestJob.id).with_for_update()))
    for job in jobs:
        job.status = JobStatus.CANCELLED
        job.finished_at = m.now()
        metrics.after_commit(db, metrics.JOBS.labels(job.operation, "cancelled").inc)
    db.execute(update(m.ScenarioExecution).where(
        m.ScenarioExecution.run_id == run_id, m.ScenarioExecution.status.in_(["queued", "running"]),
    ).values(status=ExecutionResultStatus.CANCELLED, failure_classification=FailureClassification.CANCELLED,
             finished_at=m.now()))
    return len(jobs)


def reap_jobs_without_run() -> int:
    """Connection checks and repair verifications have no workflow watching them."""
    now = m.now()
    with system_session() as db:
        ids = db.execute(select(m.TestJob.organization_id, m.TestJob.id).where(
            m.TestJob.run_id.is_(None),
            or_((m.TestJob.status == JobStatus.LEASED) & (m.TestJob.lease_expires_at < now),
                (m.TestJob.status == JobStatus.QUEUED) & (m.TestJob.available_at < now - QUEUE_PATIENCE)),
        ).limit(200)).all()
    for org_id, id_ in ids:
        with tenant_session(org_id) as db:
            refresh(db, [id_])
    return len(ids)
