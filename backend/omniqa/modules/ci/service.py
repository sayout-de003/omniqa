"""Quality gate, webhooks of source hosts, and results on commits and pull requests."""

from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog
from omniqa_contracts.enums import RunStatus
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.errors import AppError, Conflict, Forbidden
from ...core.tenancy import system_session, tenant_session
from ...db import models as m
from . import events

log = structlog.get_logger()
MAX_WAITING_FORKS = 20  # per repository: strangers can open pull requests

DEFAULT_GATE: dict[str, Any] = {
    "critical_scenarios_pass": True, "no_open_critical_findings": True, "no_new_high_security_findings": True,
    "api_contract_tests_pass": True, "no_regressions": True, "require_complete_run": False,
    "max_open_high_findings": None, "min_feature_coverage_percent": None, "require_readiness": False, "min_quality_index": None,
}
CONFIRMED = {"confirmed_bug", "regression", "security_vulnerability", "performance_degradation", "visual_defect",
             "accessibility_defect"}


def evaluate_gate(db: Session, run: m.TestRun, status: str) -> dict[str, Any]:
    """{"passed": bool | None, "rules": [...]}. None: the gate does not apply. A scenario that could not be
    evaluated fails its rule, because an unknown result is not a pass."""
    if run.kind == "discovery" or status == RunStatus.CANCELLED:
        return {"passed": None, "rules": []}
    from ..defect_intelligence import counting

    project = db.get_one(m.Project, run.project_id)
    policy = {**DEFAULT_GATE, **{k: v for k, v in project.quality_gate.items() if k in DEFAULT_GATE}}
    E, S, F = m.ScenarioExecution, m.Scenario, m.Finding
    tests = [tuple(r) for r in db.execute(select(E, S).join(S, S.id == E.scenario_id).where(
        E.run_id == run.id, E.purpose == "test"))]
    counted = [(e, s) for e, s in tests if not s.quarantined]
    findings = list(db.scalars(select(F).where(F.project_id == run.project_id, F.status.in_(["open", "triaged"]), counting.counted())))
    regression = db.scalar(select(m.RegressionResult).where(m.RegressionResult.run_id == run.id))
    rules: list[dict[str, Any]] = []

    def rule(key: str, description: str, bad: list[str], unit: str = "") -> None:
        rules.append({"key": key, "description": description, "passed": not bad,
                      "detail": "; ".join(bad[:5]) + (f"; and {len(bad) - 5} more" if len(bad) > 5 else "") + unit})

    def not_passed(pairs) -> list[str]:
        return [f"{s.title}: {'flaky' if e.flaky else e.status}" for e, s in pairs
                if e.flaky or e.status not in ("passed", "skipped")]

    if status == RunStatus.FAILED:
        rule("run_finished", "The run produced results", [run.status_detail or "The run failed."])
    if policy["critical_scenarios_pass"]:
        rule("critical_scenarios_pass", "All critical scenarios pass",
             not_passed((e, s) for e, s in counted if s.risk == "critical" or s.priority == 1))
    if policy["no_open_critical_findings"]:
        rule("no_open_critical_findings", "No open critical defects",
             [f.title for f in findings if f.severity == "critical" and f.classification in CONFIRMED])
    if policy["no_new_high_security_findings"]:
        rule("no_new_high_security_findings", "No new high-severity security findings",
             [f.title for f in findings if f.first_run_id == run.id and f.severity in ("high", "critical")
              and f.classification == "security_vulnerability"])
    if policy["api_contract_tests_pass"]:
        rule("api_contract_tests_pass", "API tests pass", not_passed((e, s) for e, s in counted if s.category == "api"))
    if policy["no_regressions"]:
        quarantined = {s.id for _, s in tests if s.quarantined}
        titles = {s.id: s.title for _, s in tests}
        broken = [i for i in regression.newly_failing if i not in quarantined] if regression else []
        rule("no_regressions", "Nothing that passed before fails now", [titles.get(i, i) for i in broken])
    if policy["require_complete_run"]:
        rule("require_complete_run", "Every selected scenario was evaluated",
             [f"The run is {status}."] if status != RunStatus.COMPLETED else [])
    if policy["max_open_high_findings"] is not None:
        high = [f.title for f in findings if f.severity == "high" and f.classification in CONFIRMED]
        limit = int(policy["max_open_high_findings"])
        rule("max_open_high_findings", f"At most {limit} open high-severity defects",
             [f"{len(high)} open"] if len(high) > limit else [])
    if policy["min_feature_coverage_percent"] is not None:
        percent = run.summary.get("coverage", {}).get("features", {}).get("percent")
        minimum = float(policy["min_feature_coverage_percent"])
        rule("min_feature_coverage_percent", f"At least {minimum:g}% of features exercised",
             [f"{percent if percent is not None else 'not measured'}"] if percent is None or percent < minimum else [])
    if policy["require_readiness"] or policy["min_quality_index"] is not None:
        from ..quality.service import for_run

        quality = for_run(db, run.id)
        if policy["require_readiness"]:
            rule("require_readiness", "The readiness policy is met",
                 [f"{r['description']}: {'not known' if r['result'] == 'unknown' else 'not met'}" + (f" ({r['detail']})" if r["detail"] else "")
                  for r in quality.readiness.get("rules", []) if r["result"] != "pass"]
                 or ([] if quality.readiness.get("ready") else ["The policy has no rules."]) if quality else ["The run was not assessed."])
        if policy["min_quality_index"] is not None:
            least, index = float(policy["min_quality_index"]), quality.index if quality else None
            rule("min_quality_index", f"The quality index is at least {least:g}",
                 [f"{index:g}" if index is not None else "Too little was tested for an index."] if index is None or index < least else [])
    return {"passed": all(r["passed"] for r in rules), "rules": rules}


# ---------------------------------------------------------------- results at the source host
def result_markdown(run: m.TestRun, url: str) -> str:
    n = run.summary.get("executions", {})
    lines = [f"**{n.get('passed', 0)} passed, {n.get('failed', 0)} failed, {n.get('flaky', 0)} flaky, "
             f"{n.get('not_evaluated', 0)} not evaluated**", ""]
    if run.status_detail:
        lines += [_plain(run.status_detail), ""]
    for r in run.gate.get("rules", []):
        lines.append(f"- {'Pass' if r['passed'] else '**Fail**'}: {r['description']}"
                     + (f" ({_plain(r['detail'])})" if r["detail"] else ""))
    return "\n".join([*lines, "", f"[Open the run in OmniQA]({url})"])


def _plain(text: str) -> str:
    """Titles can contain text from the tested site: no mentions, links, HTML or line breaks."""
    text = " ".join(text.split()).replace("@", "@\u200b")
    return "".join("\\" + c if c in "\\`*_[]<>|#!" else c for c in text)[:600]


def publish_result(org_id: str, run_id: str) -> bool:
    """A status on the commit and one comment, updated in place, on the pull or merge request."""
    from ...workflows.activities import run_url
    from ..integrations.connections import HOSTS, repository_host

    with tenant_session(org_id) as db:
        run = db.get_one(m.TestRun, run_id)
        repo = db.get(m.Repository, run.repository_id) if run.repository_id else None
        if repo is None or repo.provider not in HOSTS or not run.commit_sha:
            return False
        if run.trigger not in ("commit", "pull_request", "api", "deployment"):
            return False
        try:
            host = repository_host(db, repo, write=True)
        except (Conflict, Forbidden) as e:  # disconnected, or connected for reading only
            log.info("result_not_published", run_id=run_id, code=e.code)
            return False
        ended = run.status in ("completed", "partial", "failed", "cancelled")
        passed = run.gate.get("passed")
        state = "running" if not ended else "cancelled" if run.status == "cancelled" else (
            "passed" if passed else "failed" if passed is False else "neutral")
        url, text = run_url(run), result_markdown(run, run_url(run))
        title = f"Quality gate {state}" if ended else run.status_detail or "Tests are running"
        full_name, sha, pull = repo.full_name, run.commit_sha, run.pull_request
        # GitLab and Bitbucket attach the status to a branch of this repository, which a fork's branch is not.
        branch = None if run.config.get("untrusted") else run.branch
    failure = None
    try:
        host.set_status(full_name, sha, state, title=title, summary=text if ended else title, url=url, branch=branch)
    except AppError as e:  # the comment is still worth trying
        failure = e
    if ended and pull:
        host.upsert_comment(full_name, pull, "omniqa-result", "### OmniQA\n\n" + text)
    if failure:
        raise failure
    return True


# ---------------------------------------------------------------- webhooks
def handle_webhook(event: str, payload: dict[str, Any]) -> list[str]:
    """GitHub: one address for every customer. Returns the ids of runs that were created."""
    installation = str((payload.get("installation") or {}).get("id") or "")
    if not installation:
        return []
    if event == "installation":
        _installation_changed(installation, payload.get("action", ""))
        return []
    found = events.github(event, payload)
    if not found:
        return []
    Link, R = m.Integration, m.Repository
    with system_session() as db:
        repos = db.execute(select(R.organization_id, R.id).join(Link, Link.id == R.integration_id).where(
            Link.kind == "github", Link.external_id == installation, Link.state.in_(["connected", "ready"]),
            R.provider == "github", R.full_name == found[0].repository)).all()
    created = []
    for org_id, repository_id in repos:
        try:
            created += handle_events(org_id, repository_id, found)
        except AppError as e:  # one tenant's exhausted quota must not stop the others
            log.warning("webhook_run_refused", repository_id=repository_id, error=e.message)
    return created


def handle_events(org_id: str, repository_id: str, found: list[events.Event]) -> list[str]:
    """Events of one connected repository. Safe to repeat: services deliver a webhook more than once."""
    from ..repair.service import pull_request_changed

    created = []
    for e in found:
        if e.kind in ("closed", "reopened"):
            with tenant_session(org_id) as db:
                pull_request_changed(db, repository_id, branch=e.branch, number=e.pull, fork=e.fork,
                                     status="pr_open" if e.kind == "reopened" else "merged" if e.merged else "closed", commit=e.sha)
                if e.kind == "closed" and e.fork:
                    _cancel_waiting(db, repository_id, e.pull)
            continue
        run_id = _start(org_id, repository_id, e)
        if run_id:
            created.append(run_id)
    return created


def _complete(org_id: str, repository_id: str, e: events.Event) -> None:
    """Asks the source host for what the webhook does not say. Without a list of changed files every scenario runs, so a
    failure here costs time and hides nothing."""
    from ..integrations.connections import repository_host

    try:
        with tenant_session(org_id) as db:
            repo = db.get_one(m.Repository, repository_id)
            host, name = repository_host(db, repo), repo.full_name
        e.sha = host.full_sha(name, e.sha)
        if not e.files and (e.base or e.pull) and e.kind != "deployment":
            e.files = host.changed_files(name, e.base, e.sha, e.pull)
    except (AppError, httpx.HTTPError, KeyError, TypeError) as x:
        log.warning("changed_files_unavailable", error_type=type(x).__name__)


def deployment_environment(environments: list[m.Environment], e: events.Event) -> m.Environment | None:
    """By name, else by host. No guess: testing another environment than the deployed one would mislead."""
    name = e.environment.strip().lower()
    for env in environments:
        if name and env.name.strip().lower() == name:
            return env
    host = urlsplit(e.environment_url).netloc.lower()
    return next((env for env in environments if host and urlsplit(env.base_url).netloc.lower() == host), None)


def _start(org_id: str, repository_id: str, e: events.Event) -> str | None:
    from ..test_runs.service import create_run, start_workflow

    with tenant_session(org_id) as db:
        repo = db.get(m.Repository, repository_id)
        project = db.get_one(m.Project, repo.project_id) if repo else None
        if project is None or project.archived_at or not wanted_trigger(project, e):
            return None
        if e.kind == "commit" and e.branch != repo.default_branch:
            return None
        E = m.Environment
        ready = list(db.scalars(select(E).where(E.project_id == project.id, E.state == "ready").order_by(E.id)))
        if e.kind == "deployment":
            env = deployment_environment(ready, e)  # production too; create_run then waits for an approval
        else:
            chosen = project.quality_gate.get("environment_id")
            env = next((x for x in ready if not x.is_production and chosen in (None, x.id)), None)
        if env is None:
            log.info("webhook_without_environment", project_id=project.id, trigger=e.kind)
            return None
        project_id, env_id, provider = project.id, env.id, repo.provider
    _complete(org_id, repository_id, e)
    with tenant_session(org_id) as db:
        if e.fork:
            _cancel_waiting(db, repository_id, e.pull, keep=e.sha)
            waiting = db.scalar(select(func.count()).select_from(m.TestRun).where(*_waiting(repository_id)))
            if waiting >= MAX_WAITING_FORKS:
                log.warning("too_many_fork_runs_waiting", repository_id=repository_id)
                return None
        config: dict[str, Any] = {"changed_files": e.files}
        if e.fork:
            # Its code is never fetched, and jobs of this run get no accounts or other secrets (jobs.service).
            config |= {"untrusted": True, "skip_repository": True, "checks": []}
        if e.kind == "deployment":
            config["exploration_mode"] = "post_deploy"
        unique = e.delivery if e.kind == "deployment" else e.sha
        run = create_run(
            db, organization_id=org_id, project_id=project_id, environment_id=env_id, kind=_kind(db, project_id),
            trigger=e.kind, config=config, repository_id=repository_id, commit_sha=e.sha or None, branch=e.branch[:200],
            pull_request=e.pull, created_by=provider, idempotency_key=f"gh:{repository_id}:{e.kind}:{unique}")
    start_workflow(run)
    try:
        publish_result(org_id, run.id)
    except Exception as x:  # the pending mark is a courtesy; the final result is retried by Temporal
        log.warning("pending_check_failed", run_id=run.id, error=type(x).__name__)
    return run.id


def _kind(db: Session, project_id: str) -> str:
    known = db.scalar(select(m.Scenario.id).where(m.Scenario.project_id == project_id).limit(1))
    return "regression" if known else "full"


def wanted_trigger(project: m.Project, e: events.Event) -> bool:
    triggers = {"pull_request": True, "commit": True, "fork_pull_request": True, "deployment": True,
                **project.quality_gate.get("triggers", {})}
    return bool(triggers.get(e.kind)) and (not e.fork or bool(triggers["fork_pull_request"]))


def _waiting(repository_id: str) -> tuple:
    R = m.TestRun
    return (R.repository_id == repository_id, R.status == "queued", R.approved_by.is_(None),
            R.config["untrusted"].astext == "true")


def _cancel_waiting(db: Session, repository_id: str, pull: int | None, keep: str = "") -> None:
    """A newer push replaces a fork's run that nobody has approved."""
    from ..test_runs.service import cancel

    for run in db.scalars(select(m.TestRun).where(*_waiting(repository_id), m.TestRun.pull_request == pull)):
        if run.commit_sha != keep:
            cancel(db, run)


def start_deployment_run(org_id: str, endpoint_id: str, *, commit: str | None, branch: str | None, version: str | None,
                         delivery: str) -> str | None:
    """From a project's own deployment trigger, which names the environment."""
    from ..test_runs.service import create_run, start_workflow

    with tenant_session(org_id) as db:
        hook = db.get_one(m.WebhookEndpoint, endpoint_id)
        project = db.get_one(m.Project, hook.project_id)
        if project.archived_at:
            raise Conflict("This project is archived.")
        repo = db.get(m.Repository, hook.repository_id) if hook.repository_id else None
        run = create_run(
            db, organization_id=org_id, project_id=project.id, environment_id=hook.environment_id, kind=_kind(db, project.id),
            trigger="deployment", config={"exploration_mode": "post_deploy"} | ({"application_version": version} if version else {}),
            repository_id=repo.id if repo else None, commit_sha=commit, branch=branch or None, created_by=hook.id,
            idempotency_key=f"dep:{hook.id}:{delivery}")
    start_workflow(run)
    return run.id


def _installation_changed(installation: str, action: str) -> None:
    states = {"deleted": "revoked_access", "suspend": "revoked_access", "unsuspend": "connected"}
    if action in states:
        from ..integrations.service import mark_installation

        with system_session() as db:
            detail = "" if action == "unsuspend" else "GitHub access was removed. Connect it again."
            mark_installation(db, installation, states[action], detail)


def webhook_secret() -> str:
    return get_settings().github_webhook_secret.get_secret_value()
