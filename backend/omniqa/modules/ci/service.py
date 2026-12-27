"""Quality gate, GitHub webhooks and results on commits and pull requests."""

from typing import Any

import httpx
import structlog
from omniqa_contracts.enums import RunStatus
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.errors import AppError
from ...core.tenancy import system_session, tenant_session
from ...db import models as m

log = structlog.get_logger()

DEFAULT_GATE: dict[str, Any] = {
    "critical_scenarios_pass": True, "no_open_critical_findings": True, "no_new_high_security_findings": True,
    "api_contract_tests_pass": True, "no_regressions": True, "require_complete_run": False,
    "max_open_high_findings": None, "min_feature_coverage_percent": None,
}
CONFIRMED = {"confirmed_bug", "regression", "security_vulnerability", "performance_degradation", "visual_defect",
             "accessibility_defect"}


def evaluate_gate(db: Session, run: m.TestRun, status: str) -> dict[str, Any]:
    """{"passed": bool | None, "rules": [...]}. None: the gate does not apply. A scenario that could not be
    evaluated fails its rule, because an unknown result is not a pass."""
    if run.kind == "discovery" or status == RunStatus.CANCELLED:
        return {"passed": None, "rules": []}
    project = db.get_one(m.Project, run.project_id)
    policy = {**DEFAULT_GATE, **{k: v for k, v in project.quality_gate.items() if k in DEFAULT_GATE}}
    E, S, F = m.ScenarioExecution, m.Scenario, m.Finding
    tests = [tuple(r) for r in db.execute(select(E, S).join(S, S.id == E.scenario_id).where(
        E.run_id == run.id, E.purpose == "test"))]
    counted = [(e, s) for e, s in tests if not s.quarantined]
    findings = list(db.scalars(select(F).where(F.project_id == run.project_id, F.status.in_(["open", "triaged"]))))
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
    return {"passed": all(r["passed"] for r in rules), "rules": rules}


# ---------------------------------------------------------------- results on GitHub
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


def publish_to_github(org_id: str, run_id: str) -> bool:
    """Check run on the commit and one comment, updated in place, on the pull request."""
    from ...adapters import github
    from ...workflows.activities import run_url

    with tenant_session(org_id) as db:
        run = db.get_one(m.TestRun, run_id)
        repo = db.get(m.Repository, run.repository_id) if run.repository_id else None
        integration = db.get(m.Integration, repo.integration_id) if repo and repo.integration_id else None
        if not repo or repo.provider != "github" or not integration or integration.state not in ("connected", "ready"):
            return False
        if run.trigger not in ("commit", "pull_request", "api") or not run.commit_sha:
            return False
        full_name, installation = repo.full_name, integration.external_id
        ended = run.status in ("completed", "partial", "failed", "cancelled")
        passed = run.gate.get("passed")
        conclusion = None if not ended else "cancelled" if run.status == "cancelled" else (
            "success" if passed else "failure" if passed is False else "neutral")
        url, text = run_url(run), result_markdown(run, run_url(run))
        sha, pull = run.commit_sha, run.pull_request
    token = github.GitHubApp().installation_token(installation, repositories=[full_name.split("/")[-1]],
                                                  permissions={"checks": "write", "pull_requests": "write"})
    github.create_check_run(token, full_name, head_sha=sha, name="OmniQA", conclusion=conclusion, details_url=url,
                            title="Quality gate" if ended else "Tests are running", summary=text if ended else "")
    if ended and pull:
        github.upsert_pr_comment(token, full_name, pull, marker="<!-- omniqa-result -->", body="### OmniQA\n\n" + text)
    return True


# ---------------------------------------------------------------- webhooks
def handle_webhook(event: str, payload: dict[str, Any]) -> list[str]:
    """Returns the ids of runs that were created. The signature has been checked by then."""
    installation = str((payload.get("installation") or {}).get("id") or "")
    if not installation:
        return []
    if event == "installation":
        _installation_changed(installation, payload.get("action", ""))
        return []
    target = _target(event, payload)
    if not target:
        return []
    Link, R = m.Integration, m.Repository
    with system_session() as db:
        repos = db.execute(select(R.organization_id, R.id).join(Link, Link.id == R.integration_id).where(
            Link.kind == "github", Link.external_id == installation, Link.state.in_(["connected", "ready"]),
            R.provider == "github", R.full_name == payload["repository"]["full_name"])).all()
    if repos and target.get("base"):
        target["files"] = _changed_files(installation, payload["repository"]["full_name"], target)
    created = []
    for org_id, repository_id in repos:
        try:
            run_id = _start(org_id, repository_id, target)
        except AppError as e:  # one tenant's exhausted quota must not stop the others
            log.warning("webhook_run_refused", repository_id=repository_id, error=e.message)
            continue
        if run_id:
            created.append(run_id)
    return created


def _changed_files(installation: str, full_name: str, t: dict[str, Any]) -> list[str]:
    """Without the list every scenario runs, so a failure here costs time and hides nothing."""
    from ...adapters import github

    try:
        token = github.GitHubApp().installation_token(installation, repositories=[full_name.split("/")[-1]],
                                                      permissions={"contents": "read"})
        files = github.changed_files(token, full_name, t["base"], t["sha"])
        return files if len(files) < 300 else []  # GitHub cuts the list at 300; a partial one would skip scenarios
    except (AppError, httpx.HTTPError) as e:
        log.warning("changed_files_unavailable", error_type=type(e).__name__)
        return []


def _target(event: str, p: dict[str, Any]) -> dict[str, Any] | None:
    if event == "pull_request" and p.get("action") in ("opened", "synchronize", "reopened"):
        pr = p["pull_request"]
        # Code from a fork is not analyzed on its own: anyone could open one.
        if (pr["head"].get("repo") or {}).get("full_name") != p["repository"]["full_name"]:
            return None
        return {"trigger": "pull_request", "sha": pr["head"]["sha"], "branch": pr["head"]["ref"], "pull": p["number"],
                "files": [], "base": (pr.get("base") or {}).get("sha")}
    if event == "push" and str(p.get("ref", "")).startswith("refs/heads/") and not p.get("deleted"):
        files = {f for c in p.get("commits", []) for k in ("added", "modified", "removed") for f in c.get(k, [])}
        return {"trigger": "commit", "sha": p["after"], "branch": p["ref"].removeprefix("refs/heads/"), "pull": None,
                "files": sorted(files)[:5000]}
    return None


def _start(org_id: str, repository_id: str, t: dict[str, Any]) -> str | None:
    from ..test_runs.service import create_run, start_workflow

    with tenant_session(org_id) as db:
        repo = db.get_one(m.Repository, repository_id)
        project = db.get_one(m.Project, repo.project_id)
        triggers = {"pull_request": True, "commit": True, **project.quality_gate.get("triggers", {})}
        if project.archived_at or not triggers.get(t["trigger"]):
            return None
        if t["trigger"] == "commit" and t["branch"] != repo.default_branch:
            return None
        E = m.Environment
        wanted = project.quality_gate.get("environment_id")
        env = db.scalar(select(E).where(E.project_id == project.id, E.is_production.is_(False), E.state == "ready",
                                        *([E.id == wanted] if wanted else [])).order_by(E.id))
        if env is None:
            log.info("webhook_without_environment", project_id=project.id)
            return None
        known = db.scalar(select(m.Scenario.id).where(m.Scenario.project_id == project.id).limit(1))
        run = create_run(
            db, organization_id=org_id, project_id=project.id, environment_id=env.id, kind="regression" if known else "full",
            trigger=t["trigger"], config={"changed_files": t["files"]}, repository_id=repo.id, commit_sha=t["sha"],
            branch=t["branch"], pull_request=t["pull"], created_by="github",
            idempotency_key=f"gh:{repo.id}:{t['trigger']}:{t['sha']}")
    start_workflow(run)
    try:
        publish_to_github(org_id, run.id)
    except Exception as e:  # the pending mark is a courtesy; the final result is retried by Temporal
        log.warning("pending_check_failed", run_id=run.id, error=str(e))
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
