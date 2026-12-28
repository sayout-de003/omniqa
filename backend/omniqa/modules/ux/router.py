"""What the UX review of a project found, and what it could not judge."""

from collections import defaultdict
from typing import Annotated

from fastapi import APIRouter, Depends
from omniqa_contracts.enums import FindingClassification
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import NotFound
from ...db.models import Finding, FindingEvidence, Project, TestRun, Walkthrough
from . import schemas as s

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("projects:read"))]
_CLOSED = ("dismissed", "fixed", "verified_fixed")


def _item(f: Finding, evidence: list[str]) -> s.UxItem:
    about = (f.root_cause or {}).get("ux") or {}
    return s.UxItem(
        finding_id=f.id, title=f.title, detail=f.description, why=f.impact, suggestion=f.remediation, criterion=about.get("criterion", ""),
        classification=f.classification, severity=f.severity, confidence=f.confidence, evidence_level=f.evidence_level, status=f.status,
        measured=about.get("measured") or [], screens=about.get("screens") or [], elements=about.get("elements") or [], evidence_ids=evidence)


@router.get("/projects/{project_id}/ux")
def get_ux(project_id: str, ctx: Reader, run_id: str | None = None) -> s.UxOverview:
    """The newest review, or the one of `run_id`. Findings that were closed or dismissed since are left out. The
    walkthroughs are always the newest ones."""
    ctx.get(Project, project_id)
    if run_id:
        run = ctx.get(TestRun, run_id)
        if run.project_id != project_id:
            raise NotFound("Run not found")
    else:
        run = ctx.db.scalar(select(TestRun).where(TestRun.organization_id == ctx.org_id, TestRun.project_id == project_id, TestRun.summary.has_key("ux"))
                            .order_by(TestRun.id.desc()).limit(1))
    about = (run.summary.get("ux") if run else None) or {}
    found = {f.id: f for f in ctx.db.scalars(select(Finding).where(
        Finding.organization_id == ctx.org_id, Finding.project_id == project_id, Finding.id.in_(about.get("finding_ids") or []),
        Finding.status.not_in(_CLOSED)))}
    evidence: dict[str, list[str]] = defaultdict(list)
    for finding_id, evidence_id in ctx.db.execute(select(FindingEvidence.finding_id, FindingEvidence.evidence_id).where(
            FindingEvidence.organization_id == ctx.org_id, FindingEvidence.finding_id.in_(list(found))).order_by(FindingEvidence.id)):
        evidence[finding_id].append(evidence_id)
    concerns, improvements, defects = [], [], []
    for id_ in about.get("finding_ids") or []:
        if (f := found.get(id_)) is None or (f.verification or {}).get("verdict") == "rejected":
            continue
        group = {FindingClassification.UX_CONCERN: concerns, FindingClassification.IMPROVEMENT: improvements}.get(f.classification, defects)
        group.append(_item(f, evidence[id_]))
    walks = ctx.db.scalars(select(Walkthrough).where(Walkthrough.organization_id == ctx.org_id, Walkthrough.project_id == project_id)
                           .order_by(Walkthrough.key).limit(50))
    return s.UxOverview(
        run_id=run.id if run else None, pages=about.get("pages", 0), screens=about.get("screens", 0), model=about.get("model", "not_needed"),
        concerns=concerns, improvements=improvements, defects=defects,
        walkthroughs=[s.WalkthroughOut(id=w.id, run_id=w.run_id, key=w.key, goal=w.goal, persona=w.persona, author=w.author, steps=w.steps, updated_at=w.updated_at)
                      for w in walks],
        not_reviewed=about.get("not_reviewed") or [], more_not_reviewed=about.get("more_not_reviewed", 0), suppressed=about.get("suppressed") or [])
