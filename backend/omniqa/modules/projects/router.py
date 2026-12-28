from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from omniqa_contracts.enums import Autonomy
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select

from ...core.context import Ctx, organization_policies, require
from ...core.errors import Conflict, Invalid
from ...core.pagination import Page, PageOut, paginate
from ...core.storage import get_storage
from ...db.models import (
    AuditEvent,
    Environment,
    EvidenceAsset,
    Feature,
    Finding,
    Project,
    Repository,
    RepositorySnapshot,
    Scenario,
    TestRun,
    User,
    Workspace,
    now,
)

router = APIRouter(prefix="/projects")


class Budgets(BaseModel):
    """Per-job limits, then monthly limits per meter."""

    model_config = ConfigDict(extra="forbid")
    timeout_seconds: int | None = Field(None, ge=10, le=3600)
    max_actions: int | None = Field(None, ge=1, le=2000)
    max_depth: int | None = Field(None, ge=1, le=30)
    max_states: int | None = Field(None, ge=1, le=1000)
    monthly_browser_seconds: float | None = Field(None, ge=0)
    monthly_desktop_seconds: float | None = Field(None, ge=0)
    monthly_mobile_seconds: float | None = Field(None, ge=0)
    monthly_api_requests: float | None = Field(None, ge=0)
    monthly_analysis_seconds: float | None = Field(None, ge=0)
    monthly_sandbox_seconds: float | None = Field(None, ge=0)
    monthly_llm_input_tokens: float | None = Field(None, ge=0)
    monthly_llm_output_tokens: float | None = Field(None, ge=0)
    monthly_evidence_bytes: float | None = Field(None, ge=0)
    monthly_video_seconds: float | None = Field(None, ge=0)
    monthly_load_requests: float | None = Field(None, ge=0)


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field("", max_length=5000)
    workspace_id: str | None = Field(None, description="Default: the oldest workspace")
    autonomy: Autonomy = Autonomy.TEST
    budgets: Budgets = Budgets()
    quality_gate: dict[str, Any] = Field({}, description="Rules evaluated at the end of a run")
    exclude_patterns: list[Annotated[str, Field(max_length=300)]] = Field([], max_length=100)


class ProjectPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    description: str | None = Field(None, max_length=5000)
    workspace_id: str | None = None
    autonomy: Autonomy | None = None
    budgets: Budgets | None = None
    quality_gate: dict[str, Any] | None = None
    exclude_patterns: list[Annotated[str, Field(max_length=300)]] | None = Field(None, max_length=100)
    archived: bool | None = None


class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    workspace_id: str
    name: str
    description: str
    state: str
    autonomy: str
    budgets: dict[str, Any]
    quality_gate: dict[str, Any]
    exclude_patterns: list[str]
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class RunBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    kind: str
    trigger: str
    status: str
    branch: str | None
    commit_sha: str | None
    summary: dict[str, Any]
    gate: dict[str, Any]
    created_at: datetime
    finished_at: datetime | None


class ConnectionBrief(BaseModel):
    id: str
    name: str
    state: str
    state_detail: str


class SnapshotBrief(BaseModel):
    repository_id: str
    commit_sha: str | None
    branch: str | None
    created_at: datetime


class OverviewOut(BaseModel):
    project: ProjectOut
    environments: list[ConnectionBrief]
    repositories: list[ConnectionBrief]
    features_by_status: dict[str, int]
    features_without_scenarios: int = Field(description="Features that no active scenario covers")
    scenarios_by_state: dict[str, int]
    open_findings_by_severity: dict[str, int]
    confirmed_open_findings: int
    latest_run: RunBrief | None
    recent_runs: list[RunBrief]
    recent_commits: list[SnapshotBrief]


class ActivityItem(BaseModel):
    id: str
    kind: str = Field(description="audit | run")
    action: str
    actor: str = Field(description="Name, or 'API key', 'worker', 'system'")
    target_type: str
    target_id: str
    at: datetime


def _check_gate(gate: dict[str, Any] | None) -> None:
    if gate and len(str(gate)) > 20_000:
        raise Invalid("The quality gate is too large.")


@router.post("", response_model=ProjectOut, status_code=201)
def create_project(body: ProjectIn, ctx: Annotated[Ctx, Depends(require("projects:write"))]):
    from ..usage.service import check_count_limit

    _check_gate(body.quality_gate)
    policies = organization_policies(ctx)
    if "autonomy" in body.model_fields_set:
        policies.check_autonomy(body.autonomy)
    else:
        body.autonomy = policies.cap_autonomy(body.autonomy)
    check_count_limit(ctx.db, ctx.org_id, "projects")
    if body.workspace_id:
        ws = ctx.get(Workspace, body.workspace_id)
    else:
        ws = ctx.db.scalar(select(Workspace).where(Workspace.organization_id == ctx.org_id).order_by(Workspace.id).limit(1))
        if ws is None:
            raise Conflict("Create a workspace first.")
    row = Project(organization_id=ctx.org_id, workspace_id=ws.id,
                  budgets=body.budgets.model_dump(exclude_none=True),
                  **body.model_dump(exclude={"workspace_id", "budgets"}, mode="json"))
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("project.created", "project", row.id, project_id=row.id, name=row.name)
    return row


@router.get("", response_model=PageOut[ProjectOut])
def list_projects(page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))],
                  workspace_id: str | None = None, archived: bool = False,
                  q: Annotated[str | None, Query(max_length=100)] = None):
    stmt = select(Project).where(Project.organization_id == ctx.org_id,
                                 Project.archived_at.is_not(None) if archived else Project.archived_at.is_(None))
    if workspace_id:
        stmt = stmt.where(Project.workspace_id == workspace_id)
    if q:
        stmt = stmt.where(Project.name.icontains(q, autoescape=True))
    return paginate(ctx.db, stmt, Project, page, ProjectOut.model_validate)


@router.get("/{project_id}", response_model=ProjectOut)
def get_project(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    return ctx.get(Project, project_id)


@router.patch("/{project_id}", response_model=ProjectOut)
def update_project(project_id: str, body: ProjectPatch, ctx: Annotated[Ctx, Depends(require("projects:write"))]):
    row = ctx.get(Project, project_id)
    changes = body.model_dump(exclude_none=True, exclude={"archived"}, mode="json")
    _check_gate(body.quality_gate)
    if body.workspace_id:
        ctx.get(Workspace, body.workspace_id)
    if body.autonomy:
        organization_policies(ctx).check_autonomy(body.autonomy)
    for k, v in changes.items():
        setattr(row, k, v)
    if body.archived is False and row.archived_at:
        from ..usage.service import check_count_limit

        check_count_limit(ctx.db, ctx.org_id, "projects")
        row.archived_at = None
    elif body.archived:
        row.archived_at = row.archived_at or now()
    ctx.audit("project.updated", "project", row.id, project_id=row.id, changed=sorted(body.model_fields_set))
    return row


def _delete_objects(keys: list[str]) -> None:
    for key in keys:
        get_storage().delete(key)


@router.delete("/{project_id}", status_code=204)
def delete_project(project_id: str, tasks: BackgroundTasks, ctx: Annotated[Ctx, Depends(require("projects:delete"))]):
    row = ctx.get(Project, project_id)
    if ctx.db.scalar(select(TestRun.id).where(TestRun.project_id == row.id, TestRun.finished_at.is_(None),
                                              TestRun.status.not_in(["completed", "partial", "failed", "cancelled"]))
                     .limit(1)):
        raise Conflict("Cancel the project's active runs first.", code="active_runs")
    mine = set(ctx.db.scalars(select(EvidenceAsset.storage_key).where(EvidenceAsset.project_id == row.id)))
    # Objects can be shared between projects when storage deduplicates by content.
    shared = set(ctx.db.scalars(select(EvidenceAsset.storage_key).where(
        EvidenceAsset.project_id != row.id, EvidenceAsset.storage_key.in_(mine)))) if mine else set()
    ctx.audit("project.deleted", "project", row.id, name=row.name)
    ctx.db.delete(row)
    tasks.add_task(_delete_objects, sorted(mine - shared))  # after the commit


@router.get("/{project_id}/overview", response_model=OverviewOut)
def project_overview(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    project = ctx.get(Project, project_id)
    db = ctx.db

    def counts(column, *where) -> dict[str, int]:
        return {k: n for k, n in db.execute(select(column, func.count()).where(*where).group_by(column))}

    from ..defect_intelligence.counting import counted

    is_open = (Finding.project_id == project.id, Finding.status.in_(["open", "triaged"]), counted())
    covered = select(Scenario.feature_id).where(
        Scenario.project_id == project.id, Scenario.feature_id.is_not(None),
        Scenario.state.not_in(["archived", "disabled"]))
    runs = db.scalars(select(TestRun).where(TestRun.project_id == project.id)
                      .order_by(TestRun.created_at.desc()).limit(10)).all()
    envs = db.scalars(select(Environment).where(Environment.project_id == project.id).order_by(Environment.id))
    repos = db.scalars(select(Repository).where(Repository.project_id == project.id).order_by(Repository.id)).all()
    snaps = db.scalars(select(RepositorySnapshot).where(RepositorySnapshot.repository_id.in_([r.id for r in repos]))
                       .order_by(RepositorySnapshot.id.desc()).limit(10))
    return OverviewOut(
        project=ProjectOut.model_validate(project),
        environments=[ConnectionBrief(id=e.id, name=e.name, state=e.state, state_detail=e.state_detail) for e in envs],
        repositories=[ConnectionBrief(id=r.id, name=r.full_name, state=r.state, state_detail=r.state_detail)
                      for r in repos],
        features_by_status=counts(Feature.status, Feature.project_id == project.id,
                                  Feature.review.not_in(["excluded", "merged"])),
        features_without_scenarios=db.scalar(select(func.count()).select_from(Feature).where(
            Feature.project_id == project.id, Feature.review.not_in(["excluded", "merged"]),
            Feature.id.not_in(covered))),
        scenarios_by_state=counts(Scenario.state, Scenario.project_id == project.id),
        open_findings_by_severity=counts(Finding.severity, *is_open),
        confirmed_open_findings=db.scalar(select(func.count()).select_from(Finding).where(
            *is_open, Finding.classification == "confirmed_bug")),
        latest_run=RunBrief.model_validate(runs[0]) if runs else None,
        recent_runs=[RunBrief.model_validate(r) for r in runs],
        recent_commits=[SnapshotBrief(repository_id=s.repository_id, commit_sha=s.commit_sha, branch=s.branch,
                                      created_at=s.created_at) for s in snaps],
    )


@router.get("/{project_id}/activity", response_model=list[ActivityItem])
def project_activity(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))],
                     limit: Annotated[int, Query(ge=1, le=100)] = 50):
    project = ctx.get(Project, project_id)
    events = ctx.db.scalars(select(AuditEvent).where(
        AuditEvent.organization_id == ctx.org_id,
        or_(AuditEvent.target_id == project.id, AuditEvent.data["project_id"].astext == project.id),
        # Who read a credential is for the audit log, not for everyone who can open the project.
        AuditEvent.action != "credential.accessed",
    ).order_by(AuditEvent.created_at.desc()).limit(limit)).all()
    runs = ctx.db.scalars(select(TestRun).where(TestRun.project_id == project.id)
                          .order_by(TestRun.created_at.desc()).limit(limit)).all()
    ids = {e.actor_id for e in events if e.actor_type == "user"} | {r.created_by for r in runs if r.created_by}
    names = {i: name or email for i, name, email in
             ctx.db.execute(select(User.id, User.name, User.email).where(User.id.in_(ids)))}
    items = [ActivityItem(id=e.id, kind="audit", action=e.action, target_type=e.target_type, target_id=e.target_id,
                          actor=names.get(e.actor_id) or {"api_key": "API key"}.get(e.actor_type, e.actor_type),
                          at=e.created_at) for e in events]
    items += [ActivityItem(id=r.id, kind="run", action=f"run.{r.status}", target_type="test_run", target_id=r.id,
                           actor=names.get(r.created_by or "") or r.trigger, at=r.finished_at or r.created_at)
              for r in runs]
    return sorted(items, key=lambda i: i.at, reverse=True)[:limit]
