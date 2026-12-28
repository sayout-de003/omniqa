from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from omniqa_contracts.quality import DimensionStatus
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Select, select

from ...core.context import Ctx, require
from ...core.errors import Invalid, NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db import models as m
from . import service
from .readiness import ReadinessRules
from .scoring import WEIGHTS

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("reports:read"))]


class DimensionOut(BaseModel):
    dimension: str
    name: str
    status: DimensionStatus
    score: float | None = Field(description="0 to 100, only about what was tested. None = nothing gave a result")
    coverage: float = Field(description="0 to 1")
    weight: float = Field(description="0 = shown, and not part of the index")
    reasons: list[str]
    counts: dict[str, int]


class GroupScore(BaseModel):
    score: float | None
    coverage: float


class ReadinessRule(BaseModel):
    key: str
    description: str
    result: Literal["pass", "fail", "unknown"]
    detail: str


class Readiness(BaseModel):
    ready: bool | None = Field(description="None = at least one rule is unknown and none failed. That is not ready")
    rules: list[ReadinessRule]


class AssessmentBrief(BaseModel):
    id: str
    run_id: str
    environment_id: str
    commit_sha: str | None
    application_version: str | None
    branch: str | None
    index: float | None = Field(description="0 to 100. None = too little was tested for a number")
    coverage: float
    technical: GroupScore
    business: GroupScore
    user_experience: GroupScore
    ready: bool | None
    created_at: datetime


class AssessmentOut(AssessmentBrief):
    regression: GroupScore
    note: str
    weights: dict[str, float]
    dimensions: list[DimensionOut]
    readiness: Readiness


class QualityOut(BaseModel):
    latest: AssessmentOut | None = Field(description="None = no run was assessed yet")
    trend: list[AssessmentBrief] = Field(description="Oldest first")


class FindingChange(BaseModel):
    id: str
    title: str
    severity: str
    change: Literal["new", "fixed"]


class DimensionChange(BaseModel):
    dimension: str
    name: str
    status_before: DimensionStatus
    status_after: DimensionStatus
    score_change: float | None
    coverage_change: float | None


class Comparison(BaseModel):
    base: AssessmentBrief
    head: AssessmentBrief
    index_change: float | None
    coverage_change: float | None
    comparable: bool = Field(description="False: read the notes before the numbers")
    notes: list[str]
    dimensions: list[DimensionChange]
    findings: list[FindingChange]


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    weights: dict[str, float] = Field({}, description="Of the index. Missing ones keep their default")
    rules: ReadinessRules = ReadinessRules()

    @field_validator("weights")
    @classmethod
    def _known(cls, v: dict[str, float]) -> dict[str, float]:
        if unknown := sorted(set(v) - set(WEIGHTS)):
            raise ValueError(f"There is no weight for {', '.join(unknown)[:200]}")
        if any(not 0 <= x <= 100 for x in v.values()):  # also refuses NaN
            raise ValueError("A weight is a number from 0 to 100")
        if not any((WEIGHTS | v).values()):
            raise ValueError("At least one weight must be above 0")
        return v


class Effect(BaseModel):
    technique: str
    executions: int
    evaluated: int
    flaky: int
    upheld: int = Field(description="Findings that are defects or supported concerns after the second look")
    doubtful: int
    rejected: int
    dismissed: int
    upheld_per_100_tests: float | None
    flaky_percent: float | None


class TechniqueEffect(Effect):
    scenarios: int


class ScenarioEffect(Effect):
    scenario_id: str
    title: str


class Effectiveness(BaseModel):
    start: datetime = Field(alias="from")
    to: datetime
    evaluated: int
    findings: int
    upheld: int
    doubtful: int
    rejected: int
    dismissed: int
    flaky_percent: float | None
    rejected_percent: float | None
    dismissed_percent: float | None
    techniques: list[TechniqueEffect]
    scenarios: list[ScenarioEffect]


def _brief(a: m.QualityAssessment, run: m.TestRun) -> dict[str, Any]:
    empty = {"score": None, "coverage": 0.0}
    return {"id": a.id, "run_id": a.run_id, "environment_id": run.environment_id, "commit_sha": a.commit_sha, "application_version": run.application_version,
            "branch": run.branch, "index": a.index, "coverage": a.coverage, "ready": a.readiness.get("ready"), "created_at": a.created_at,
            **{k: a.scores.get(k) or empty for k in ("technical", "business", "user_experience")}}


def _full(a: m.QualityAssessment, run: m.TestRun) -> AssessmentOut:
    return AssessmentOut(**_brief(a, run), regression=a.scores.get("regression") or {"score": None, "coverage": 0.0}, note=a.scores.get("note", ""),
                         weights=a.scores.get("weights", {}), dimensions=a.dimensions, readiness=a.readiness)


def _assessments(ctx: Ctx, project_id: str, environment_id: str | None, branch: str | None) -> Select:
    ctx.get(m.Project, project_id)
    A, R = m.QualityAssessment, m.TestRun
    q = select(A).join(R, R.id == A.run_id).where(A.organization_id == ctx.org_id, A.project_id == project_id)
    if environment_id:
        if ctx.get(m.Environment, environment_id).project_id != project_id:
            raise NotFound("Environment not found")
        q = q.where(R.environment_id == environment_id)
    return q.where(R.branch == branch) if branch else q


def _trend(ctx: Ctx, q: Select, limit: int) -> list[AssessmentBrief]:
    rows = list(ctx.db.scalars(q.order_by(m.QualityAssessment.id.desc()).limit(limit)))
    runs = {r.id: r for r in ctx.db.scalars(select(m.TestRun).where(m.TestRun.id.in_([a.run_id for a in rows])))}
    return [AssessmentBrief(**_brief(a, runs[a.run_id])) for a in reversed(rows)]


@router.get("/projects/{project_id}/quality")
def quality(project_id: str, ctx: Reader, environment_id: str | None = None, branch: str | None = None) -> QualityOut:
    """The newest assessment and the last 30."""
    q = _assessments(ctx, project_id, environment_id, branch)
    latest = ctx.db.scalar(q.order_by(m.QualityAssessment.id.desc()).limit(1))
    return QualityOut(latest=_full(latest, ctx.db.get_one(m.TestRun, latest.run_id)) if latest else None, trend=_trend(ctx, q, 30))


@router.get("/projects/{project_id}/quality/history", response_model=PageOut[AssessmentOut])
def history(project_id: str, ctx: Reader, page: Page, environment_id: str | None = None, branch: str | None = None):
    return paginate(ctx.db, _assessments(ctx, project_id, environment_id, branch), m.QualityAssessment, page,
                    lambda a: _full(a, ctx.db.get_one(m.TestRun, a.run_id)))


@router.get("/projects/{project_id}/quality/trend")
def trend(project_id: str, ctx: Reader, environment_id: str | None = None, branch: str | None = None,
          limit: Annotated[int, Query(ge=1, le=200)] = 50) -> list[AssessmentBrief]:
    """Oldest first."""
    return _trend(ctx, _assessments(ctx, project_id, environment_id, branch), limit)


@router.get("/projects/{project_id}/quality/compare")
def compare(project_id: str, ctx: Reader, base: Annotated[str, Query(min_length=1, max_length=120)],
            head: Annotated[str, Query(min_length=1, max_length=120)]) -> Comparison:
    """Two versions, each named by a run id, an application version or a commit."""
    ctx.get(m.Project, project_id)
    c = service.compare(ctx.db, project_id, base, head)
    return Comparison(**c | {k: AssessmentBrief(**_brief(*c[k])) for k in ("base", "head")})


@router.get("/projects/{project_id}/quality/effectiveness")
def effectiveness(project_id: str, ctx: Reader, from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
                  to: AwareDatetime | None = None) -> Effectiveness:
    """What the tests of the last 90 days, or of the given period, were good for."""
    ctx.get(m.Project, project_id)
    end = to or m.now()
    start = from_ or end - timedelta(days=90)
    if start >= end or end - start > timedelta(days=366):
        raise Invalid("Choose a period of at most one year that starts before it ends.")
    return Effectiveness(**service.effectiveness(ctx.db, project_id, start, end))


@router.get("/projects/{project_id}/quality/policy")
def get_policy(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> Policy:
    ctx.get(m.Project, project_id)
    weights, rules = service.policy(ctx.db, project_id)
    return Policy(weights=weights, rules=rules)


@router.put("/projects/{project_id}/quality/policy")
def put_policy(project_id: str, body: Policy, ctx: Annotated[Ctx, Depends(require("environments:manage"))]) -> Policy:
    """Applies to the next run. Stored assessments stay as they are."""
    project = ctx.get(m.Project, project_id)
    weights = WEIGHTS | body.weights
    service.set_policy(ctx.db, project, weights, body.rules)
    ctx.audit("quality_policy.updated", "project", project_id, weights=weights, rules=body.rules.model_dump(mode="json"))
    return Policy(weights=weights, rules=body.rules)


@router.get("/test-runs/{run_id}/quality")
def run_quality(run_id: str, ctx: Reader) -> AssessmentOut:
    run = ctx.get(m.TestRun, run_id)
    row = service.for_run(ctx.db, run.id)
    if row is None:
        raise NotFound("This run has no assessment. It is made when the run ends.")
    return _full(row, run)
