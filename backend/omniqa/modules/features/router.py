from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from omniqa_contracts.enums import Severity, VerificationStatus
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import NotFound
from ...core.pagination import Page, paginate
from ...db.models import Environment, Feature, GraphEdge, GraphNode, Project, Repository, Scenario, TestRun
from . import service

router = APIRouter()


class FeatureOut(BaseModel):
    id: str
    key: str
    name: str
    description: str
    sources: list[str]
    confidence: str
    status: str
    review: str
    merged_into_id: str | None
    parent_id: str | None  # the area this belongs to; null for an area
    roles: list[str]
    risk: str
    last_observed_at: datetime | None
    created_at: datetime


class FeatureList(BaseModel):
    items: list[FeatureOut]
    next_cursor: str | None


class Related(BaseModel):
    id: str
    kind: str
    label: str
    relation: str
    origin: str
    confidence: str
    status: str
    evidence_id: str | None
    data: dict[str, Any]


class FeatureDetail(FeatureOut):
    scenario_ids: list[str]
    related: list[Related]


class FeaturePatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=5000)
    risk: Severity | None = None
    review: Literal["pending", "approved", "excluded"] | None = None
    merge_into_id: str | None = None


class DiscoveryStart(BaseModel):
    environment_id: str
    repository_id: str | None = None
    mode: Literal["autonomous", "guided", "targeted", "regression", "risk", "post_deploy"] = "autonomous"
    focus_urls: list[str] = Field([], max_length=50, description="Needed for guided exploration")
    focus_features: list[str] = Field([], max_length=50, description="Feature ids, for targeted exploration")


class DiscoveryRun(BaseModel):
    run_id: str
    status: str
    status_detail: str
    created_at: datetime
    finished_at: datetime | None
    result: dict[str, Any] | None


def _out(f: Feature) -> FeatureOut:
    return FeatureOut.model_validate(f, from_attributes=True)


def _run(r: TestRun) -> DiscoveryRun:
    return DiscoveryRun(run_id=r.id, status=r.status, status_detail=r.status_detail, created_at=r.created_at,
                        finished_at=r.finished_at, result=r.summary.get("discovery"))


def _feature(ctx: Ctx, project_id: str, feature_id: str) -> Feature:
    f = ctx.get(Feature, feature_id)
    if f.project_id != project_id:
        raise NotFound("Feature not found")
    return f


@router.post("/projects/{project_id}/discovery", status_code=202)
def start_discovery(project_id: str, body: DiscoveryStart, ctx: Annotated[Ctx, Depends(require("runs:execute"))]) -> DiscoveryRun:
    from ..test_runs.service import create_run, start_workflow

    ctx.get(Project, project_id)
    for model, id_ in ((Environment, body.environment_id), (Repository, body.repository_id)):
        if id_ and ctx.get(model, id_).project_id != project_id:
            raise NotFound(f"{model.__name__} not found")
    run = create_run(ctx.db, organization_id=ctx.org_id, project_id=project_id, environment_id=body.environment_id,
                     kind="discovery", trigger="api" if ctx.principal.kind == "api_key" else "manual",
                     config={"exploration_mode": body.mode, "focus_urls": body.focus_urls, "focus_features": body.focus_features}, repository_id=body.repository_id,
                     created_by=ctx.principal.id)
    ctx.audit("discovery.start", "test_run", run.id)
    ctx.db.commit()
    start_workflow(run)
    return _run(run)


@router.get("/projects/{project_id}/discovery")
def latest_discovery(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> DiscoveryRun | None:
    ctx.get(Project, project_id)
    run = ctx.db.scalar(select(TestRun).where(
        TestRun.project_id == project_id, TestRun.kind.in_(["discovery", "full"])).order_by(TestRun.id.desc()).limit(1))
    return _run(run) if run else None


@router.get("/projects/{project_id}/discovery/coverage")
def discovery_coverage(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> dict[str, Any]:
    ctx.get(Project, project_id)
    return service.coverage(ctx.db, project_id)


@router.get("/projects/{project_id}/features", response_model=FeatureList)
def list_features(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))],
                  status: VerificationStatus | None = None, review: str | None = None, q: str | None = None):
    ctx.get(Project, project_id)
    stmt = select(Feature).where(Feature.project_id == project_id, Feature.organization_id == ctx.org_id)
    stmt = stmt.where(Feature.review == review) if review else stmt.where(Feature.review != "merged")
    if status:
        stmt = stmt.where(Feature.status == status)
    if q:
        stmt = stmt.where(Feature.name.icontains(q, autoescape=True))
    return paginate(ctx.db, stmt, Feature, page, _out)


@router.get("/projects/{project_id}/features/{feature_id}")
def get_feature(project_id: str, feature_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> FeatureDetail:
    f = _feature(ctx, project_id, feature_id)
    node = ctx.db.scalar(select(GraphNode).where(
        GraphNode.project_id == project_id, GraphNode.kind == "feature", GraphNode.key == f.key))
    related = []
    if node:
        for a, b in ((GraphEdge.from_id, GraphEdge.to_id), (GraphEdge.to_id, GraphEdge.from_id)):
            rows = ctx.db.execute(select(GraphEdge, GraphNode).join(GraphNode, GraphNode.id == b).where(a == node.id).limit(300))
            related += [Related(id=n.id, kind=n.kind, label=n.label, relation=e.kind, origin=e.origin,
                                confidence=e.confidence, status=e.status, evidence_id=e.evidence_id, data=n.data)
                        for e, n in rows]
    ids = list(ctx.db.scalars(select(Scenario.id).where(Scenario.feature_id == f.id)))
    return FeatureDetail(**_out(f).model_dump(), scenario_ids=ids, related=related)


@router.patch("/projects/{project_id}/features/{feature_id}")
def update_feature(project_id: str, feature_id: str, body: FeaturePatch,
                   ctx: Annotated[Ctx, Depends(require("projects:write"))]) -> FeatureOut:
    f = _feature(ctx, project_id, feature_id)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    target = changes.pop("merge_into_id", None)
    for k, v in changes.items():
        setattr(f, k, v)
    if "review" in changes:
        f.merged_into_id = None
    if target:
        service.merge(ctx.db, f, _feature(ctx, project_id, target))
    node = ctx.db.scalar(select(GraphNode).where(
        GraphNode.project_id == project_id, GraphNode.kind == "feature", GraphNode.key == f.key))
    if node:
        node.label = f.name
    ctx.audit("feature.update", "feature", f.id, **body.model_dump(exclude_unset=True, mode="json"))
    ctx.db.flush()
    return _out(f)
