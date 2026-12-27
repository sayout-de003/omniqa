from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict, NotFound
from ...core.pagination import Page, paginate
from ...db.models import Finding, Project, RepairExecution, RepairProposal, Repository
from . import service

router = APIRouter()


class RepairOut(BaseModel):
    id: str
    project_id: str
    finding_id: str
    repository_id: str
    base_commit: str
    status: str
    strategy: str
    author: str
    warnings: list[dict[str, Any]]
    confidence: str
    decided_by: str | None
    branch: str | None
    pull_request_url: str | None
    created_at: datetime
    updated_at: datetime


class VerificationOut(BaseModel):
    id: str
    job_id: str | None
    ok: bool | None
    result: dict[str, Any]
    created_at: datetime


class RepairDetail(RepairOut):
    patch: str
    verifications: list[VerificationOut]


class RepairList(BaseModel):
    items: list[RepairOut]
    next_cursor: str | None


class ProposeBody(BaseModel):
    patch: str | None = Field(None, description="Unified diff. OmniQA drafts one when absent")
    strategy: str = Field("", max_length=5000)
    repository_id: str | None = None


class ApproveBody(BaseModel):
    acknowledge_warnings: bool = False
    reason: str = Field("", max_length=2000)

    @model_validator(mode="after")
    def _reason(self):
        if self.acknowledge_warnings and len(self.reason.strip()) < 3:
            raise ValueError("give a reason for accepting the warnings")
        return self


class RejectBody(BaseModel):
    reason: str = Field("", max_length=2000)


def _out(p: RepairProposal) -> RepairOut:
    return RepairOut.model_validate(p, from_attributes=True)


def _detail(ctx: Ctx, p: RepairProposal) -> RepairDetail:
    runs = ctx.db.scalars(select(RepairExecution).where(RepairExecution.proposal_id == p.id).order_by(RepairExecution.id.desc()))
    return RepairDetail(**_out(p).model_dump(), patch=p.patch, verifications=[VerificationOut.model_validate(r, from_attributes=True) for r in runs])


@router.post("/findings/{finding_id}/repair-proposals", status_code=201)
def propose(finding_id: str, body: ProposeBody, ctx: Annotated[Ctx, Depends(require("repairs:propose"))]) -> RepairDetail:
    f = ctx.get(Finding, finding_id)
    if body.repository_id and ctx.get(Repository, body.repository_id).project_id != f.project_id:
        raise NotFound("Repository not found")
    p = service.propose(ctx.db, f, repository_id=body.repository_id, patch=body.patch, strategy=body.strategy, author=ctx.principal.id)
    ctx.audit("repair.propose", "repair_proposal", p.id, finding_id=f.id, author=p.author)
    return _detail(ctx, p)


@router.get("/projects/{project_id}/repair-proposals", response_model=RepairList)
def list_proposals(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))], status: str | None = None, finding_id: str | None = None):
    ctx.get(Project, project_id)
    stmt = select(RepairProposal).where(RepairProposal.project_id == project_id, RepairProposal.organization_id == ctx.org_id)
    if status:
        stmt = stmt.where(RepairProposal.status == status)
    if finding_id:
        stmt = stmt.where(RepairProposal.finding_id == finding_id)
    return paginate(ctx.db, stmt, RepairProposal, page, _out)


@router.get("/repair-proposals/{proposal_id}")
def get_proposal(proposal_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> RepairDetail:
    return _detail(ctx, ctx.get(RepairProposal, proposal_id))


@router.post("/repair-proposals/{proposal_id}/verify", status_code=202)
def verify(proposal_id: str, ctx: Annotated[Ctx, Depends(require("repairs:propose"))]) -> RepairDetail:
    p = ctx.get(RepairProposal, proposal_id)
    run = service.start_verification(ctx.db, p)
    ctx.audit("repair.verify", "repair_proposal", p.id, job_id=run.job_id)
    ctx.db.flush()
    return _detail(ctx, p)


@router.post("/repair-proposals/{proposal_id}/approve")
def approve(proposal_id: str, body: ApproveBody, ctx: Annotated[Ctx, Depends(require("repairs:approve"))]) -> RepairDetail:
    p = ctx.get(RepairProposal, proposal_id)
    service.approve(ctx.db, p, ctx.principal.user_id, acknowledged=body.acknowledge_warnings)
    ctx.audit("repair.approve", "repair_proposal", p.id, reason=body.reason, warnings=[w["rule"] for w in p.warnings])
    ctx.db.flush()
    return _detail(ctx, p)


@router.post("/repair-proposals/{proposal_id}/reject")
def reject(proposal_id: str, body: RejectBody, ctx: Annotated[Ctx, Depends(require("repairs:approve"))]) -> RepairDetail:
    p = ctx.get(RepairProposal, proposal_id)
    if p.status in ("pr_open", "merged"):
        raise Conflict("Close the pull request on GitHub instead")
    p.status, p.decided_by = "rejected", ctx.principal.user_id
    ctx.audit("repair.reject", "repair_proposal", p.id, reason=body.reason)
    ctx.db.flush()
    return _detail(ctx, p)


@router.post("/repair-proposals/{proposal_id}/create-pull-request")
def create_pull_request(proposal_id: str, ctx: Annotated[Ctx, Depends(require("repairs:approve"))]) -> RepairDetail:
    p = ctx.get(RepairProposal, proposal_id)
    pr = service.open_pull_request(ctx.db, p)
    ctx.audit("repair.pull_request", "repair_proposal", p.id, url=pr["html_url"], branch=p.branch)
    ctx.db.flush()
    return _detail(ctx, p)
