"""Database side of QARunWorkflow. Every activity is idempotent, because Temporal may run it again."""

import json
import time
from collections.abc import Callable
from functools import wraps
from typing import Any

import structlog
from omniqa_contracts.discovery import AnalysisBundle, DiscoveryBundle, Observation
from omniqa_contracts.enums import (
    TERMINAL_RUN,
    EvidenceType,
    ExecutionResultStatus,
    FailureClassification,
    Operation,
    RunStatus,
)
from omniqa_contracts.protocol import (
    AnalyzeRepositoryInput,
    AuditInput,
    DesktopDiscoverInput,
    DiscoverInput,
    ExecuteScenarioInput,
    MobileDiscoverInput,
    MobileScenarioInput,
)
from omniqa_contracts.scenario import ScenarioSpec, Target, http_requests
from sqlalchemy import select
from sqlalchemy.orm import Session
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ..core.errors import AppError, Conflict, LimitExceeded, Unavailable
from ..core.tenancy import system_session, tenant_session
from ..db import models as m
from ..modules.environments import ownership
from ..modules.evidence.service import purge_expired, read_bytes
from ..modules.jobs import service as jobs
from ..modules.mobile import service as mobile
from ..modules.test_runs import exploration
from ..modules.test_runs import service as runs

log = structlog.get_logger()
OPERATION = {"browser": Operation.BROWSER_EXECUTE_SCENARIO, "api": Operation.API_EXECUTE_SCENARIO,
             "desktop": Operation.DESKTOP_EXECUTE_SCENARIO, "android": Operation.MOBILE_EXECUTE_SCENARIO,
             "ios": Operation.MOBILE_EXECUTE_SCENARIO}
DEFAULT_PARALLEL = 4
AUDIT_URLS = 12
MAX_STATEFUL = 10  # scenarios that the stateful tests may add to one run


def _errors(fn: Callable) -> Callable:
    """Give Temporal the class name, so that hopeless errors are not retried."""

    @wraps(fn)
    def inner(*args):
        try:
            return fn(*args)
        except AppError as e:
            raise ApplicationError(e.message, type=type(e).__name__) from e

    return inner


def _run(db: Session, run_id: str) -> m.TestRun:
    return db.get_one(m.TestRun, run_id)


def _check_budget(db: Session, run: m.TestRun) -> None:
    """Between steps of a run. Unlike check_run_allowed this ignores the limit on concurrent runs, as this run is one."""
    from ..modules.usage.service import RUN_METERS, remaining_budget

    left = remaining_budget(db, organization_id=run.organization_id, project_id=run.project_id)
    if any(left[x] is not None and left[x] <= 0 for x in RUN_METERS):
        raise LimitExceeded("This month's budget is used up.")


@activity.defn
@_errors
def begin_run(org_id: str, run_id: str) -> dict[str, Any] | None:
    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        if run.status in TERMINAL_RUN or runs.needs_approval(run):
            return None
        project = db.get_one(m.Project, run.project_id)
        run.started_at = run.started_at or m.now()
        parallel = run.config.get("max_parallel") or project.budgets.get("max_parallel") or DEFAULT_PARALLEL
        return {"kind": run.kind, "repository": bool(run.repository_id and run.kind not in ("verify", "checks") and not run.config.get("skip_repository")),
                "parallel": max(1, min(20, int(parallel))), "paused": run.pause_requested,
                "compatibility": bool(run.config.get("compatibility")) and run.kind != "discovery"}


@activity.defn
@_errors
def set_phase(org_id: str, run_id: str, phase: str) -> None:
    with tenant_session(org_id) as db:
        runs.set_status(db, _run(db, run_id), RunStatus(phase))


@activity.defn
@_errors
def job_states(org_id: str, run_id: str, job_ids: list[str]) -> dict[str, Any]:
    with tenant_session(org_id) as db:
        states = jobs.refresh(db, job_ids)
        run = _run(db, run_id)
        return {"terminal": states.terminal, "paused": run.pause_requested,
                "cancelled": run.cancel_requested or run.status == RunStatus.CANCELLED}


@activity.defn
@_errors
def job_error(org_id: str, run_id: str, job_id: str) -> str:
    with tenant_session(org_id) as db:
        job = db.get_one(m.TestJob, job_id)
        return (job.result or {}).get("error") or f"The job ended as {job.status}."


# ---------------------------------------------------------------- analysis and discovery
def _roles(db: Session, run: m.TestRun) -> list[str]:
    if run.config.get("untrusted"):  # a pull request from a fork: no accounts
        return []
    return list(db.scalars(select(m.TestAccount.role).where(m.TestAccount.environment_id == run.environment_id)
                           .order_by(m.TestAccount.role)))


@activity.defn
@_errors
def enqueue_phase(org_id: str, run_id: str, phase: str) -> str | None:
    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        _check_budget(db, run)
        common = {"organization_id": org_id, "project_id": run.project_id, "run_id": run_id,
                  "environment_id": run.environment_id, "idempotency_key": f"{run_id}:{phase}"}
        if phase == "analyzing":
            from ..modules.integrations.service import repository_source

            repo = db.get_one(m.Repository, run.repository_id)
            source = repository_source(db, repo.id, commit_sha=run.commit_sha, branch=run.branch or repo.default_branch)
            job = jobs.enqueue(db, **common | {"environment_id": None}, operation=Operation.REPOSITORY_ANALYZE,
                               input=AnalyzeRepositoryInput(source=source), agent_id=repo.agent_id, repository_id=repo.id)
            return job.id
        env = db.get_one(m.Environment, run.environment_id)
        if mobile.platform_of(db, env):
            if problem := mobile.agent_problem(db, env, Operation.MOBILE_DISCOVER):
                raise Conflict(problem)
            t = mobile.target_for_run(db, run, env)
            return jobs.enqueue(db, **common, operation=Operation.MOBILE_DISCOVER, input=MobileDiscoverInput(
                platform=t.platform, app_id=t.app_id, build_evidence_id=t.evidence_id, device=t.device)).id
        if not env.base_url and env.allowed_apps:
            if problem := mobile.agent_problem(db, env, Operation.DESKTOP_DISCOVER):
                raise Conflict(problem)
            return jobs.enqueue(db, **common, operation=Operation.DESKTOP_DISCOVER,
                                input=DesktopDiscoverInput(app_id=env.allowed_apps[0])).id
        if not env.base_url:
            raise Unavailable("The environment has no URL to explore.")
        roles = _roles(db, run)
        project = db.get_one(m.Project, run.project_id)
        job = jobs.enqueue(db, **common, operation=Operation.BROWSER_DISCOVER, account_roles=roles, input=DiscoverInput(
            base_url=env.base_url, roles=roles, exclude_patterns=project.exclude_patterns, openapi_url=env.openapi_url,
            **exploration.for_job(db, run)))
        return job.id


@activity.defn
@_errors
def ingest_phase(org_id: str, run_id: str, phase: str, job_id: str) -> None:
    from ..modules.defect_intelligence.service import process_observations
    from ..modules.knowledge_graph.service import ingest_analysis, ingest_discovery

    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        bundle_id = db.get_one(m.TestJob, job_id).result["output"]["bundle_evidence_id"]
        raw = read_bytes(db, bundle_id)
        if phase == "discovering":
            bundle = DiscoveryBundle.model_validate_json(raw)
            ingest_discovery(db, run_id, bundle)
            process_observations(db, run_id, bundle.observations)
            for role, ok in bundle.login_ok.items():
                if not ok:
                    runs.emit(db, run_id, "discovery.login_failed", f"Could not sign in as {role}. Check its test account.",
                              {"role": role})
            return
        bundle = AnalysisBundle.model_validate_json(raw)
        snapshot = db.scalar(select(m.RepositorySnapshot).where(m.RepositorySnapshot.bundle_evidence_id == bundle_id))
        if snapshot is None:
            snapshot = m.RepositorySnapshot(
                organization_id=org_id, repository_id=run.repository_id, commit_sha=bundle.commit_sha, branch=bundle.branch,
                bundle_evidence_id=bundle_id, summary={
                    "languages": bundle.languages, "frameworks": bundle.frameworks, "files": len(bundle.files),
                    "symbols": len(bundle.symbols), "routes": len(bundle.routes), "models": len(bundle.models),
                    "tests": len(bundle.tests), "static_issues": len(bundle.static_issues),
                    "unresolved": bundle.unresolved[:200]})
            db.add(snapshot)
            db.flush()
        run.commit_sha = run.commit_sha or bundle.commit_sha
        ingest_analysis(db, run_id, snapshot.id, bundle)


# ---------------------------------------------------------------- planning and execution
@activity.defn
@_errors
def plan(org_id: str, run_id: str, generate: bool) -> list[str]:
    from ..modules.scenarios.service import generate_for_run, select_for_run

    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        created = generate_for_run(db, run_id) if generate else []
        chosen = [] if run.kind == "discovery" else select_for_run(db, run_id)
        run.summary = {**run.summary, "scenarios_generated": len(created)}
        runs.emit(db, run_id, "run.planned", f"{len(chosen)} scenarios selected.", {"generated": len(created)})
        return chosen


def _roles_of(spec: ScenarioSpec) -> set[str | None]:
    """Of every step that signs in, also inside `together`."""
    steps = [s.do for s in [*spec.steps, *spec.cleanup]]
    return {spec.user_role} | {getattr(d, "role", None) for d in steps} | {r.auth_role for d in steps for r in http_requests(d)}


def _policy_block(spec: ScenarioSpec, env: m.Environment, project: m.Project, run: m.TestRun) -> str | None:
    """Checked here and again by the worker. The declared flags are not trusted on their own."""
    methods = {r.method for s in [*spec.steps, *spec.cleanup] for r in http_requests(s.do)}
    mutates = spec.mutates_state or spec.destructive or bool(methods - {"GET", "HEAD", "OPTIONS"})
    destructive_ok, _ = jobs.effective_permissions(env, run)
    if mutates and ownership.autonomy(project, env) == "observe":
        return ("This project is in Observe mode, which does not change application data." if project.autonomy == "observe" else
                f"Nobody has proved that {ownership.site(env)} is yours, so it is only looked at. Add the proof under Connections.")
    if (spec.destructive or "DELETE" in methods) and not destructive_ok:
        return "It may delete data. Allow destructive tests for this environment or approve them for the run."
    needs = _roles_of(spec)
    if run.config.get("untrusted") and needs - {None, "guest"}:
        return "It needs a test account. Runs for pull requests from forks do not get any."
    if spec.adapter == "desktop" and not env.agent_id:
        return "Desktop tests need an environment connected to a local agent."
    if spec.adapter in ("browser", "api") and not env.base_url:
        return "The environment has no URL."
    return None


def _execution(db: Session, run: m.TestRun, version: m.ScenarioVersion, purpose: str) -> tuple[m.ScenarioExecution, bool]:
    E = m.ScenarioExecution
    found = db.scalar(select(E).where(E.run_id == run.id, E.scenario_version_id == version.id, E.purpose == purpose,
                                      E.attempt == 1))
    if found:
        return found, False
    ex = E(organization_id=run.organization_id, project_id=run.project_id, run_id=run.id, scenario_id=version.scenario_id,
           scenario_version_id=version.id, purpose=purpose)
    db.add(ex)
    db.flush()
    return ex, True


def _block(ex: m.ScenarioExecution, reason: str) -> None:
    ex.status = ExecutionResultStatus.BLOCKED
    ex.failure_classification = FailureClassification.POLICY_BLOCKED
    ex.finished_at = m.now()
    ex.result = {"status": ex.status, "failure_classification": ex.failure_classification, "summary": reason}


@activity.defn
@_errors
def enqueue_scenarios(org_id: str, run_id: str, version_ids: list[str], purpose: str) -> dict[str, Any]:
    out: dict[str, Any] = {"job_ids": [], "stopped": None}
    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        env = db.get_one(m.Environment, run.environment_id)
        project = db.get_one(m.Project, run.project_id)
        try:
            _check_budget(db, run)
        except LimitExceeded as e:
            out["stopped"] = f"Stopped starting scenarios: {e.message}"
        from ..modules.missions.service import is_stopped

        if purpose == "test" and is_stopped(db, run):
            out["stopped"] = "The mission was stopped before all of its scenarios had run."
        from ..modules.defect_intelligence import compatibility
        from ..modules.scenarios.api_auth import api_auth
        from ..modules.test_data.service import bind

        sign_in = api_auth(latest_discovery(db, run))
        for id_ in version_ids:
            version = db.get_one(m.ScenarioVersion, id_)
            ex, new = _execution(db, run, version, purpose)
            if not new:
                if ex.job_id:
                    out["job_ids"].append(ex.job_id)
                continue
            spec = ScenarioSpec.model_validate(version.spec)
            is_mobile = spec.adapter in mobile.PLATFORMS
            reason = out["stopped"] or _policy_block(spec, env, project, run)
            if is_mobile and not reason:
                reason = mobile.block_reason(db, env, spec.adapter)
            if not reason:
                spec, reason = bind(db, run.project_id, spec)
            if reason:
                _block(ex, reason)
                continue
            roles = _roles_of(spec)
            given = ExecuteScenarioInput(base_url=env.base_url, api_auth=sign_in, scenario=spec, scenario_execution_id=ex.id,
                                         browser=compatibility.browser_of(purpose),
                                         record_video=bool(run.config.get("record_video")))
            if is_mobile:
                t = mobile.target_for_run(db, run, env)
                given = MobileScenarioInput(**dict(given), platform=t.platform, app_id=t.app_id,
                                            build_evidence_id=t.evidence_id, device=t.device)
            job = jobs.enqueue(
                db, organization_id=org_id, project_id=run.project_id, run_id=run_id, environment_id=env.id,
                operation=OPERATION[spec.adapter], idempotency_key=f"{run_id}:{purpose}:{id_}",
                account_roles=sorted(roles - {None, "guest"}), input=given)
            ex.job_id = job.id
            out["job_ids"].append(job.id)
    return out


@activity.defn
@_errors
def compatibility_scenarios(org_id: str, run_id: str, stage: str) -> dict[str, Any]:
    """`first`: the scenarios for each other browser. `again`: those that failed there and not in the main browser."""
    from ..modules.defect_intelligence import compatibility

    with tenant_session(org_id) as db:
        return compatibility.batches(db, run_id, stage)


@activity.defn
@_errors
def skip_scenarios(org_id: str, run_id: str, version_ids: list[str], purpose: str, reason: str) -> None:
    """Scenarios that never ran are still on record, so a stopped run cannot look complete."""
    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        for id_ in version_ids:
            ex, new = _execution(db, run, db.get_one(m.ScenarioVersion, id_), purpose)
            if new:
                _block(ex, reason)


# ---------------------------------------------------------------- quality intelligence
# The workflow treats a failure of one of these as a problem of the run. The results of the ordinary steps stay.
@activity.defn
@_errors
def refresh_model(org_id: str, run_id: str) -> None:
    from ..modules.application_model.service import refresh

    with tenant_session(org_id) as db:
        refresh(db, run_id)


@activity.defn
@_errors
def plan_stateful(org_id: str, run_id: str) -> str | None:
    """The id of a job that looks for sequences of API calls that break a rule. None = nothing to test that way."""
    from ..modules.test_design.service import plan_stateful as plan_

    with tenant_session(org_id) as db:
        _check_budget(db, _run(db, run_id))
        return plan_(db, run_id)


@activity.defn
@_errors
def ingest_stateful(org_id: str, run_id: str, job_id: str) -> list[str]:
    from ..modules.test_design.service import ingest_stateful as ingest

    with tenant_session(org_id) as db:
        found = ingest(db, run_id, job_id)
        run = _run(db, run_id)
        chosen = found[:MAX_STATEFUL]
        run.summary = {**run.summary, "stateful": {"found": len(found), "run": len(chosen)}}
        if len(found) > len(chosen):
            runs.emit(db, run_id, "run.planned", f"Stateful tests found {len(found)} suspicious sequences. The first {len(chosen)} are "
                      "tested in this run, the others stay in the list of scenarios.", run.summary["stateful"])
        return chosen


@activity.defn
@_errors
def review_ux(org_id: str, run_id: str) -> None:
    from ..modules.ux.service import review_run

    with tenant_session(org_id) as db:
        review_run(db, run_id)


@activity.defn
@_errors
def record_rules(org_id: str, run_id: str) -> None:
    from ..modules.business_rules.service import record_results

    with tenant_session(org_id) as db:
        record_results(db, run_id)


# ---------------------------------------------------------------- missions
@activity.defn
@_errors
def mission_needs_discovery(org_id: str, run_id: str) -> bool:
    from ..modules.missions.service import needs_discovery

    with tenant_session(org_id) as db:
        needed, reason = needs_discovery(db, run_id)
        runs.emit(db, run_id, "mission.started", reason, {"discovery": needed})
        return needed


@activity.defn
@_errors
def next_round(org_id: str, run_id: str, number: int) -> list[str]:
    from ..modules.missions import service as missions

    with tenant_session(org_id) as db:
        return missions.next_round(db, run_id, number)


@activity.defn
@_errors
def finish_round(org_id: str, run_id: str, number: int) -> None:
    from ..modules.missions import service as missions

    with tenant_session(org_id) as db:
        missions.finish_round(db, run_id, number)


@activity.defn
@_errors
def finish_rounds(org_id: str, run_id: str, last: int) -> None:
    """After reproduction and investigation: only now can an idea be refuted."""
    from ..modules.missions import service as missions

    with tenant_session(org_id) as db:
        for number in range(1, last + 1):
            missions.finish_round(db, run_id, number, measure=number == last)


def latest_discovery(db: Session, run: m.TestRun) -> DiscoveryBundle | None:
    """This run's discovery, else the most recent one of the same environment."""
    A = m.EvidenceAsset
    row = db.scalar(select(A).where(A.project_id == run.project_id, A.environment_id == run.environment_id,
                                    A.type == EvidenceType.DISCOVERY_BUNDLE)
                    .order_by((A.run_id == run.id).desc().nulls_last(), A.id.desc()).limit(1))
    return DiscoveryBundle.model_validate_json(read_bytes(db, row.id)) if row else None


@activity.defn
@_errors
def enqueue_audits(org_id: str, run_id: str) -> list[str]:
    """The page audits and the project's checks, except the load test."""
    from ..modules.checks.service import plan_checks

    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        audits = [] if run.kind == "checks" else _page_audits(db, run)
        return audits + plan_checks(db, run)


@activity.defn
@_errors
def enqueue_load_test(org_id: str, run_id: str) -> list[str]:
    from ..modules.checks.service import plan_checks

    with tenant_session(org_id) as db:
        return plan_checks(db, _run(db, run_id), load=True)


def _page_audits(db: Session, run: m.TestRun) -> list[str]:
    """One audit job per role, over pages no earlier role covered."""
    checks = run.config.get("audits")
    bundle = latest_discovery(db, run)
    if bundle is None or checks == [] or bundle.base_url.startswith("app://"):  # an app has no pages to audit
        return []
    env = db.get_one(m.Environment, run.environment_id)
    baselines = {f"{b.url}|{b.viewport}": b.evidence_id for b in db.scalars(
        select(m.VisualBaseline).where(m.VisualBaseline.environment_id == env.id))}
    seen: set[str] = set()
    ids = []
    known = set(_roles(db, run))
    for role in ["guest", *sorted(known)]:
        urls = []
        for page in bundle.pages:
            if page.route in seen or role not in (page.roles or ["guest"]) or (page.status or 200) >= 400:
                continue
            seen.add(page.route)
            urls.append(page.url)
        urls = urls[:AUDIT_URLS]
        if not urls:
            continue
        default = AuditInput.model_fields["checks"].default + (["ux"] if run.kind == "full" else [])
        options = {"checks": checks or default}
        visual = run.config.get("visual") or {}
        options |= {"components": visual.get("components", []), "color_schemes": visual.get("themes", ["light"]),
                    "reduced_motion": visual.get("reduced_motion", False), "dialog_openers": _dialog_openers(bundle, role)}
        job = jobs.enqueue(
            db, organization_id=run.organization_id, project_id=run.project_id, run_id=run.id, environment_id=env.id,
            operation=Operation.BROWSER_AUDIT, idempotency_key=f"{run.id}:audit:{role}",
            account_roles=[] if role == "guest" else [role], input=AuditInput(
                base_url=env.base_url, urls=urls, role=None if role == "guest" else role,
                baselines={k: v for k, v in baselines.items() if k.rsplit("|", 1)[0] in urls},
                mask_selectors=env.mask_selectors, **options))
        ids.append(job.id)
    return ids


def _dialog_openers(bundle: DiscoveryBundle, role: str) -> dict[str, list[Target]]:
    pages = {p.key: p for p in bundle.pages}
    out: dict[str, list[Target]] = {}
    for t in bundle.transitions:
        start, end = pages.get(t.from_key), pages.get(t.to_key)
        if t.target and t.role == role and start and end and end.dialogs and not start.dialogs and start.route == end.route:
            out.setdefault(start.url, []).append(t.target)
    return {url: targets[:5] for url, targets in out.items()}


@activity.defn
@_errors
def ingest_audits(org_id: str, run_id: str, job_ids: list[str]) -> list[str]:
    """Returns what could not be audited."""
    from ..modules.checks import service as checks
    from ..modules.defect_intelligence.service import process_observations

    problems = []
    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        metrics: dict[str, Any] = {}
        for id_ in job_ids:
            job = db.get_one(m.TestJob, id_)
            if job.operation in checks.OPERATIONS:  # finalize_run reports their problems
                checks.ingest(db, run, job)
                continue
            if job.status != "completed":
                problems.append(f"A page audit did not finish: {(job.result or {}).get('error') or job.status}")
                continue
            output = job.result["output"]
            process_observations(db, run_id, [Observation.model_validate(o) for o in output.get("observations", [])])
            metrics.update(output.get("metrics") or {})
        if metrics:
            run.summary = {**run.summary, "page_metrics": metrics}
    return problems


@activity.defn
@_errors
def reproduction_targets(org_id: str, run_id: str) -> list[str]:
    from ..modules.defect_intelligence.service import failures_to_reproduce

    with tenant_session(org_id) as db:
        ids = failures_to_reproduce(db, run_id)
        return list(db.scalars(select(m.ScenarioExecution.scenario_version_id).where(
            m.ScenarioExecution.id.in_(ids), m.ScenarioExecution.run_id == run_id).distinct()))


@activity.defn
@_errors
def investigate(org_id: str, run_id: str) -> None:
    from ..modules.defect_intelligence.service import investigate as run_investigation
    from ..modules.regression.maintenance import suggest
    from ..modules.regression.service import compare

    with tenant_session(org_id) as db:
        run_investigation(db, run_id)
        compare(db, run_id)
        suggest(db, run_id)


# ---------------------------------------------------------------- the end
@activity.defn
@_errors
def finalize_run(org_id: str, run_id: str, outcome: str, problems: list[str]) -> str:
    from ..modules.checks import service as checks
    from ..modules.ci.service import evaluate_gate
    from ..modules.notifications.service import notify
    from ..modules.reporting.service import build_report, summarize

    with tenant_session(org_id) as db:
        run = _run(db, run_id)
        if run.status in TERMINAL_RUN:
            return run.status
        jobs.cancel_for_run(db, run_id)  # nothing may keep running once the run has ended
        if outcome != "cancelled":
            problems = problems + checks.problems(run)
        db.flush()
        run.summary = {**run.summary, **summarize(db, run), "problems": problems}
        counts = run.summary["executions"]
        if outcome != "cancelled" and run.kind != "discovery" and (problem := _assess(db, run)):
            problems = [*problems, problem]
            run.summary = {**run.summary, "problems": problems}
        evaluated = checks.finished(run) if run.kind == "checks" else counts["evaluated"]
        if outcome == "cancelled":
            status, detail = RunStatus.CANCELLED, problems[0] if problems else "Cancelled."
        elif outcome == "failed" or (problems and run.kind != "discovery" and not evaluated):
            status, detail = RunStatus.FAILED, problems[0]
        elif problems or counts["not_evaluated"]:
            status = RunStatus.PARTIAL
            detail = problems[0] if problems else f"{counts['not_evaluated']} scenarios could not be evaluated."
        elif run.kind != "discovery" and not evaluated:
            status, detail = RunStatus.PARTIAL, _nothing_ran(db, run)
        else:
            status, detail = RunStatus.COMPLETED, ""
        run.gate = evaluate_gate(db, run, status)
        run.finished_at = m.now()
        if run.kind != "discovery":
            db.add(m.Report(organization_id=org_id, project_id=run.project_id, run_id=run_id, kind="run",
                            data=json.loads(json.dumps(build_report(db, run, status=status), default=str))))
        project = db.get_one(m.Project, run.project_id)
        if status != RunStatus.CANCELLED:
            blocked = run.gate.get("passed") is False
            event = "gate.failed" if blocked else "run.failed" if status == RunStatus.FAILED else "run.completed"
            title = f"{project.name}: " + ("quality gate failed" if blocked else f"test run {status}")
            body = (f"{counts['passed']} passed, {counts['failed']} failed, {counts['not_evaluated']} not evaluated. "
                    f"{detail}").strip()
            notify(db, organization_id=org_id, event=event, title=title, body=body,
                   url=run_url(run), data={"run_id": run_id, "project_id": run.project_id, "status": status})
        runs.set_status(db, run, status, detail)
        return status


def _assess(db: Session, run: m.TestRun) -> str | None:
    """The quality assessment, or the reason why there is none. A fault in it must not cost the run its results."""
    from ..modules.quality.service import assess

    try:
        with db.begin_nested():
            assess(db, run.id)
    except Exception as e:
        log.exception("quality_assessment_failed", run_id=run.id)
        return f"The quality assessment failed: {e.message if isinstance(e, AppError) else type(e).__name__}"
    return None


def _nothing_ran(db: Session, run: m.TestRun) -> str:
    reason = db.scalar(select(m.Mission.stop_reason).where(m.Mission.run_id == run.id)) if run.kind == "mission" else ""
    return f"No scenario was executed. {reason or ''}".strip()


def run_url(run: m.TestRun) -> str:
    from ..core.config import get_settings

    return f"{get_settings().dashboard_url}/projects/{run.project_id}/runs/{run.id}"


@activity.defn
@_errors
def announce_run(org_id: str, run_id: str) -> None:
    from ..modules.ci.service import publish_result

    publish_result(org_id, run_id)


# ---------------------------------------------------------------- schedules and maintenance
@activity.defn
@_errors
def start_scheduled_run(org_id: str, schedule_id: str, fired_at: str) -> str | None:
    with tenant_session(org_id) as db:
        s = db.get(m.Schedule, schedule_id)
        if s is None or not s.enabled:
            return None
        config = dict(s.run_config)
        run = runs.create_run(db, organization_id=org_id, project_id=s.project_id, environment_id=s.environment_id,
                              kind=config.pop("kind", "regression"), trigger="schedule", config=config, created_by=s.id,
                              idempotency_key=f"schedule:{s.id}:{fired_at}")
    runs.start_workflow(run)
    return run.id


@activity.defn
def start_waiting_runs() -> int:
    """Runs created while Temporal was unreachable."""
    with system_session() as db:
        waiting = [r for r in db.scalars(select(m.TestRun).where(
            m.TestRun.status == RunStatus.QUEUED, m.TestRun.started_at.is_(None)).order_by(m.TestRun.id).limit(200))
            if not runs.needs_approval(r)]
    for run in waiting:
        runs.start_workflow(run)
    return len(waiting)


@activity.defn
@_errors
def revive_lost_runs() -> int:
    return runs.revive_lost_runs()


@activity.defn
def reap_orphan_jobs() -> int:
    return jobs.reap_jobs_without_run()


@activity.defn
def deliver_notifications() -> int:
    """One transaction per message, so that a crash cannot send the others again."""
    from ..modules.notifications.service import deliver_pending

    sent, deadline = 0, time.monotonic() + 60
    for _ in range(100):
        if time.monotonic() > deadline:
            break
        with system_session() as db:
            result = deliver_pending(db, limit=1)
        if result is None:  # nothing is due
            break
        sent += result
    return sent


@activity.defn
def sync_issues() -> int:
    from ..modules.issues.service import sync_issues as sync

    return sync()


@activity.defn
def send_weekly_summaries() -> int:
    from ..modules.summaries.service import send_weekly

    return send_weekly()


@activity.defn
def send_reminders() -> int:
    from ..modules.summaries.service import send_reminders as send

    return send()


@activity.defn
def purge_notifications() -> None:
    from ..modules.notifications.service import purge_old

    with system_session() as db:
        purge_old(db)


@activity.defn
def purge_evidence() -> int:
    return purge_expired()


@activity.defn
def purge_deleted_organizations() -> int:
    from ..modules.organizations.service import purge_deleted

    return purge_deleted()


@activity.defn
def generate_invoices() -> int:
    from ..modules.billing.service import generate_all_invoices

    return generate_all_invoices()


@activity.defn
def check_payments() -> int:
    from ..modules.billing.payments import check_payments as check

    return check()


ALL = [begin_run, set_phase, job_states, job_error, enqueue_phase, ingest_phase, plan, enqueue_scenarios, compatibility_scenarios, skip_scenarios,
       refresh_model, plan_stateful, ingest_stateful, review_ux, record_rules, mission_needs_discovery, next_round, finish_round,
       finish_rounds, enqueue_audits, enqueue_load_test, ingest_audits, reproduction_targets, investigate, finalize_run, announce_run,
       start_scheduled_run, start_waiting_runs, revive_lost_runs, reap_orphan_jobs, deliver_notifications, purge_evidence,
       sync_issues, send_weekly_summaries, send_reminders, purge_notifications,
       purge_deleted_organizations, generate_invoices, check_payments]
