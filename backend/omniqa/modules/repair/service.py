"""Repair proposals: draft, verify in the sandbox, approve, open a pull request.

drafting -> proposed -> verifying -> verified | verification_failed -> approved -> pr_open. A proposal is verified only
by the result of the sandbox job, never by its author.
"""

from typing import Any

from omniqa_contracts.enums import Confidence, FindingClassification, Operation
from omniqa_contracts.protocol import RepairVerifyInput, RepairVerifyResult
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Invalid, NotFound, Unavailable
from ...db.models import (
    Finding,
    Integration,
    RepairExecution,
    RepairProposal,
    Repository,
    RepositorySnapshot,
    TestJob,
)
from . import review
from .drafting import to_patch

MAX_PATCH = 500_000
_NOT_A_CODE_DEFECT = (FindingClassification.FLAKY_TEST, FindingClassification.UNVERIFIED, FindingClassification.INFRASTRUCTURE_FAILURE,
                      FindingClassification.ENVIRONMENT_FAILURE)


def pick_repository(db: Session, f: Finding, repository_id: str | None) -> tuple[Repository, str]:
    """The repository and the commit that the proposal is based on."""
    q = select(Repository, RepositorySnapshot).join(RepositorySnapshot, RepositorySnapshot.repository_id == Repository.id).where(
        Repository.project_id == f.project_id, RepositorySnapshot.commit_sha.is_not(None)).order_by(RepositorySnapshot.id.desc())
    if repository_id:
        q = q.where(Repository.id == repository_id)
    row = db.execute(q.limit(1)).first()
    if row is None:
        raise Conflict("Connect and analyze a repository first", code="analysis_required")
    return row[0], row[1].commit_sha


def github_token(db: Session, repo: Repository, *, write: bool = False) -> str:
    if repo.provider != "github" or not repo.integration_id:
        raise Conflict("This needs a repository that is connected through GitHub", code="github_required")
    integration = db.get(Integration, repo.integration_id)
    if integration is None or not integration.external_id or integration.state != "connected":
        raise Unavailable("The GitHub connection is not ready. Reconnect it and try again.")
    from ...adapters.github import GitHubApp

    permissions = {"contents": "write", "pull_requests": "write"} if write else {"contents": "read"}
    return GitHubApp().installation_token(integration.external_id, [repo.full_name.split("/")[-1]], permissions)


def _files_for(db: Session, f: Finding, repo: Repository, commit: str) -> dict[str, str]:
    from ...adapters.github import get_file

    token = github_token(db, repo)
    paths = list(dict.fromkeys(r["path"] for r in f.source_refs if r.get("path")))[:6]
    files, size = {}, 0
    for p in paths:
        try:
            text = get_file(token, repo.full_name, p, commit)
        except (NotFound, Invalid):
            continue
        if size + len(text) > 200_000:
            continue
        files[p], size = text, size + len(text)
    return files


def propose(db: Session, f: Finding, *, repository_id: str | None, patch: str | None, strategy: str, author: str) -> RepairProposal:
    """With `patch`, stores a person's proposal. Without it, asks the repair agent."""
    if f.status == "dismissed" or f.classification in _NOT_A_CODE_DEFECT:
        raise Conflict("Only an open application defect can be repaired")
    repo, commit = pick_repository(db, f, repository_id)
    confidence = Confidence.MEDIUM
    if patch is None:
        patch, strategy, confidence = _draft(db, f, repo, commit)
        author = "llm"
    if len(patch) > MAX_PATCH:
        raise Invalid("The patch is too large")
    diffs = review.parse(patch)
    if not diffs or not any(d.added or d.removed or d.new or d.deleted for d in diffs):
        raise Invalid("This is not a unified diff")
    if any(d.path.startswith("/") or {"..", ".git"} & set(d.path.split("/")) for d in diffs):
        raise Invalid("The patch names a path outside the repository")
    row = RepairProposal(organization_id=f.organization_id, project_id=f.project_id, finding_id=f.id, repository_id=repo.id, base_commit=commit,
                         status="proposed", strategy=strategy, patch=patch, author=author, warnings=review.review(patch), confidence=confidence)
    db.add(row)
    db.flush()
    return row


def _draft(db: Session, f: Finding, repo: Repository, commit: str) -> tuple[str, str, str]:
    from ...agents import runner
    from ...agents.contracts import REPAIR

    if not runner.available():
        raise Unavailable("No language model is configured. Send your own patch instead.", code="llm_not_configured")
    if not f.source_refs:
        raise Conflict("No source location is known for this finding. Investigate it first, or send your own patch.", code="no_source")
    files = _files_for(db, f, repo, commit)
    if not files:
        raise Conflict("The source files of this finding could not be read")
    out = runner.run_agent(
        db, REPAIR, {"finding": {"title": f.title, "description": f.description, "steps": f.reproduction, "expected": f.expected, "actual": f.actual[:4000]},
                     "root_cause": {**f.root_cause, "locations": f.source_refs}, "files": files},
        organization_id=f.organization_id, project_id=f.project_id)
    if out is None:
        raise Unavailable("No proposal could be made. Try again later, or send your own patch.", code="no_proposal")
    if not out.edits:
        raise Conflict(f"No fix was found: {out.strategy}", code="no_proposal")
    return to_patch(out, files), out.strategy, out.confidence


def start_verification(db: Session, p: RepairProposal) -> RepairExecution:
    if p.status not in ("proposed", "verified", "verification_failed"):
        raise Conflict(f"A proposal that is {p.status.replace('_', ' ')} cannot be verified")
    from ..integrations.service import repository_source
    from ..jobs.service import enqueue

    n = db.scalar(select(func.count()).select_from(RepairExecution).where(RepairExecution.proposal_id == p.id)) or 0
    repo = db.get(Repository, p.repository_id)
    job: TestJob = enqueue(
        db, organization_id=p.organization_id, project_id=p.project_id, run_id=None, environment_id=None, operation=Operation.REPAIR_VERIFY,
        input=RepairVerifyInput(source=repository_source(db, repo.id, commit_sha=p.base_commit), patch=p.patch),
        idempotency_key=f"repair:{p.id}:{n + 1}", agent_id=repo.agent_id, repository_id=repo.id)
    row = RepairExecution(organization_id=p.organization_id, proposal_id=p.id, job_id=job.id)
    db.add(row)
    p.status = "verifying"
    db.flush()
    return row


def evaluate(r: RepairVerifyResult) -> tuple[bool | None, str]:
    """(verdict, reason). None = the check itself could not run, which says nothing about the patch."""
    if not r.patch_applied:
        return (None, r.error) if r.error and not r.sandbox else (False, r.error or "The patch does not apply")
    if r.patched is None or r.error:
        return None, r.error or "The tests did not run"
    if r.new_failures:
        return False, f"{len(r.new_failures)} tests fail that passed before"
    if missing := r.patched.get("missing_tests"):
        return False, f"{len(missing)} tests that ran before no longer run"

    def ran(x: dict[str, Any] | None) -> int:
        return int((x or {}).get("passed") or 0) + int((x or {}).get("failed") or 0)

    clean = r.patched.get("exit_code") == 0
    if not ran(r.patched):
        if clean and r.patched.get("parsed") is False:
            return True, "The test command succeeds with the patch. Individual test results are not available"
        return None, "The repository has no tests that could be run"
    if not clean and (r.baseline is None or r.baseline.get("exit_code") == 0):
        return False, "The tests fail with the patch"
    if ran(r.patched) < ran(r.baseline):
        return False, "Fewer tests run with the patch than without it"
    fixed = f" and fixes {len(r.fixed)}" if r.fixed else ""
    return True, f"The patch breaks no test{fixed}"


def on_verify_finished(db: Session, proposal_id: str, result: RepairVerifyResult) -> None:
    p = db.get(RepairProposal, proposal_id)
    if p is None:
        raise NotFound("Repair proposal not found")
    ok, reason = evaluate(result)
    run = db.scalar(select(RepairExecution).where(RepairExecution.proposal_id == p.id).order_by(RepairExecution.id.desc()).limit(1))
    if run:
        run.ok, run.result = ok, {**result.model_dump(mode="json"), "reason": reason}
    if p.status == "verifying":  # it may have been rejected in the meantime
        p.status = "verified" if ok else "proposed" if ok is None else "verification_failed"
        if ok and result.fixed:
            p.confidence = Confidence.HIGH
        if ok:
            from ..notifications.service import notify

            f = db.get(Finding, p.finding_id)
            notify(db, organization_id=p.organization_id, event="repair.approval_requested", title=f"Repair ready for review: {f.title}",
                   body=reason, url=f"/projects/{p.project_id}/repairs/{p.id}", data={"proposal_id": p.id, "finding_id": f.id})
    db.flush()


def approve(db: Session, p: RepairProposal, user_id: str | None, *, acknowledged: bool) -> None:
    if p.status != "verified":
        raise Conflict("Verify the proposal before approving it", code="not_verified")
    if any(w.get("blocking") for w in p.warnings) and not acknowledged:
        raise Conflict("Read the warnings and confirm them with a reason", code="warnings", details=p.warnings)
    p.status, p.decided_by = "approved", user_id


def open_pull_request(db: Session, p: RepairProposal) -> dict[str, Any]:
    if p.status != "approved":
        raise Conflict("Approve the proposal first", code="not_approved")
    from ...adapters import github
    from ...adapters.patching import apply_unified_diff

    repo, f = db.get(Repository, p.repository_id), db.get(Finding, p.finding_id)
    token = github_token(db, repo, write=True)
    files = apply_unified_diff(p.patch, lambda path: github.get_file(token, repo.full_name, path, p.base_commit))
    branch = p.branch or f"{github.BRANCH_PREFIX}{p.id.replace('_', '-')}"
    p.branch = branch
    github.create_branch_with_patch(token, repo.full_name, p.base_commit, branch, files, f"Fix: {f.title}\n\nOmniQA finding {f.id}")
    pr = github.open_pull_request(token, repo.full_name, branch, repo.default_branch, f"Fix: {f.title}", _pr_body(db, p, f))
    p.status, p.pull_request_url = "pr_open", pr["html_url"]
    f.status = "triaged" if f.status == "open" else f.status
    return pr


def _pr_body(db: Session, p: RepairProposal, f: Finding) -> str:
    last = db.scalar(select(RepairExecution).where(RepairExecution.proposal_id == p.id, RepairExecution.ok.is_(True)).order_by(RepairExecution.id.desc()).limit(1))
    lines = [f"**Finding:** {f.title} (`{f.id}`, {f.severity}, {f.classification.replace('_', ' ')})", "", "**Change:** " + (p.strategy or "See the diff."), "",
             f"**Tests in the sandbox:** {last.result.get('reason') if last else 'not run'}.",
             "The original scenario has not been repeated against this branch. Deploy it to a test environment and verify the finding there."]
    if p.author == "llm":
        lines += ["", "A language model wrote this patch and a person approved it."]
    if p.warnings:
        lines += ["", "**Review notes**", *(f"- `{w['path']}`: {w['message']}" for w in p.warnings)]
    return "\n".join(lines)

