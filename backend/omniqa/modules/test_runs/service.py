"""Run lifecycle: creation, approval, state changes and the live event timeline."""

from datetime import datetime
from typing import Any

import structlog
from omniqa_contracts.enums import TERMINAL_RUN, RunStatus
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session
from temporalio.service import RPCError

from ...core.errors import AppError, Conflict, Invalid, NotFound
from ...core.events import publish
from ...db import models as m

log = structlog.get_logger()
KINDS = {"full", "discovery", "regression", "targeted", "verify"}
TRIGGERS = {"manual", "api", "schedule", "commit", "pull_request"}

_PROJECT_STATE = {
    RunStatus.ANALYZING: "discovering", RunStatus.DISCOVERING: "discovering", RunStatus.PLANNING: "planning",
    RunStatus.RUNNING: "running", RunStatus.INVESTIGATING: "investigating", RunStatus.COMPLETED: "completed",
    RunStatus.PARTIAL: "partial", RunStatus.FAILED: "failed", RunStatus.CANCELLED: "cancelled",
}


def sensitive_reasons(env: m.Environment, config: dict[str, Any]) -> list[str]:
    """Why a person with runs:approve_sensitive has to approve this run. Empty = no approval needed."""
    reasons = []
    if env.is_production:
        reasons.append("It runs against a production environment.")
    if config.get("allow_destructive") and not env.allow_destructive:
        reasons.append("It may delete or irreversibly change data.")
    if config.get("allow_security_active") and not env.allow_security_active:
        reasons.append("It runs intrusive security tests.")
    return reasons


def create_run(db: Session, *, organization_id: str, project_id: str, environment_id: str, kind: str = "full",
               trigger: str = "manual", config: dict[str, Any] | None = None, repository_id: str | None = None,
               commit_sha: str | None = None, branch: str | None = None, pull_request: int | None = None,
               created_by: str | None = None, idempotency_key: str | None = None) -> m.TestRun:
    """The caller commits, then calls start_workflow. A run that needs approval is not started by it."""
    if kind not in KINDS or trigger not in TRIGGERS:
        raise Invalid("Unknown run kind or trigger")
    key = f"{organization_id}:{idempotency_key}"[:120] if idempotency_key else None
    if key:
        # Serialises two requests with the same key, so the second finds the first one's row.
        db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
        existing = db.scalar(select(m.TestRun).where(m.TestRun.idempotency_key == key))
        if existing:
            return existing
    project = db.scalar(select(m.Project).where(m.Project.id == project_id, m.Project.organization_id == organization_id))
    env = db.scalar(select(m.Environment).where(m.Environment.id == environment_id,
                                                m.Environment.project_id == project_id))
    if project is None or env is None:
        raise NotFound("Project or environment not found")
    if project.archived_at:
        raise Conflict("This project is archived.")
    config = dict(config or {})
    if repository_id:
        repo = db.get(m.Repository, repository_id)
        if repo is None or repo.project_id != project_id:
            raise NotFound("Repository not found")
    elif not config.get("skip_repository"):
        repo = db.scalar(select(m.Repository).where(m.Repository.project_id == project_id).order_by(m.Repository.id))
        repository_id = repo.id if repo else None
    if kind == "targeted" and not config.get("scenario_ids"):
        raise Invalid("A targeted run needs scenario_ids.")

    from ..usage.service import check_run_allowed

    check_run_allowed(db, organization_id=organization_id, project_id=project_id)
    reasons = sensitive_reasons(env, config)
    run = m.TestRun(
        organization_id=organization_id, project_id=project_id, environment_id=environment_id, repository_id=repository_id,
        kind=kind, trigger=trigger, config=config | {"approval_reasons": reasons}, commit_sha=commit_sha, branch=branch,
        pull_request=pull_request, application_version=config.get("application_version") or commit_sha,
        created_by=created_by, idempotency_key=key, status=RunStatus.QUEUED,
        status_detail="Waiting for approval." if reasons else "",
    )
    db.add(run)
    db.flush()
    emit(db, run.id, "run.created", "Run created.", {"kind": kind, "trigger": trigger})
    return run


def needs_approval(run: m.TestRun) -> bool:
    return bool(run.config.get("approval_reasons")) and not run.approved_by


def approve(db: Session, run: m.TestRun, user_id: str | None) -> None:
    if run.status != RunStatus.QUEUED or not needs_approval(run):
        raise Conflict("This run is not waiting for approval.")
    if not user_id:
        raise Invalid("A person has to approve this run.")
    run.approved_by = user_id
    run.status_detail = ""
    emit(db, run.id, "run.approved", "Run approved.")


def start_workflow(run: m.TestRun) -> None:
    """Call after commit. If Temporal is down the run stays queued and the maintenance workflow starts it later."""
    if needs_approval(run) or run.status in TERMINAL_RUN:
        return
    from ...workflows.client import start_run

    try:
        start_run(run.organization_id, run.id)
    except (AppError, RPCError) as e:
        log.error("run_start_deferred", run_id=run.id, error=str(e))


def set_status(db: Session, run: m.TestRun, status: RunStatus, detail: str = "") -> None:
    """A finished run never changes state again."""
    if run.status in TERMINAL_RUN or (run.status == status and run.status_detail == detail):
        return
    run.status, run.status_detail = status, detail
    if status in TERMINAL_RUN:
        run.finished_at = m.now()
        run.pause_requested = False
    if status in _PROJECT_STATE:
        project = db.get(m.Project, run.project_id)
        project.state = _PROJECT_STATE[status]
    emit(db, run.id, "run.status", detail or f"Run is {status}.", {"status": status})


def pause(db: Session, run: m.TestRun) -> None:
    if run.status in TERMINAL_RUN or run.cancel_requested:
        raise Conflict("This run has already ended.")
    if not run.pause_requested:
        run.pause_requested = True
        emit(db, run.id, "run.paused", "Paused. Running steps stop at the next safe point.")


def resume(db: Session, run: m.TestRun) -> None:
    if run.status in TERMINAL_RUN or not run.pause_requested:
        raise Conflict("This run is not paused.")
    run.pause_requested = False
    # Time spent paused must not count as time without a worker or a missed heartbeat.
    for job in db.scalars(select(m.TestJob).where(m.TestJob.run_id == run.id, m.TestJob.status == "queued")):
        job.available_at = m.now()
    emit(db, run.id, "run.resumed", "Resumed.")


def cancel(db: Session, run: m.TestRun) -> None:
    """Takes effect in the database at once, whether or not the workflow service is reachable."""
    if run.status in TERMINAL_RUN:
        raise Conflict("This run has already ended.")
    from ..jobs.service import cancel_for_run

    never_started = run.started_at is None
    run.cancel_requested = True
    run.pause_requested = False
    cancel_for_run(db, run.id)
    if never_started:
        set_status(db, run, RunStatus.CANCELLED, "Cancelled before it started.")
    else:
        emit(db, run.id, "run.cancelling", "Cancelling. Workers are being stopped.")


# ---------------------------------------------------------------- events
def emit(db: Session, run_id: str, type: str, message: str, data: dict[str, Any] | None = None, *,
         job_id: str | None = None, at: datetime | None = None) -> None:
    """Add to the run's timeline and wake live listeners once the transaction commits. Emit last in a transaction:
    it holds a per-run lock until commit, so ids become visible in order and a listener resuming from
    Last-Event-ID cannot miss one."""
    org_id = db.info.get("org_id") or db.scalar(select(m.TestRun.organization_id).where(m.TestRun.id == run_id))
    db.flush()
    db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(run_id, 1))))
    db.add(m.ExecutionEvent(organization_id=org_id, run_id=run_id, job_id=job_id, type=type[:60], message=message,
                            data=data or {}, at=at or m.now()))
    db.flush()
    woken: set[str] = db.info.setdefault("wake_runs", set())
    if not db.info.get("wake_hook"):
        db.info["wake_hook"] = True

        @event.listens_for(db, "after_commit")
        def _publish(_db):
            while woken:
                id_ = woken.pop()
                publish(org_id, id_, {"run_id": id_})

        @event.listens_for(db, "after_rollback")
        def _forget(_db):
            woken.clear()

    woken.add(run_id)
