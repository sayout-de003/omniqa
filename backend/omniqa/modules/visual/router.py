"""Approved pictures that later runs are compared with."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from omniqa_contracts.enums import EvidenceType
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Invalid, NotFound
from ...core.pagination import Page, paginate
from ...db.models import Environment, EvidenceAsset, Project, TestRun, VisualBaseline

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("projects:read"))]
Approver = Annotated[Ctx, Depends(require("scenarios:approve"))]


class Baseline(BaseModel):
    id: str
    environment_id: str
    url: str
    view: str
    evidence_id: str
    approved_by: str | None
    updated_at: datetime


class BaselinePage(BaseModel):
    items: list[Baseline]
    next_cursor: str | None


class Candidate(BaseModel):
    evidence_id: str
    url: str
    view: str
    component: str | None
    role: str | None
    status: Literal["new", "same", "changed", "approved"]
    baseline_evidence_id: str | None
    diff_evidence_id: str | None


class Approval(BaseModel):
    evidence_ids: list[str] = Field(min_length=1, max_length=200)


def _out(b: VisualBaseline) -> Baseline:
    return Baseline(id=b.id, environment_id=b.environment_id, url=b.url, view=b.viewport, evidence_id=b.evidence_id,
                    approved_by=b.approved_by, updated_at=b.updated_at)


@router.get("/projects/{project_id}/visual/baselines")
def list_baselines(project_id: str, ctx: Reader, page: Page, environment_id: str | None = None) -> BaselinePage:
    """`view` is `<width>x<height>`, then `;dark`, `;reduced-motion` or `;c-<hash>` for a theme, less motion or a component."""
    ctx.get(Project, project_id)
    stmt = select(VisualBaseline).where(VisualBaseline.organization_id == ctx.org_id, VisualBaseline.project_id == project_id)
    if environment_id:
        stmt = stmt.where(VisualBaseline.environment_id == environment_id)
    return paginate(ctx.db, stmt, VisualBaseline, page, _out)


@router.get("/test-runs/{run_id}/visual/candidates")
def list_candidates(run_id: str, ctx: Reader) -> list[Candidate]:
    """The pictures this run took, each compared with the baseline that is approved now."""
    run = ctx.get(TestRun, run_id)
    assets = list(ctx.db.scalars(select(EvidenceAsset).where(
        EvidenceAsset.run_id == run.id, EvidenceAsset.organization_id == ctx.org_id,
        EvidenceAsset.type.in_([EvidenceType.SCREENSHOT, EvidenceType.VISUAL_DIFF])).order_by(EvidenceAsset.id)))
    baselines = {(b.url, b.viewport): b for b in ctx.db.scalars(select(VisualBaseline).where(
        VisualBaseline.organization_id == ctx.org_id, VisualBaseline.environment_id == run.environment_id))}
    diffs = {(a.data.get("url"), a.data.get("viewport"), a.data.get("role")): a.id for a in assets if a.type == EvidenceType.VISUAL_DIFF}
    out = []
    for a in assets:
        if not a.data.get("baseline_candidate"):
            continue
        url, view, role = (a.data.get(k) for k in ("url", "viewport", "role"))
        known, diff = baselines.get((url, view)), diffs.get((url, view, role))
        status = "new" if known is None else "approved" if known.evidence_id == a.id else "changed" if diff else "same"
        if status == "same" and known.updated_at > a.created_at:
            status = "new"  # the baseline is younger than the picture, so the two were never compared
        out.append(Candidate(evidence_id=a.id, url=url, view=view, component=a.data.get("component"), role=role, status=status,
                             baseline_evidence_id=known.evidence_id if known else None, diff_evidence_id=diff))
    return out


@router.post("/projects/{project_id}/visual/baselines")
def approve(project_id: str, body: Approval, ctx: Approver) -> list[Baseline]:
    """Makes these pictures the baselines of their pages. An earlier baseline of the same page and view is replaced."""
    ctx.get(Project, project_id)
    out = []
    for id_ in dict.fromkeys(body.evidence_ids):
        asset = ctx.get(EvidenceAsset, id_)
        if asset.project_id != project_id:
            raise NotFound("Evidence not found")
        if not asset.data.get("baseline_candidate") or not asset.environment_id or ctx.get(Environment, asset.environment_id) is None:
            raise Invalid("Only a picture from a visual check can become a baseline.")
        url, view = str(asset.data["url"]), str(asset.data["viewport"])
        row = ctx.db.scalar(select(VisualBaseline).where(
            VisualBaseline.environment_id == asset.environment_id, VisualBaseline.url == url, VisualBaseline.viewport == view))
        if row is None:
            row = VisualBaseline(organization_id=ctx.org_id, project_id=project_id, environment_id=asset.environment_id, url=url,
                                 viewport=view, evidence_id=asset.id)
            ctx.db.add(row)
        row.evidence_id, row.approved_by = asset.id, ctx.principal.id if ctx.principal.kind != "api_key" else None
        ctx.db.flush()
        ctx.audit("visual_baseline.approve", "visual_baseline", row.id, evidence_id=asset.id, url=url, view=view)
        out.append(_out(row))
    return out


@router.delete("/visual/baselines/{baseline_id}", status_code=204)
def delete(baseline_id: str, ctx: Approver) -> None:
    row = ctx.get(VisualBaseline, baseline_id)
    ctx.audit("visual_baseline.delete", "visual_baseline", row.id, url=row.url, view=row.viewport)
    ctx.db.delete(row)
