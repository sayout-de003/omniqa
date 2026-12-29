"""Database checks, load tests and repository scans: who may run them, with what, and what becomes of the results."""

import hashlib
import json
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from omniqa_contracts.discovery import Observation
from omniqa_contracts.enums import JobStatus, Operation
from omniqa_contracts.protocol import DatabaseCheckInput, LoadInput, LoadLimits, SecurityScanInput
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.crypto import decrypt, encrypt
from ...core.errors import AppError, Conflict, Forbidden, Invalid, LimitExceeded, NotFound
from ...core.ids import new_id
from ...db import models as m
from ..environments import ownership
from .schemas import NAMES, LoadSettings

CHECKS = tuple(NAMES)
OPERATION = {"database": Operation.DATABASE_CHECK, "load": Operation.PERFORMANCE_LOAD,
             "rules": Operation.SECURITY_SCAN, "dependencies": Operation.SECURITY_SCAN}
OPERATIONS = set(OPERATION.values())
SCHEMES = {"postgresql": "postgresql", "postgres": "postgresql", "mysql": "mysql", "mariadb": "mysql", "sqlite": "sqlite"}
SSL_MODES = {"disable", "require", "verify-full"}
OSV_HOST = "api.osv.dev"
MAX_MODELS = 300
MAX_OBSERVATIONS = 500
_FIELD_KEYS = ("name", "type", "nullable", "null", "unique", "primary_key", "foreign_key")


# ---------------------------------------------------------------- settings
def settings_of(db: Session, project: m.Project) -> m.CheckSettings:
    """The stored settings, or unsaved defaults: nothing enabled and nothing shared."""
    return db.scalar(select(m.CheckSettings).where(m.CheckSettings.project_id == project.id)) or m.CheckSettings(
        organization_id=project.organization_id, project_id=project.id, enabled=[], share_dependencies=False, load={})


def load_settings(row: m.CheckSettings) -> LoadSettings:
    return LoadSettings.model_validate(row.load)


# ---------------------------------------------------------------- database connections
def check_dsn(url: str, *, via_agent: bool) -> str:
    """Returns the engine. No message quotes the input, because it holds a password."""
    from ..environments.service import looks_private

    try:
        u = urlsplit(url.strip())
        host, _port = u.hostname, u.port
        options = dict(parse_qsl(u.query, keep_blank_values=True, strict_parsing=bool(u.query)))
    except ValueError:
        raise Invalid("This is not a valid connection string.") from None
    engine = SCHEMES.get(u.scheme.split("+")[0].lower())
    if engine is None:
        raise Invalid("Use a connection string that starts with postgresql://, mysql:// or sqlite://.")
    if engine == "sqlite":
        if host or not u.path.startswith("//"):
            raise Invalid("Use the full path of the SQLite file, as in sqlite:////srv/app/data.db.")
        if options:
            raise Invalid("SQLite connection strings take no options.")
        if not via_agent:
            raise Invalid("A SQLite file can only be read by a local agent. Connect one to this environment.",
                          code="agent_required")
        return engine
    if not host or not u.path.strip("/") or "/" in u.path.strip("/"):
        raise Invalid("Add the host and the database name to the connection string.")
    if set(options) - {"sslmode"} or options.get("sslmode", "require") not in SSL_MODES:
        raise Invalid("The only option is sslmode, with disable, require or verify-full.")
    if unquote(host).startswith("/") or "," in host:
        raise Invalid("Use one host name, not a socket or a list.")
    if not via_agent:
        if looks_private(host):
            raise Invalid("This database is not on the public internet. Connect a local agent to this environment.",
                          code="private_address")
        if options.get("sslmode") == "disable":
            raise Invalid("A database on the internet needs an encrypted connection.")
    return engine


def put_connection(db: Session, env: m.Environment, url: str, tables: list[str], row_limit: int) -> m.DatabaseConnection:
    engine = check_dsn(url, via_agent=bool(env.agent_id))
    row = connection(db, env.id)
    if row is None:
        row = m.DatabaseConnection(id=new_id("dbc"), organization_id=env.organization_id, environment_id=env.id)
        db.add(row)
    row.engine, row.tables, row.row_limit = engine, tables, row_limit
    row.secret = encrypt(env.organization_id, f"database:{row.id}", url.strip())
    db.flush()
    return row


def connection(db: Session, environment_id: str | None) -> m.DatabaseConnection | None:
    return db.scalar(select(m.DatabaseConnection).where(m.DatabaseConnection.environment_id == environment_id))


def job_secrets(db: Session, job: m.TestJob) -> dict[str, str]:
    """Called at lease time. Only a database check has a secret; the access is audited."""
    if job.operation != Operation.DATABASE_CHECK:
        return {}
    row = connection(db, job.environment_id)
    if row is None:
        raise NotFound("The database connection of this environment was removed.", code="database_missing")
    url = decrypt(row.organization_id, f"database:{row.id}", row.secret)
    # The environment may have lost its agent since the connection was stored.
    check_dsn(url, via_agent=job.agent_id is not None)
    db.add(m.AuditEvent(organization_id=row.organization_id, actor_type="system", actor_id="jobs",
                        action="credential.accessed", target_type="database_connection", target_id=row.id,
                        data={"environment_id": row.environment_id, "job_id": job.id}))
    return {"database_url": url}


# ---------------------------------------------------------------- load approval
def approval(db: Session, environment_id: str | None) -> m.LoadApproval | None:
    return db.scalar(select(m.LoadApproval).where(m.LoadApproval.environment_id == environment_id))


def _digest(load: LoadSettings, limits: m.LoadApproval) -> str:
    """What a person approved for a production run. Any later change ends that approval."""
    parts = [load.model_dump(mode="json"), limits.max_users, limits.max_requests_per_second, limits.max_seconds]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def approval_for_run(db: Session, project: m.Project, env: m.Environment, kind: str,
                     config: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """(reasons to show the approver, config to store with the run). Only production asks again for each run."""
    if not env.is_production or "load" not in selected(settings_of(db, project), kind, config):
        return [], {"load_digest": None}
    limits, load = approval(db, env.id), load_settings(settings_of(db, project))
    if limits is None:
        return [], {"load_digest": None}
    paths = ", ".join(f"{r.method} {r.path[:80]}" for r in load.requests[:5])
    more = f" and {len(load.requests) - 5} more" if len(load.requests) > 5 else ""
    return ([f"It runs a load test ({load.profile}) with up to {load.users} users for {load.seconds} seconds, at most "
             f"{limits.max_requests_per_second:g} requests per second: {paths}{more}."],
            {"load_digest": _digest(load, limits)})


def load_limits(db: Session, env: m.Environment | None, run: m.TestRun | None, base_url: str) -> LoadLimits:
    """The limits that apply now. Asked when the job is created and again when a worker takes it."""
    row = approval(db, env.id) if env else None
    if row is None:
        raise Forbidden("Load tests are not approved for this environment.", code="load_not_approved")
    if row.base_url != env.base_url or base_url != env.base_url:
        raise Forbidden("The environment's address changed after load tests were approved. Approve them again.",
                        code="load_not_approved")
    if env.is_production:
        project = db.get_one(m.Project, env.project_id)
        if run is None or not run.approved_by:
            raise Forbidden("A load test on production needs an approved run.", code="load_not_approved")
        if run.config.get("load_digest") != _digest(load_settings(settings_of(db, project)), row):
            raise Forbidden("The load test changed after this run was approved. Start and approve a new run.",
                            code="load_not_approved")
    return LoadLimits(max_users=row.max_users, max_requests_per_second=row.max_requests_per_second,
                      max_seconds=row.max_seconds)


def stop_load_tests(db: Session, environment_id: str) -> int:
    """The emergency stop. A running worker learns of it at its next heartbeat, within about a second."""
    jobs = list(db.scalars(select(m.TestJob).where(
        m.TestJob.environment_id == environment_id, m.TestJob.operation == Operation.PERFORMANCE_LOAD,
        m.TestJob.status.in_([JobStatus.QUEUED, JobStatus.LEASED])).with_for_update()))
    for job in jobs:
        job.status, job.finished_at = JobStatus.CANCELLED, m.now()
    return len(jobs)


# ---------------------------------------------------------------- planning
def selected(settings: m.CheckSettings, kind: str, config: dict[str, Any]) -> list[str]:
    """A run may name its checks. Otherwise full and regression runs use the project's choice."""
    wanted = config.get("checks")
    if wanted is None:
        wanted = settings.enabled if kind in ("full", "regression") else []
    return [c for c in CHECKS if c in wanted]


def _repository(db: Session, project: m.Project, run: m.TestRun | None) -> m.Repository:
    if run is not None:
        repo = db.get(m.Repository, run.repository_id) if run.repository_id else None
    else:
        repo = db.scalar(select(m.Repository).where(m.Repository.project_id == project.id).order_by(m.Repository.id))
    if repo is None:
        raise Conflict("Connect a repository first.", code="repository_missing")
    return repo


def _agent_can(db: Session, agent_id: str | None, operation: Operation, hint: str) -> None:
    agent = db.get(m.WorkerAgent, agent_id) if agent_id else None
    if agent and agent.revoked_at:
        raise Conflict("The local agent was revoked.")
    if agent and agent.last_seen_at and operation not in agent.operations:
        raise Conflict(f"The local agent does not offer this check. {hint}", code="agent_operation")


def ensure_ready(db: Session, project: m.Project, env: m.Environment, run: m.TestRun | None, check: str) -> None:
    """Raises an error whose message says what is missing."""
    if check == "database":
        if connection(db, env.id) is None:
            raise Conflict("Add a database connection to this environment first.", code="database_missing")
        _agent_can(db, env.agent_id, Operation.DATABASE_CHECK, "Start it with --database.")
    elif check == "load":
        _load_ready(db, project, env, run)
    else:
        if check == "dependencies" and not settings_of(db, project).share_dependencies:
            raise Forbidden("Allow sending package names to api.osv.dev in the project's check settings first.",
                            code="dependency_sharing_off")
        _agent_can(db, _repository(db, project, run).agent_id, Operation.SECURITY_SCAN, "Update it.")


def _load_ready(db: Session, project: m.Project, env: m.Environment, run: m.TestRun | None) -> None:
    from ..jobs.service import effective_permissions
    from ..usage.service import remaining_budget

    if not env.base_url:
        raise Conflict("The environment has no URL.")
    load = load_settings(settings_of(db, project))
    ownership.need(env, "Load tests")
    # Without a run this is a preview, and a production run is approved later.
    row = approval(db, env.id)
    if run is not None or not env.is_production or row is None or row.base_url != env.base_url:
        limits = load_limits(db, env, run, env.base_url)
    else:
        limits = LoadLimits(max_users=row.max_users, max_requests_per_second=row.max_requests_per_second,
                            max_seconds=row.max_seconds)
    if load.users > limits.max_users or load.seconds > limits.max_seconds:
        raise Forbidden(f"The load test asks for {load.users} users and {load.seconds} seconds. The approval allows "
                        f"{limits.max_users} users and {limits.max_seconds} seconds.", code="load_over_limit")
    if load.thresholds.min_rps and load.thresholds.min_rps > limits.max_requests_per_second:
        raise Conflict("The wanted requests per second are above the approved maximum, so they cannot be reached.",
                       code="load_over_limit")
    methods = {r.method for r in load.requests}
    if methods - {"GET"} and project.autonomy == "observe":
        raise Forbidden("This project is in Observe mode, so a load test can only send GET requests.")
    if "DELETE" in methods and not effective_permissions(env, run)[0]:
        raise Forbidden("The load test deletes data, which is not allowed for this environment.")
    left = remaining_budget(db, organization_id=project.organization_id, project_id=project.id)["load_requests"]
    if left is not None and left < 1:
        raise LimitExceeded("This month's budget of load-test requests is used up.")
    _agent_can(db, env.agent_id, Operation.PERFORMANCE_LOAD, "Update it.")


def expected_models(db: Session, project_id: str) -> list[dict[str, Any]]:
    """Models of the newest repository analysis, cut down to what the database check compares."""
    from ..knowledge_graph.service import latest_bundle

    found = latest_bundle(db, project_id)
    if found is None:
        return []
    return [{"name": x.name, "table": x.table, "path": x.ref.path, "line": x.ref.line_start,
             "fields": [{k: f[k] for k in _FIELD_KEYS if k in f} for f in x.fields if f.get("name")]}
            for x in found[1].models[:MAX_MODELS] if x.fields]


def _enqueue(db: Session, run: m.TestRun, project: m.Project, env: m.Environment, checks: list[str]) -> m.TestJob:
    from ..jobs import service as jobs

    common: dict[str, Any] = {
        "organization_id": run.organization_id, "project_id": run.project_id, "run_id": run.id,
        "operation": OPERATION[checks[0]], "idempotency_key": f"{run.id}:check:{OPERATION[checks[0]]}"}
    if checks == ["database"]:
        row = connection(db, env.id)
        job = jobs.enqueue(db, **common, environment_id=env.id, input=DatabaseCheckInput(
            engine=row.engine, tables=row.tables, row_limit=row.row_limit,
            expected_models=expected_models(db, project.id)))
    elif checks == ["load"]:
        load = load_settings(settings_of(db, project))
        job = jobs.enqueue(db, **common, environment_id=env.id, account_roles=[load.role] if load.role else [],
                           input=LoadInput(base_url=env.base_url, profile=load.profile, requests=load.requests,
                                           role=load.role, users=load.users, seconds=load.seconds,
                                           thresholds=load.thresholds.model_dump(exclude_none=True)))
        job.max_attempts = 1  # a second attempt would send the traffic again
    else:
        from ..integrations.service import repository_source

        repo = _repository(db, project, run)
        source = repository_source(db, repo.id, commit_sha=run.commit_sha, branch=run.branch or repo.default_branch)
        job = jobs.enqueue(db, **common, environment_id=None, agent_id=repo.agent_id, repository_id=repo.id,
                           input=SecurityScanInput(source=source, checks=checks))
    db.flush()
    return job


def plan_checks(db: Session, run: m.TestRun, *, load: bool = False) -> list[str]:
    """Queue the run's checks and return the job ids. `load` selects the load test, which has to run on its own after
    everything else: its traffic would disturb the other tests. A check that cannot run is recorded with the reason."""
    from ..test_runs.service import emit

    project, env = db.get_one(m.Project, run.project_id), db.get_one(m.Environment, run.environment_id)
    ready: dict[Operation, list[str]] = {}
    state = dict(run.summary.get("checks") or {})
    skipped = []
    for check in selected(settings_of(db, project), run.kind, run.config):
        if (check == "load") != load:
            continue
        try:
            ensure_ready(db, project, env, run, check)
            ready.setdefault(OPERATION[check], []).append(check)
        except AppError as e:
            state[check] = {"status": "skipped", "reason": e.message}
            skipped.append((check, e.message))
    ids = []
    for checks in ready.values():
        try:
            job = _enqueue(db, run, project, env, checks)
        except AppError as e:  # for example, the repository connection was removed
            for check in checks:
                state[check] = {"status": "skipped", "reason": e.message}
                skipped.append((check, e.message))
            continue
        ids.append(job.id)
        for check in checks:
            state.setdefault(check, {"status": "queued", "reason": "", "job_id": job.id})
    run.summary = {**run.summary, "checks": state}
    for check, reason in skipped:
        emit(db, run.id, "check.skipped", f"{NAMES[check][0]} did not run. {reason}", {"check": check})
    return ids


# ---------------------------------------------------------------- results
def checked_output(output: dict[str, Any]) -> None:
    """Raises ValueError when a worker's output does not fit. Used by the job queue before a result is accepted."""
    observations = output.get("observations")
    if not isinstance(observations, list) or len(observations) > MAX_OBSERVATIONS:
        raise ValueError("had no usable list of observations")
    for o in observations:
        Observation.model_validate(o)
    if not isinstance(output.get("metrics"), dict) or not isinstance(output.get("problems", {}), dict):
        raise ValueError("had no metrics")


def ingest(db: Session, run: m.TestRun, job: m.TestJob) -> None:
    """Turn a finished check job into findings and a result per check. Safe to repeat."""
    from ..defect_intelligence.service import process_observations

    state = dict(run.summary.get("checks") or {})
    mine = [c for c, s in state.items() if s.get("job_id") == job.id]
    result = job.result or {}
    if job.status != JobStatus.COMPLETED:
        for check in mine:
            state[check] = {"status": "failed", "job_id": job.id, "reason": result.get("error") or f"The job was {job.status}."}
    else:
        output = result["output"]
        found = [Observation.model_validate(o) for o in output["observations"]]
        process_observations(db, run.id, found)
        for check in mine:
            problem = output.get("problems", {}).get(check)
            state[check] = {
                "status": "partial" if problem else "completed", "reason": problem or "", "job_id": job.id,
                "findings": sum(o.data.get("check") == check for o in found),
                "metrics": output["metrics"].get(check) or {}, "evidence_ids": result.get("evidence_ids", [])}
    run.summary = {**run.summary, "checks": state}


def problems(run: m.TestRun) -> list[str]:
    """What kept this run's checks from being complete."""
    return [f"{NAMES[c][0]}: {s.get('reason') or 'It did not finish.'}"
            for c, s in (run.summary.get("checks") or {}).items() if s["status"] != "completed"]


def finished(run: m.TestRun) -> int:
    return sum(s["status"] in ("completed", "partial") for s in (run.summary.get("checks") or {}).values())
