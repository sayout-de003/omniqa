"""Repair proposals: draft, verify in the sandbox, approve, open a pull request.

drafting -> proposed -> verifying -> verified | verification_failed -> approved -> pr_open -> merged | closed. A proposal is verified only
by the result of the sandbox job, never by its author.
"""

from typing import Any

from omniqa_contracts.enums import Confidence, FindingClassification, Operation
from omniqa_contracts.protocol import RepairVerifyInput, RepairVerifyResult
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Invalid, NotFound, Unavailable
from ...db.models import (
    AuditEvent,
    Finding,
    RepairExecution,
    RepairProposal,
    Repository,
    RepositorySnapshot,
    TestJob,
)
from . import replay, review
from .drafting import diff_file, new_test, to_patch

MAX_PATCH = 500_000
_OPEN = ("proposed", "verified", "verification_failed")
_NOT_A_CODE_DEFECT = (FindingClassification.FLAKY_TEST, FindingClassification.UNVERIFIED, FindingClassification.INFRASTRUCTURE_FAILURE,
                      FindingClassification.ENVIRONMENT_FAILURE, FindingClassification.EXPECTED_BEHAVIOR)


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


def _files_for(db: Session, f: Finding, repo: Repository, commit: str) -> dict[str, str]:
    return _read_files(db, repo, commit, [r["path"] for r in f.source_refs if r.get("path")])


def _read_files(db: Session, repo: Repository, commit: str, paths: list[str]) -> dict[str, str]:
    from ..integrations.connections import repository_host

    host = repository_host(db, repo)
    files, size = {}, 0
    for p in list(dict.fromkeys(paths))[:6]:
        try:
            text = host.get_file(repo.full_name, p, commit)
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
    if author == "llm" and not any(d.new and review.is_test(d.path) for d in diffs):
        try:
            suggest_test(db, row)
        except (Conflict, Invalid, Unavailable):
            pass  # the fix itself is useful without it, and a person can ask again
    return row


def suggest_test(db: Session, p: RepairProposal) -> None:
    """Asks for one new test file. It stays apart from the patch until a person adds it."""
    from ...agents import runner
    from ...agents.contracts import REGRESSION_TEST

    if p.status not in _OPEN:
        raise Conflict(f"A proposal that is {p.status.replace('_', ' ')} cannot be changed")
    if not runner.available():
        raise Unavailable("No language model is configured. Add a test to your own patch instead.", code="llm_not_configured")
    f, repo = db.get(Finding, p.finding_id), db.get(Repository, p.repository_id)
    paths = [d.path for d in review.parse(p.patch) if not d.new] + [r["path"] for r in f.source_refs if r.get("path")]
    files = _read_files(db, repo, p.base_commit, paths)
    example = _read_files(db, repo, p.base_commit, _similar_tests(db, repo, p.base_commit, paths))
    out = runner.run_agent(
        db, REGRESSION_TEST, {"finding": {"title": f.title, "description": f.description, "steps": f.reproduction, "expected": f.expected, "actual": f.actual[:4000]},
                              "patch": p.patch, "files": files, "example_test": example},
        organization_id=p.organization_id, project_id=p.project_id)
    if out is None:
        raise Unavailable("No test could be suggested. Try again later.", code="no_proposal")
    if not out.path or not out.content.strip():
        raise Conflict(f"No test was suggested: {out.explanation}", code="no_proposal")
    known = {*files, *example, *(d.path for d in review.parse(p.patch))}
    content = new_test(out.path, out.content, known)
    if _read_files(db, repo, p.base_commit, [out.path]):
        raise Conflict("The suggested test would replace an existing file. Try again.", code="no_proposal")
    p.suggested_test = {"path": out.path, "content": content, "explanation": out.explanation, "added": False}
    db.flush()


def _similar_tests(db: Session, repo: Repository, commit: str, paths: list[str]) -> list[str]:
    """One existing test as an example: best one that covers a changed file, else one in the same language."""
    from omniqa_contracts.discovery import AnalysisBundle

    from ..evidence.service import read_bytes

    snap = db.scalar(select(RepositorySnapshot).where(RepositorySnapshot.repository_id == repo.id, RepositorySnapshot.commit_sha == commit,
                                                      RepositorySnapshot.bundle_evidence_id.is_not(None)).order_by(RepositorySnapshot.id.desc()).limit(1))
    if snap is None:
        return []
    endings = {p.rsplit(".", 1)[-1] for p in paths}
    tests = [t for t in AnalysisBundle.model_validate_json(read_bytes(db, snap.bundle_evidence_id)).tests
             if t.ref.path.rsplit(".", 1)[-1] in endings and t.ref.path not in paths]
    tests.sort(key=lambda t: not any(c.split("::")[0] in paths for c in t.covers))
    return [tests[0].ref.path] if tests else []


def add_suggested_test(db: Session, p: RepairProposal) -> None:
    """The patch is a different one now, so it has to be verified again."""
    if p.status not in _OPEN:
        raise Conflict(f"A proposal that is {p.status.replace('_', ' ')} cannot be changed")
    s = p.suggested_test
    if not s or s.get("added"):
        raise Conflict("There is no suggested test to add")
    if any(d.path == s["path"] for d in review.parse(p.patch)):
        raise Conflict("The patch already has a file with this name")
    patch = (p.patch if p.patch.endswith("\n") else p.patch + "\n") + diff_file(s["path"], None, s["content"])
    if len(patch) > MAX_PATCH:
        raise Invalid("The patch is too large")
    p.patch, p.warnings, p.status = patch, review.review(patch), "proposed"
    p.suggested_test = {**s, "added": True}
    db.flush()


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
    if p.status not in _OPEN:
        raise Conflict(f"A proposal that is {p.status.replace('_', ' ')} cannot be verified")
    from ..integrations.service import repository_source
    from ..jobs.service import enqueue

    n = db.scalar(select(func.count()).select_from(RepairExecution).where(RepairExecution.proposal_id == p.id)) or 0
    repo = db.get(Repository, p.repository_id)
    again = replay.prepare(db, db.get(Finding, p.finding_id), repo)
    config = replay.configuration(db, repo.id)
    job: TestJob = enqueue(
        db, organization_id=p.organization_id, project_id=p.project_id, run_id=None, environment_id=again.environment_id,
        operation=Operation.REPAIR_VERIFY, account_roles=again.roles,
        input=RepairVerifyInput(source=repository_source(db, repo.id, commit_sha=p.base_commit), patch=p.patch, replay=again.target,
                                test_command=(config.test_command or None) if config else None),
        idempotency_key=f"repair:{p.id}:{n + 1}", agent_id=repo.agent_id, repository_id=repo.id)
    row = RepairExecution(organization_id=p.organization_id, proposal_id=p.id, job_id=job.id,
                          result={"replay_note": again.note, "failed_check": again.failed})
    db.add(row)
    p.status = "verifying"
    db.flush()
    return row


def evaluate(r: RepairVerifyResult, failed_check: dict[str, Any] | None = None) -> tuple[bool | None, str]:
    """(verdict, reason). None = the check itself could not run, which says nothing about the patch. The reason always says
    whether the original failure was repeated. `failed_check` is the check that failed originally."""
    ok, reason = _tests(r)
    if not r.patch_applied:
        return ok, reason
    shown, sentence = replay.outcome(r, failed_check)
    if shown in ("still_fails", "broken"):
        ok = False
    elif shown == "fixed" and ok is None and not r.error and not _ran(r.patched):
        ok = True  # there are no tests, and the failure itself is gone
    return ok, f"{reason.rstrip('.')}. {sentence}"


def _ran(x: dict[str, Any] | None) -> int:
    return int((x or {}).get("passed") or 0) + int((x or {}).get("failed") or 0)


def _tests(r: RepairVerifyResult) -> tuple[bool | None, str]:
    if not r.patch_applied:
        return (None, r.error) if r.error and not r.sandbox else (False, r.error or "The patch does not apply")
    if r.patched is None or r.error:
        return None, r.error or "The repository has no tests that could be run"
    if r.new_failures:
        return False, f"{len(r.new_failures)} tests fail that passed before"
    if missing := r.patched.get("missing_tests"):
        return False, f"{len(missing)} tests that ran before no longer run"

    clean = r.patched.get("exit_code") == 0
    if not _ran(r.patched):
        if clean and r.patched.get("parsed") is False:
            return True, "The test command succeeds with the patch. Individual test results are not available"
        return None, "The repository has no tests that could be run"
    if not clean and (r.baseline is None or r.baseline.get("exit_code") == 0):
        return False, "The tests fail with the patch"
    if _ran(r.patched) < _ran(r.baseline):
        return False, "Fewer tests run with the patch than without it"
    fixed = f" and fixes {len(r.fixed)}" if r.fixed else ""
    return True, f"The patch breaks no test{fixed}"


def on_verify_finished(db: Session, proposal_id: str, result: RepairVerifyResult) -> None:
    p = db.get(RepairProposal, proposal_id)
    if p is None:
        raise NotFound("Repair proposal not found")
    run = db.scalar(select(RepairExecution).where(RepairExecution.proposal_id == p.id).order_by(RepairExecution.id.desc()).limit(1))
    planned = (run.result or {}) if run else {}
    result = result.model_copy(update={"replay_note": result.replay_note or planned.get("replay_note") or ""})
    failed_check = planned.get("failed_check")
    ok, reason = evaluate(result, failed_check)
    shown = replay.outcome(result, failed_check)[0]
    if run:
        run.ok, run.result = ok, {**result.model_dump(mode="json"), "reason": reason, "original_failure": shown}
    if p.status == "verifying":  # it may have been rejected in the meantime
        p.status = "verified" if ok else "proposed" if ok is None else "verification_failed"
        if ok and (result.fixed or shown == "fixed"):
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


def open_pull_request(db: Session, p: RepairProposal) -> str:
    """Returns its address. A person reviews and merges it: OmniQA has no way to do that."""
    if p.status != "approved":
        raise Conflict("Approve the proposal first", code="not_approved")
    from ...adapters.hosts import BRANCH_PREFIX
    from ...adapters.patching import apply_unified_diff
    from ..integrations.connections import repository_host

    repo, f = db.get(Repository, p.repository_id), db.get(Finding, p.finding_id)
    host = repository_host(db, repo, write=True)
    files = apply_unified_diff(p.patch, lambda path: host.get_file(repo.full_name, path, p.base_commit))
    branch = p.branch or f"{BRANCH_PREFIX}{p.id.replace('_', '-')}"
    p.branch = branch
    host.create_branch_with_patch(repo.full_name, p.base_commit, branch, files, f"Fix: {f.title}\n\nOmniQA finding {f.id}")
    pr = host.open_pull_request(repo.full_name, branch, repo.default_branch, f"Fix: {f.title}", _pr_body(db, p, f))
    p.status, p.pull_request_url = "pr_open", pr.url
    f.status = "triaged" if f.status == "open" else f.status
    return pr.url


def pull_request_changed(db: Session, repository_id: str, *, branch: str, number: int | None, fork: bool, status: str,
                         commit: str) -> str | None:
    """From a webhook: the pull request was merged, closed or reopened. A merge reports the finding as fixed; only a later
    passing run makes it verified. Returns the proposal's id."""
    if fork:  # a stranger's branch can have the same name as ours
        return None
    p = db.scalar(select(RepairProposal).where(
        RepairProposal.repository_id == repository_id, RepairProposal.branch == branch,
        RepairProposal.pull_request_url.is_not(None)).with_for_update())
    if p is None or (p.pull_request_url or "").rstrip("/").rsplit("/", 1)[-1] != str(number):
        return None
    if p.status == status or p.status not in ("pr_open", "closed"):
        return None
    p.status = status
    f = db.get(Finding, p.finding_id)
    if status == "merged" and f.status in ("open", "triaged"):
        f.status = "fixed"
    repo = db.get(Repository, repository_id)
    db.add(AuditEvent(organization_id=p.organization_id, actor_type="system", actor_id=repo.provider, action=f"repair.{status}",
                      target_type="repair_proposal", target_id=p.id, data={"finding_id": f.id, "commit": commit, "url": p.pull_request_url}))
    db.flush()
    return p.id


def _pr_body(db: Session, p: RepairProposal, f: Finding) -> str:
    last = db.scalar(select(RepairExecution).where(RepairExecution.proposal_id == p.id, RepairExecution.ok.is_(True)).order_by(RepairExecution.id.desc()).limit(1))
    lines = [f"**Finding:** {f.title} (`{f.id}`, {f.severity}, {f.classification.replace('_', ' ')})", "", "**Change:** " + (p.strategy or "See the diff."), "",
             f"**Check in the sandbox:** {last.result.get('reason') if last else 'not run'}.",
             "The scenario has not been run against a deployment of this branch. Deploy it to a test environment and verify the finding there."
             if last and last.result.get("original_failure") == "fixed" else
             "It is not shown that this change fixes the original failure. Deploy it to a test environment and verify the finding there."]
    if p.author == "llm":
        lines += ["", "A language model wrote this patch and a person approved it."]
    if p.warnings:
        lines += ["", "**Review notes**", *(f"- `{w['path']}`: {w['message']}" for w in p.warnings)]
    return "\n".join(lines)

