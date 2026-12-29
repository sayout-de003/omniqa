from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from omniqa_contracts.enums import FindingClassification, Severity
from omniqa_contracts.quality import Dimension
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict, NotFound
from ...core.pagination import Page, paginate
from ...db.models import (
    EvidenceAsset,
    Finding,
    FindingEvidence,
    Membership,
    Project,
    RepairProposal,
    Scenario,
)
from . import classify, compatibility, counting, reviews, service

router = APIRouter()


class FindingOut(BaseModel):
    id: str
    project_id: str
    environment_id: str | None
    feature_id: str | None
    scenario_id: str | None
    first_run_id: str | None
    last_run_id: str | None
    title: str
    description: str
    classification: str
    severity: str
    confidence: str
    evidence_level: str
    status: str
    page_url: str
    reproduced_count: int
    attempted_count: int
    application_version: str | None
    commit_sha: str | None
    assignee_id: str | None
    dimension: str = Field("", description="quality.Dimension")
    verdict: str = Field("", description="Of the second look: upheld, doubtful or rejected. Empty = not looked at")
    agent_leaning: str = Field("", description="Of the newest review by an AI agent: defect, not_a_defect or unclear. It decides nothing")
    same_cause_as: str | None = Field(None, description="The finding that counts for this cause")
    counts: bool = Field(True, description="False for rejected findings, advice, intended behaviour and repeated causes")
    created_at: datetime
    updated_at: datetime


def _out(f: Finding) -> FindingOut:
    return FindingOut.model_validate(f, from_attributes=True).model_copy(update={
        "verdict": (f.verification or {}).get("verdict", ""), "agent_leaning": reviews.leaning(f), "same_cause_as": (f.root_cause or {}).get(counting.LINK), "counts": counting.counts(f)})


class FindingList(BaseModel):
    items: list[FindingOut]
    next_cursor: str | None


class EvidenceRef(BaseModel):
    id: str
    type: str
    label: str
    mime_type: str
    run_id: str | None
    created_at: datetime


class FindingDetail(FindingOut):
    expected: str
    actual: str
    reproduction: list[Any]
    source_refs: list[Any]
    root_cause: dict[str, Any]
    remediation: str
    dismiss_reason: str
    impact: str
    verification: dict[str, Any] = Field(description="verdict, reason, checks [{name, passed, detail}], before, opinion, reviews")
    evidence: list[EvidenceRef]
    repair_proposal_ids: list[str]


class FindingPatch(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=300)
    severity: Severity | None = None
    status: Literal["open", "triaged", "fixed"] | None = None
    remediation: str | None = Field(None, max_length=10000)
    assignee_id: str | None = None


class Dismissal(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)


class VerifyStarted(BaseModel):
    run_id: str


_SECURITY = FindingClassification.SECURITY_VULNERABILITY


def _get(ctx: Ctx, finding_id: str, *, write: bool = False) -> Finding:
    f = ctx.get(Finding, finding_id)
    if write and f.classification == _SECURITY:
        ctx.need("security:manage")
    return f


def _detail(ctx: Ctx, f: Finding) -> FindingDetail:
    evidence = ctx.db.scalars(select(EvidenceAsset).join(FindingEvidence, FindingEvidence.evidence_id == EvidenceAsset.id).where(
        FindingEvidence.finding_id == f.id).order_by(EvidenceAsset.id))
    base = _out(f).model_dump()
    return FindingDetail(**base, **{k: getattr(f, k) for k in ("expected", "actual", "reproduction", "source_refs", "root_cause", "remediation", "dismiss_reason", "impact", "verification")},
                         evidence=[EvidenceRef.model_validate(e, from_attributes=True) for e in evidence],
                         repair_proposal_ids=list(ctx.db.scalars(select(RepairProposal.id).where(RepairProposal.finding_id == f.id).order_by(RepairProposal.id.desc()))))


@router.get("/projects/{project_id}/findings", response_model=FindingList)
def list_findings(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))],
                  status: str | None = None, severity: Severity | None = None, classification: FindingClassification | None = None,
                  confidence: str | None = None, run_id: str | None = None, feature_id: str | None = None, assignee_id: str | None = None, q: str | None = None,
                  dimension: Dimension | None = None, verdict: Literal["upheld", "doubtful", "rejected"] | None = None, counted: bool | None = None):
    ctx.get(Project, project_id)
    stmt = select(Finding).where(Finding.project_id == project_id, Finding.organization_id == ctx.org_id)
    for column, value in ((Finding.status, status), (Finding.severity, severity), (Finding.classification, classification), (Finding.confidence, confidence),
                          (Finding.last_run_id, run_id), (Finding.feature_id, feature_id), (Finding.assignee_id, assignee_id),
                          (Finding.dimension, dimension), (Finding.verification["verdict"].astext, verdict)):
        if value is not None:
            stmt = stmt.where(column == value)
    if counted is not None:
        stmt = stmt.where(counting.counted() if counted else ~counting.counted())
    if q:
        stmt = stmt.where(Finding.title.icontains(q, autoescape=True))
    return paginate(ctx.db, stmt, Finding, page, _out)


@router.get("/findings/{finding_id}")
def get_finding(finding_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> FindingDetail:
    return _detail(ctx, _get(ctx, finding_id))


@router.patch("/findings/{finding_id}")
def update_finding(finding_id: str, body: FindingPatch, ctx: Annotated[Ctx, Depends(require("findings:write"))]) -> FindingDetail:
    f = _get(ctx, finding_id, write=True)
    changes = body.model_dump(exclude_unset=True)
    if changes.get("assignee_id") and not ctx.db.scalar(select(Membership.id).where(
            Membership.user_id == changes["assignee_id"], Membership.organization_id == ctx.org_id)):
        raise NotFound("Member not found")
    for k, v in changes.items():
        if v is not None or k == "assignee_id":
            setattr(f, k, v)
    if f.status == "fixed":
        counting.release(ctx.db, f)
    ctx.audit("finding.update", "finding", f.id, **body.model_dump(exclude_unset=True, mode="json"))
    ctx.db.flush()
    return _detail(ctx, f)


@router.post("/findings/{finding_id}/investigate")
def investigate(finding_id: str, ctx: Annotated[Ctx, Depends(require("findings:write"))]) -> FindingDetail:
    """Correlates the stored failure with the newest source analysis. It does not run the application again."""
    f = _get(ctx, finding_id, write=True)
    index = service.source_index(ctx.db, f.project_id)
    if index is None:
        raise Conflict("Connect and analyze a repository first", code="analysis_required")
    c = service.recorrelate(ctx.db, f, index)
    if c.locations:
        f.source_refs = [x.dump() for x in c.locations]
    link = {k: v for k, v in f.root_cause.items() if k == counting.LINK}
    found = c.root_cause() or {k: v for k, v in f.root_cause.items() if k != "hypothesis"}
    f.root_cause = classify.causes(found, expected=f.expected, actual=f.actual, title=f.title, reproduced=f.reproduced_count > 1) | link
    service.hypothesize(ctx.db, f, index=index)
    ctx.audit("finding.investigate", "finding", f.id)
    ctx.db.flush()
    return _detail(ctx, f)


@router.post("/findings/{finding_id}/verify", status_code=202)
def verify(finding_id: str, ctx: Annotated[Ctx, Depends(require("runs:execute"))]) -> VerifyStarted:
    """Runs the scenario of the finding again in its environment."""
    from ..test_runs.service import create_run, start_workflow

    f = _get(ctx, finding_id)
    scenario = ctx.db.get(Scenario, f.scenario_id) if f.scenario_id else None
    if scenario is None or f.environment_id is None:
        raise Conflict("This finding has no scenario to repeat. Start a new run instead.", code="no_scenario")
    run = create_run(ctx.db, organization_id=ctx.org_id, project_id=f.project_id, environment_id=f.environment_id, kind="verify",
                     trigger="api" if ctx.principal.kind == "api_key" else "manual", config={
                         "scenario_ids": [scenario.id], "finding_id": f.id, **compatibility.config_for(f.key, scenario.id)}, created_by=ctx.principal.id)
    ctx.audit("finding.verify", "finding", f.id, run_id=run.id)
    ctx.db.commit()
    start_workflow(run)
    return VerifyStarted(run_id=run.id)


@router.post("/findings/{finding_id}/reviews", status_code=201)
def review(finding_id: str, body: reviews.ReviewIn, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> FindingDetail:
    """What an AI agent thinks after it tried to prove the finding wrong. People see it beside the finding, and they decide."""
    f = _get(ctx, finding_id)
    reviews.add(f, body)
    ctx.audit("finding.review", "finding", f.id, leaning=body.leaning)
    ctx.db.flush()
    return _detail(ctx, f)


@router.post("/findings/{finding_id}/dismiss")
def dismiss(finding_id: str, body: Dismissal, ctx: Annotated[Ctx, Depends(require("findings:write"))]) -> FindingDetail:
    f = _get(ctx, finding_id, write=True)
    f.status, f.dismiss_reason = "dismissed", body.reason
    counting.release(ctx.db, f)
    ctx.audit("finding.dismiss", "finding", f.id, reason=body.reason)
    ctx.db.flush()
    return _detail(ctx, f)
