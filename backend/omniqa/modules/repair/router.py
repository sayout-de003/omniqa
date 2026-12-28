from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict, NotFound
from ...core.pagination import Page, paginate
from ...db.models import Finding, Project, RepairExecution, RepairProposal, Repository, StartConfiguration
from . import replay, service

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


class SuggestedTest(BaseModel):
    path: str
    content: str
    explanation: str
    added: bool = Field(description="It is part of the patch now")


class RepairDetail(RepairOut):
    patch: str
    suggested_test: SuggestedTest | None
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


Argv = Annotated[list[Annotated[str, Field(min_length=1, max_length=2000)]], Field(min_length=1, max_length=50)]


class StartConfigurationIn(BaseModel):
    """How the application starts inside the sandbox. Commands are lists of arguments, not shell text. There is no network
    and no database server, and the project's dependencies are already installed."""

    start_command: Argv
    port: int = Field(ge=1024, le=65535, description="Where the application listens on localhost")
    ready_path: str = Field("/", pattern=r"^/[^\s\\]*$", max_length=500, description="Any answer from this path means that it has started")
    setup_commands: list[Argv] = Field([], max_length=10, description="Run once before the start, such as a build or a migration")
    test_command: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field([], max_length=50, description="Empty = detected")
    environment: dict[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")], Annotated[str, Field(max_length=2000)]] = Field(
        {}, max_length=50, description="Made-up values only")
    accounts_environment_id: str | None = Field(None, description="Environment whose test accounts exist in the application's own test data")


class StartConfigurationOut(StartConfigurationIn):
    repository_id: str
    set_by: str | None
    updated_at: datetime


def _out(p: RepairProposal) -> RepairOut:
    return RepairOut.model_validate(p, from_attributes=True)


def _detail(ctx: Ctx, p: RepairProposal) -> RepairDetail:
    runs = ctx.db.scalars(select(RepairExecution).where(RepairExecution.proposal_id == p.id).order_by(RepairExecution.id.desc()))
    return RepairDetail(**_out(p).model_dump(), patch=p.patch, suggested_test=p.suggested_test, verifications=[VerificationOut.model_validate(r, from_attributes=True) for r in runs])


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


@router.post("/repair-proposals/{proposal_id}/suggest-test")
def suggest_test(proposal_id: str, ctx: Annotated[Ctx, Depends(require("repairs:propose"))]) -> RepairDetail:
    p = ctx.get(RepairProposal, proposal_id)
    service.suggest_test(ctx.db, p)
    ctx.audit("repair.test_suggested", "repair_proposal", p.id, path=p.suggested_test["path"])
    return _detail(ctx, p)


@router.post("/repair-proposals/{proposal_id}/add-suggested-test")
def add_suggested_test(proposal_id: str, ctx: Annotated[Ctx, Depends(require("repairs:propose"))]) -> RepairDetail:
    p = ctx.get(RepairProposal, proposal_id)
    service.add_suggested_test(ctx.db, p)
    ctx.audit("repair.test_added", "repair_proposal", p.id, path=p.suggested_test["path"])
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
        raise Conflict("Close the pull request where your code is hosted instead")
    p.status, p.decided_by = "rejected", ctx.principal.user_id
    ctx.audit("repair.reject", "repair_proposal", p.id, reason=body.reason)
    ctx.db.flush()
    return _detail(ctx, p)


@router.post("/repair-proposals/{proposal_id}/create-pull-request")
def create_pull_request(proposal_id: str, ctx: Annotated[Ctx, Depends(require("repairs:approve"))]) -> RepairDetail:
    p = ctx.get(RepairProposal, proposal_id)
    url = service.open_pull_request(ctx.db, p)
    ctx.audit("repair.pull_request", "repair_proposal", p.id, url=url, branch=p.branch)
    ctx.db.flush()
    return _detail(ctx, p)


# ---------------------------------------------------------------- start configuration
def _config_out(c: StartConfiguration) -> StartConfigurationOut:
    return StartConfigurationOut.model_validate(c, from_attributes=True)


@router.get("/repositories/{repository_id}/start-configuration")
def get_start_configuration(repository_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> StartConfigurationOut | None:
    c = replay.configuration(ctx.db, ctx.get(Repository, repository_id).id)
    return c and _config_out(c)


@router.put("/repositories/{repository_id}/start-configuration")
def put_start_configuration(repository_id: str, body: StartConfigurationIn,
                            ctx: Annotated[Ctx, Depends(require("integrations:manage"))]) -> StartConfigurationOut:
    repo = ctx.get(Repository, repository_id)
    replay.check_configuration(ctx.db, repo, commands=[body.start_command, body.test_command, *body.setup_commands], environment=body.environment,
                               accounts_environment_id=body.accounts_environment_id)
    if body.accounts_environment_id:  # test accounts are handed to the project's own code
        ctx.need("credentials:manage")
    c = replay.configuration(ctx.db, repo.id)
    if c is None:
        c = StartConfiguration(organization_id=ctx.org_id, repository_id=repo.id)
    for k, v in body.model_dump().items():
        setattr(c, k, v)
    c.set_by = ctx.principal.user_id
    ctx.db.add(c)
    ctx.db.flush()
    ctx.audit("repository.start_configuration_set", "repository", repo.id, project_id=repo.project_id, start_command=body.start_command,
              port=body.port, environment=sorted(body.environment))
    return _config_out(c)


@router.delete("/repositories/{repository_id}/start-configuration", status_code=204)
def delete_start_configuration(repository_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    repo = ctx.get(Repository, repository_id)
    c = replay.configuration(ctx.db, repo.id)
    if c is None:
        raise NotFound("This repository has no start configuration")
    ctx.audit("repository.start_configuration_removed", "repository", repo.id, project_id=repo.project_id)
    ctx.db.delete(c)
